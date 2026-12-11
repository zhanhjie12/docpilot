"""在每份合同的明确版本内检索证据，避免批量审阅互相污染。"""

from __future__ import annotations

from app.infrastructure.database import SQLiteDatabase, json_loads
from app.infrastructure.providers import EmbeddingProvider, Reranker
from app.rag.citations import citation_from_chunk
from app.rag.chunker import Chunk
from app.rag.review_context import expand_review_context
from app.rag.search import load_scoped_chunks, search_chunks
from app.services.extraction_service import contract_amounts

from .extraction_agent import field_value_from_quote
from .state import EvidenceRef, NodeResult, TaskState
from .review_intents import INTENT_VERSION, REVIEW_INTENTS


_INTENT_FIELDS = {"contract_term": "duration_days", "explicit_risk": "risk"}
_REVIEW_CANDIDATES_PER_INTENT = 3


def _matches_intent(intent_id: str, quote: str) -> bool:
    """区分有条款原文的候选和仅有语义相似度的片段。"""

    if intent_id == "termination":
        return "解除" in quote or "终止" in quote
    if intent_id == "amount":
        return bool(contract_amounts(quote))
    return field_value_from_quote(quote, _INTENT_FIELDS.get(intent_id, intent_id)) is not None


def _version_scopes(state: TaskState, db: SQLiteDatabase) -> list[tuple[str, str]]:
    """将调用方范围解析为数据库真实存在的文档与版本配对。"""

    scopes: list[str] = []
    params: list[str | None] = []
    if state.document_ids:
        scopes.append(
            f"(v.document_id IN ({','.join('?' for _ in state.document_ids)}) "
            "AND v.version_id=d.latest_version_id)"
        )
        params.extend(state.document_ids)
    if state.version_ids:
        scopes.append(f"v.version_id IN ({','.join('?' for _ in state.version_ids)})")
        params.extend(state.version_ids)
    if not scopes:
        return []
    # 匿名任务只访问匿名文档；不能让 NULL 用户绕过资源归属过滤。
    params.append(state.user_id)
    rows = db.all(
        "SELECT v.document_id,v.version_id FROM document_versions v "
        "JOIN documents d ON d.document_id=v.document_id WHERE ("
        + " OR ".join(scopes)
        + ") AND d.owner_id IS ?"
        + " ORDER BY v.document_id,v.version_number",
        tuple(params),
    )
    return [(row["document_id"], row["version_id"]) for row in rows]


