"""Compare research papers using evidence from explicitly selected versions."""

from fastapi import APIRouter, Depends, Request

from app.api.deps import RerankerDependency, get_database, get_embedding_provider, get_request_user
from app.core.exceptions import AppError
from app.domain.schemas import PaperComparisonRequest
from app.infrastructure.database import SQLiteDatabase, json_loads
from app.infrastructure.providers import EmbeddingProvider
from app.rag.citations import replay_chunk_citations
from app.rag.search import search_chunks
from app.services.document_analysis import paper_comparison_excerpts, resolve_archive


router = APIRouter()


@router.post("/compare", summary="对照多篇论文的原文证据")
def compare_papers(
    payload: PaperComparisonRequest,
    request: Request,
    db: SQLiteDatabase = Depends(get_database),
    current_user: dict[str, object] | None = Depends(get_request_user),
    embedding_provider: EmbeddingProvider | None = Depends(get_embedding_provider),
    reranker: RerankerDependency = None,
):
    owner_id = str(current_user["user_id"]) if current_user else None
    placeholders = ",".join("?" for _ in payload.version_ids)
    rows = db.all(
        "SELECT v.version_id,v.document_id,v.status,v.filename,v.parsed_content,v.extracted_text,"
        "d.display_name,d.document_type FROM document_versions v "
        "JOIN documents d ON d.document_id=v.document_id "
        f"WHERE d.owner_id IS ? AND v.version_id IN ({placeholders})",
        (owner_id, *payload.version_ids),
    )
    if len(rows) != len(payload.version_ids):
        raise AppError(code="PAPER_VERSION_NOT_FOUND", message="部分论文版本不存在或无法访问", status_code=404)
    if len({row["document_id"] for row in rows}) != len(rows):
        raise AppError(code="PAPER_SCOPE_INVALID", message="请为每篇论文只选择一个版本", status_code=422)

    papers = {}
    for row in rows:
        parsed = json_loads(row["parsed_content"], {})
        archive = resolve_archive(row["filename"], row["document_type"], parsed)
        if row["status"] not in {"parsed", "indexed"} or archive["category"] != "research":
            raise AppError(code="PAPER_NOT_READY", message="请选择已完成解析的科研论文", status_code=409)
        if payload.question and row["status"] != "indexed":
            raise AppError(code="PAPER_NOT_READY", message="按问题检索需要等待所选论文建立索引", status_code=409)
        papers[row["version_id"]] = (row, parsed.get("pages", []))

    question = payload.question.strip() if payload.question is not None else None
    settings = request.app.state.settings
    items = []
    for version_id in payload.version_ids:
        source, pages = papers[version_id]
        citations = []
        if question:
            # Search each paper independently so one paper cannot fill the entire result set.
            hits = search_chunks(
                db, question, version_ids=(version_id,), top_k=4,
                embedding_provider=embedding_provider, min_vector_score=settings.embedding_min_score,
                reranker=reranker, rerank_candidates=settings.rerank_candidates,
            )
            citations = replay_chunk_citations(db, [hit.chunk for hit in hits], owner_id, explicit_versions=(version_id,))
        items.append({
            "document_id": source["document_id"], "version_id": version_id, "title": source["display_name"],
            "evidence": {"question": citations[0] if citations else None, **paper_comparison_excerpts(source, pages)},
        })
    return {"question": question, "papers": items}
