"""跨文档核对 API。自动结果为固定快照，人工决定按版本追加。"""

from hashlib import sha256
from uuid import uuid4

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse

from app.api.deps import IdempotencyKey, get_database, get_request_user
from app.core.exceptions import AppError
from app.domain.schemas import DocumentCheckCandidateRequest, DocumentCheckCreateRequest, DocumentCheckDecisionRequest
from app.infrastructure.database import SQLiteDatabase, json_dumps, json_loads, utc_now
from app.services.document_check_service import RULE_VERSION, candidate_citations, evaluate_document_check, load_check_versions


router = APIRouter()
_OPERATION = "document_check"


def _owner(user: dict[str, object] | None) -> str | None:
    return str(user["user_id"]) if user else None


def _not_found() -> AppError:
    return AppError(code="CHECK_NOT_FOUND", message="核对记录不存在", status_code=404)


def _get_check(db: SQLiteDatabase, check_id: str, owner_id: str | None) -> dict:
    # 单次读取保证版本、快照和人工决定来自同一数据库视图。
    rows = db.all(
        "SELECT c.*,d.version AS decision_version,d.actor_id,d.decision,d.note,d.created_at AS decided_at "
        "FROM document_checks c LEFT JOIN document_check_decisions d ON d.check_id=c.check_id "
        "WHERE c.check_id=? AND c.owner_id IS ? ORDER BY d.version",
        (check_id, owner_id),
    )
    if not rows:
        raise _not_found()
    row = rows[0]
    return {
        "check_id": check_id, "version": row["version"], "created_at": row["created_at"],
        **json_loads(row["snapshot"], {}),
        "decisions": [{
            "version": entry["decision_version"], "actor_id": entry["actor_id"],
            "decision": entry["decision"], "note": entry["note"], "created_at": entry["decided_at"],
        } for entry in rows if entry["decision_version"] is not None],
    }


def _replay_id(row, request_hash: str) -> str:
    if row["request_hash"] != request_hash:
        raise AppError(code="IDEMPOTENCY_CONFLICT", message="幂等键已用于不同核对请求", status_code=409)
    return json_loads(row["response"])["check_id"]


@router.post("/candidates", summary="查找两侧可回放的原文候选")
def find_candidates(
    payload: DocumentCheckCandidateRequest,
    db: SQLiteDatabase = Depends(get_database),
    current_user: dict[str, object] | None = Depends(get_request_user),
):
    owner_id = _owner(current_user)
    left, right = load_check_versions(db, payload, owner_id)
    return {name: candidate_citations(db, version, payload.query.strip(), owner_id)
            for name, version in (("left", left), ("right", right))}


@router.post("", status_code=status.HTTP_201_CREATED, summary="创建跨文档核对记录")
def create_document_check(
    payload: DocumentCheckCreateRequest,
    idempotency_key: IdempotencyKey = None,
    db: SQLiteDatabase = Depends(get_database),
    current_user: dict[str, object] | None = Depends(get_request_user),
):
    owner_id = _owner(current_user)
    request_hash = sha256(payload.model_dump_json().encode("utf-8")).hexdigest()
    lookup = "SELECT request_hash,response FROM idempotency_keys WHERE key=? AND operation=? AND owner_id IS ?"
    key = f"{_OPERATION}:{owner_id or 'anonymous'}:{idempotency_key}" if idempotency_key else None
    params = (key, _OPERATION, owner_id)
    prior = db.one(lookup, params) if key else None
    if prior:
        return _get_check(db, _replay_id(prior, request_hash), owner_id)

    left, right = load_check_versions(db, payload, owner_id)
    snapshot = {
        "mode": payload.mode, "item": payload.item.strip(), "rule_version": RULE_VERSION,
        **evaluate_document_check(payload, left, right),
    }
    check_id = f"check_{uuid4().hex}"
    now = utc_now()
    with db.transaction(immediate=True) as conn:
        prior = conn.execute(lookup, params).fetchone() if key else None
        if prior:
            check_id = _replay_id(prior, request_hash)
        else:
            conn.execute(
                "INSERT INTO document_checks(check_id,owner_id,left_document_id,right_document_id,snapshot,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (check_id, owner_id, left["document_id"], right["document_id"], json_dumps(snapshot), now),
            )
            if key:
                conn.execute(
                    "INSERT INTO idempotency_keys(key,owner_id,operation,request_hash,response,created_at) VALUES(?,?,?,?,?,?)",
                    (key, owner_id, _OPERATION, request_hash, json_dumps({"check_id": check_id}), now),
                )
    return _get_check(db, check_id, owner_id)


@router.get("", summary="查询文档近期核对记录")
def list_document_checks(
    document_id: str,
    db: SQLiteDatabase = Depends(get_database),
    current_user: dict[str, object] | None = Depends(get_request_user),
):
    return {"items": db.all(
        "SELECT check_id,created_at,json_extract(snapshot,'$.item') AS item,json_extract(snapshot,'$.status') AS status "
        "FROM document_checks WHERE owner_id IS ? AND (left_document_id=? OR right_document_id=?) "
        "ORDER BY created_at DESC,check_id DESC LIMIT 20",
        (_owner(current_user), document_id, document_id),
    )}


@router.get("/{check_id}", summary="查看核对及历次人工处理")
def get_document_check(
    check_id: str,
    db: SQLiteDatabase = Depends(get_database),
    current_user: dict[str, object] | None = Depends(get_request_user),
):
    return _get_check(db, check_id, _owner(current_user))


@router.post("/{check_id}/decision", summary="记录一轮人工处理决定")
def decide_document_check(
    check_id: str,
    payload: DocumentCheckDecisionRequest,
    db: SQLiteDatabase = Depends(get_database),
    current_user: dict[str, object] | None = Depends(get_request_user),
):
    owner_id = _owner(current_user)
    with db.transaction(immediate=True) as conn:
        row = conn.execute("SELECT version FROM document_checks WHERE check_id=? AND owner_id IS ?", (check_id, owner_id)).fetchone()
        if row is None:
            raise _not_found()
        if row["version"] != payload.expected_version:
            raise AppError(code="CHECK_VERSION_CONFLICT", message="核对记录已更新，请刷新后再处理", status_code=409)
        version = payload.expected_version + 1
        conn.execute("UPDATE document_checks SET version=? WHERE check_id=?", (version, check_id))
        conn.execute(
            "INSERT INTO document_check_decisions(check_id,version,actor_id,decision,note,created_at) VALUES(?,?,?,?,?,?)",
            (check_id, version, owner_id, payload.decision, payload.note.strip(), utc_now()),
        )
    return _get_check(db, check_id, owner_id)


@router.get("/{check_id}/report", summary="导出核对结果及人工处理历史")
def export_document_check(
    check_id: str,
    db: SQLiteDatabase = Depends(get_database),
    current_user: dict[str, object] | None = Depends(get_request_user),
):
    result = _get_check(db, check_id, _owner(current_user))
    return JSONResponse(result, headers={"Content-Disposition": f'attachment; filename="{result["check_id"]}.json"',
                                        "Cache-Control": "private, no-store"})