def retrieve_node(
    state: TaskState,
    db: SQLiteDatabase,
    embedding_provider: EmbeddingProvider | None = None,
    *,
    top_k: int = 5,
    reranker: Reranker | None = None,
    rerank_candidates: int = 20,
) -> NodeResult:
    """逐版本检索；无问题的审阅至少为关键条款预留取证名额。"""

    if not state.document_ids and not state.version_ids:
        return NodeResult(node="retrieve", status="waiting_human", error="缺少明确的文档范围")
    if top_k <= 0:
        raise ValueError("top_k must be positive")
    if state.task_type == "qa" and not state.request.strip():
        return NodeResult(node="retrieve", status="waiting_human", error="问答任务缺少问题")

    scopes = _version_scopes(state, db)
    found_documents = {document_id for document_id, _ in scopes}
    found_versions = {version_id for _, version_id in scopes}
    if (
        not scopes
        or not set(state.document_ids).issubset(found_documents)
        or not set(state.version_ids).issubset(found_versions)
    ):
        state.evidence = []
        return NodeResult(node="retrieve", status="waiting_human", error="文档范围内存在无权或无可检索版本")

    evidence: list[EvidenceRef] = []
    scores: list[float] = []
    missing_scopes: list[dict[str, str]] = []
    retrieval_traces: list[dict[str, object]] = []
    issues: list[dict[str, object]] = []
    for document_id, version_id in scopes:
        scope = {"document_id": document_id, "version_id": version_id}
        supplements = [
            item for item in state.supplemental_evidence
            if item.document_id == document_id and item.version_id == version_id
        ]
        source = db.one("SELECT parsed_content FROM document_versions WHERE version_id=?", (version_id,))
        pages = json_loads(source["parsed_content"], {}).get("pages", []) if source else []
        ocr_pages = {page["page"] for page in pages if page.get("text_source") == "ocr"}
        if state.request.strip():
            # search_chunks 的版本范围足以限定一个版本；下方仍逐项核对双 ID。
            results = search_chunks(
                db,
                state.request,
                version_ids=[version_id],
                top_k=top_k,
                embedding_provider=embedding_provider,
                reranker=reranker,
                rerank_candidates=rerank_candidates,
            )
            scoped = [
                (item.chunk, item.score)
                for item in results
                if item.chunk.document_id == document_id and item.chunk.version_id == version_id
                and item.chunk.page not in ocr_pages
            ]
        else:
            # 对每项意图召回多个片段，候选命中与已经核验的字段分别记录。
            scoped_by_id: dict[str, tuple[Chunk, float]] = {}
            anchors: dict[str, Chunk] = {}
            unreadable_pages = [page["page"] for page in pages if not (page.get("text") or "").strip()]
            if unreadable_pages:
                issues.append({"code": "parse_incomplete", **scope, "pages": unreadable_pages})
            unconfirmed_ocr = sorted(ocr_pages.difference(item.page for item in supplements))
            if unconfirmed_ocr:
                issues.append({"code": "ocr_unconfirmed", **scope, "pages": unconfirmed_ocr})
            for intent in REVIEW_INTENTS:
                matches = search_chunks(
                    db, intent.query, version_ids=[version_id],
                    top_k=_REVIEW_CANDIDATES_PER_INTENT, embedding_provider=embedding_provider,
                    reranker=reranker, rerank_candidates=rerank_candidates,
                )
                matches = [
                    item for item in matches
                    if item.chunk.document_id == document_id and item.chunk.version_id == version_id
                    and item.chunk.page not in ocr_pages
                ]
                candidates = [
                    item for item in matches
                    if _matches_intent(intent.intent_id, item.chunk.text)
                ]
                citation_ids = [
                    *(f"cite_{item.chunk.chunk_id}" for item in candidates),
                    *(item.citation_id for item in supplements if _matches_intent(intent.intent_id, item.quote)),
                ]
                retrieval_traces.append({
                    **scope,
                    "intent_id": intent.intent_id,
                    "status": "candidate_found" if citation_ids else "parse_incomplete" if unreadable_pages or unconfirmed_ocr else "not_retrieved",
                    "citation_ids": citation_ids,
                })
                for item in candidates:
                    scoped_by_id[item.chunk.chunk_id] = (item.chunk, item.score)
                for item in matches:
                    if item.lexical_score > 0 or item in candidates:
                        anchors.setdefault(item.chunk.chunk_id, item.chunk)
            chunks = [chunk for chunk in load_scoped_chunks(db, version_ids=[version_id]) if chunk.page not in ocr_pages]
            contexts, missing = expand_review_context(
                chunks, list(anchors.values()),
                [(item.char_start, item.quote) for item in supplements if item.char_start is not None],
            )
            for chunk in contexts:
                scoped_by_id.setdefault(chunk.chunk_id, (chunk, 0.0))
            if missing:
                issues.append({"code": "reference_unresolved", **scope, "references": missing})
            scoped = list(scoped_by_id.values())
        if not scoped and not supplements:
            missing_scopes.append(scope)
            if not any(issue["version_id"] == version_id for issue in issues):
                issues.append({"code": "not_retrieved", **scope})
        evidence.extend(supplements)
        for chunk, score in scoped:
            evidence.append(
                EvidenceRef.model_validate(
                    citation_from_chunk(chunk, section=chunk.section_path).model_dump()
                )
            )
            scores.append(score)

    state.evidence = evidence
    # 一份合同无证据时暂停整批任务，不能借其他合同的片段生成该份报告。
    status = "succeeded" if evidence and not issues else "waiting_human"
    return NodeResult(
        node="retrieve",
        status=status,
        output={
            "evidence_count": len(evidence),
            "scope_count": len(scopes),
            "missing_scopes": missing_scopes,
            "scores": scores,
            "intent_version": INTENT_VERSION if not state.request.strip() else None,
            "retrieval_traces": retrieval_traces,
            "issues": issues,
        },
        error=None if status == "succeeded" else "无依据或证据覆盖不足，请核对原文",
    )


class RetrievalAgent:
    """面向 graph 的小型适配器，避免节点依赖 FastAPI 路由。"""

    def __init__(self, db: SQLiteDatabase, embedding_provider: EmbeddingProvider | None = None) -> None:
        self.db = db
        self.embedding_provider = embedding_provider

    def run(self, state: TaskState, *, top_k: int = 5) -> NodeResult:
        return retrieve_node(state, self.db, self.embedding_provider, top_k=top_k)
