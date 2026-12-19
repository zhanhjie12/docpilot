"""基于文档范围、原文回放和确定性规则的证据问答。"""

from __future__ import annotations

from uuid import uuid4

from fastapi import APIRouter, Depends, Request, status
from starlette.concurrency import run_in_threadpool

from app.api.deps import RerankerDependency, get_database, get_embedding_provider, get_llm_provider, get_request_user
from app.core.exceptions import AppError
from app.domain.schemas import ChatAskRequest, ChatSessionCreateRequest
from app.infrastructure.database import SQLiteDatabase, json_dumps, json_loads, utc_now
from app.infrastructure.providers import EmbeddingProvider, LLMProvider
from app.agents.qa import Scope, run_question


router = APIRouter()


def _require_session_scope(
    db: SQLiteDatabase,
    session: dict,
    payload: ChatAskRequest,
) -> None:
    """阻止查询扩大会话创建时固定的文档范围。"""

    # 先验证文档 ID，再验证版本 ID；任何超出会话范围的请求都拒绝。
    requested_documents = set(payload.document_ids or [])
    requested_versions = set(payload.version_ids or [])
    allowed_documents = set(json_loads(session["document_ids"], []))
    allowed_versions = set(json_loads(session["version_ids"], []))

    if not requested_documents.issubset(allowed_documents):
        raise AppError(
            code="DOCUMENT_SCOPE_VIOLATION",
            message="问题超出会话文档范围",
            status_code=403,
        )
    if not requested_versions:
        return

    placeholders = ",".join("?" for _ in requested_versions)
    rows = db.all(
        "SELECT version_id,document_id FROM document_versions "
        f"WHERE version_id IN ({placeholders})",
        tuple(requested_versions),
    )
    version_documents = {row["version_id"]: row["document_id"] for row in rows}
    if set(version_documents) != requested_versions or any(
        version_id not in allowed_versions
        and document_id not in allowed_documents
        for version_id, document_id in version_documents.items()
    ):
        raise AppError(
            code="DOCUMENT_SCOPE_VIOLATION",
            message="问题超出会话文档范围",
            status_code=403,
        )


@router.post(
    "/sessions",
    status_code=status.HTTP_201_CREATED,
    summary="创建文档问答会话",
)
async def create_chat_session(
    payload: ChatSessionCreateRequest,
    db: SQLiteDatabase = Depends(get_database),
    current_user: dict[str, object] | None = Depends(get_request_user),
):
    """保存会话范围，后续问答只能在该范围内检索。"""

    owner_id = str(current_user["user_id"]) if current_user else None
    if payload.document_ids:
        placeholders = ",".join("?" for _ in payload.document_ids)
        owned = db.all(
            f"SELECT document_id FROM documents WHERE document_id IN ({placeholders}) AND owner_id IS ?",
            (*payload.document_ids, owner_id),
        )
        if len(owned) != len(payload.document_ids):
            raise AppError(code="DOCUMENT_NOT_FOUND", message="问答范围包含不存在的文档", status_code=404)
    if payload.version_ids:
        placeholders = ",".join("?" for _ in payload.version_ids)
        owned_versions = db.all(
            f"SELECT v.version_id FROM document_versions v JOIN documents d ON d.document_id=v.document_id WHERE v.version_id IN ({placeholders}) AND d.owner_id IS ?",
            (*payload.version_ids, owner_id),
        )
        if len(owned_versions) != len(payload.version_ids):
            raise AppError(code="DOCUMENT_NOT_FOUND", message="问答范围包含不存在的文档版本", status_code=404)
    session_id = f"chat_{uuid4().hex}"
    created_at = utc_now()
    db.run(
        "INSERT INTO chat_sessions("
        "session_id,owner_id,document_ids,version_ids,created_at"
        ") VALUES(?,?,?,?,?)",
        (
            session_id,
            owner_id,
            json_dumps(payload.document_ids or []),
            json_dumps(payload.version_ids or []),
            created_at,
        ),
    )
    return {
        "session_id": session_id,
        "document_ids": payload.document_ids or [],
        "version_ids": payload.version_ids or [],
        "created_at": created_at,
    }


@router.post("/{session_id}/ask", summary="提交文档问题")
async def ask_question(
    session_id: str,
    payload: ChatAskRequest,
    request: Request,
    db: SQLiteDatabase = Depends(get_database),
    embedding_provider: EmbeddingProvider | None = Depends(get_embedding_provider),
    llm_provider: LLMProvider = Depends(get_llm_provider),
    current_user: dict[str, object] | None = Depends(get_request_user),
    reranker: RerankerDependency = None,
):
    """检索相关片段、保存问答消息，并返回可追溯引用。"""

    owner_id = str(current_user["user_id"]) if current_user else None
    session = db.one(
        "SELECT * FROM chat_sessions WHERE session_id=? AND owner_id IS ?",
        (session_id, owner_id),
    )
    if not session:
        raise AppError(
            code="SESSION_NOT_FOUND",
            message="问答会话不存在",
            status_code=404,
        )
    _require_session_scope(db, session, payload)

    settings = request.app.state.settings
    scope = Scope(
        db=db, documents=tuple(payload.document_ids or ()), versions=tuple(payload.version_ids or ()),
        owner=owner_id, model=llm_provider, embedding=embedding_provider, reranker=reranker,
        top_k=payload.top_k, min_score=settings.embedding_min_score,
        rerank_candidates=settings.rerank_candidates, session_id=session_id,
    )
    answer = await run_in_threadpool(run_question, scope, payload.question)
    now = utc_now()
    # 问答成对写入，后续追问不会读到一次失败写入的半条记录。
    with db.transaction() as conn:
        conn.executemany(
            "INSERT INTO chat_messages(message_id,session_id,role,content,citations,created_at,agent_trace) "
            "VALUES(?,?,?,?,?,?,?)",
            [
                (f"msg_{uuid4().hex}", session_id, "user", payload.question, "[]", now, "{}"),
                (f"msg_{uuid4().hex}", session_id, "assistant", answer["answer"] or answer["reason"],
                 json_dumps(answer["citations"]), now, json_dumps(answer["agent_trace"])),
            ],
        )
    return answer


@router.get("/{session_id}/messages", summary="查询问答历史")
async def list_chat_messages(
    session_id: str,
    db: SQLiteDatabase = Depends(get_database),
    current_user: dict[str, object] | None = Depends(get_request_user),
):
    """返回指定会话的历史消息和引用。"""

    owner_id = str(current_user["user_id"]) if current_user else None
    if not db.one(
        "SELECT session_id FROM chat_sessions WHERE session_id=? AND owner_id IS ?",
        (session_id, owner_id),
    ):
        raise AppError(
            code="SESSION_NOT_FOUND",
            message="问答会话不存在",
            status_code=404,
        )
    rows = db.all(
        "SELECT * FROM chat_messages WHERE session_id=? ORDER BY rowid",
        (session_id,),
    )
    return {
        "session_id": session_id,
        "items": [
            {
                "message_id": row["message_id"],
                "role": row["role"],
                "content": row["content"],
                "citations": json_loads(row["citations"], []),
                "agent_trace": json_loads(row["agent_trace"], {}),
                "created_at": row["created_at"],
            }
            for row in rows
        ],
    }
