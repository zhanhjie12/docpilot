"""General analysis and annotated exports scoped to one immutable source version."""

from hashlib import sha256
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response

from app.api.deps import get_database, get_llm_provider, get_request_user, get_storage
from app.core.exceptions import AppError
from app.infrastructure.database import SQLiteDatabase, json_dumps, json_loads
from app.infrastructure.providers import LLMProvider
from app.infrastructure.storage import ObjectStorage
from app.services.document_analysis import (
    RESEARCH_ANNOTATION_MODE, analyze_document, generate_model_annotations, generate_paper_brief, resolve_archive,
)
from app.services.document_annotation import annotated_copy


router = APIRouter()


def _source(db: SQLiteDatabase, document_id: str, version_id: str, user: dict[str, object] | None) -> dict:
    owner_id = str(user["user_id"]) if user else None
    row = db.one(
        "SELECT v.*,d.document_type,a.payload AS model_annotation_payload "
        "FROM document_versions v JOIN documents d ON d.document_id=v.document_id "
        "LEFT JOIN document_model_annotations a ON a.version_id=v.version_id "
        "WHERE v.document_id=? AND v.version_id=? AND d.owner_id IS ?",
        (document_id, version_id, owner_id),
    )
    if row is None:
        raise AppError(code="VERSION_NOT_FOUND", message="文档版本不存在", status_code=404)
    if row["status"] not in {"parsed", "indexed"}:
        raise AppError(code="DOCUMENT_NOT_PARSED", message="请等待文档解析完成后再查看分析", status_code=409)
    return row


def _public_analysis(source: dict) -> dict:
    result = analyze_document(source)
    # The public response needs verified offsets. Native export also uses private layout anchors.
    result["annotations"] = [{key: value for key, value in mark.items() if key != "anchor"} for mark in result["annotations"]]
    return result


@router.get("/{document_id}/versions/{version_id}/analysis", summary="分析文档内容并定位原文")
def get_document_analysis(
    document_id: str, version_id: str,
    db: SQLiteDatabase = Depends(get_database),
    current_user: dict[str, object] | None = Depends(get_request_user),
):
    return _public_analysis(_source(db, document_id, version_id, current_user))


@router.post("/{document_id}/versions/{version_id}/paper-brief", summary="用大模型提取论文速读证据")
def get_model_paper_brief(
    document_id: str, version_id: str, request: Request,
    db: SQLiteDatabase = Depends(get_database),
    provider: LLMProvider = Depends(get_llm_provider),
    current_user: dict[str, object] | None = Depends(get_request_user),
):
    source = _source(db, document_id, version_id, current_user)
    parsed = json_loads(source["parsed_content"], {})
    if resolve_archive(source["filename"], source["document_type"], parsed)["category"] != "research":
        raise AppError(code="RESEARCH_REQUIRED", message="请选择科研论文", status_code=409)
    if provider.provider_name == "mock":
        return {"paper_brief": None, "model_status": "not_configured"}
    settings = request.app.state.settings
    cache_key = sha256(json_dumps([
        "paper_brief_v1", source["parsed_content"], source["extracted_text"],
        provider.provider_name, settings.llm_base_url, settings.llm_model, settings.llm_wire_api,
    ]).encode("utf-8")).hexdigest()
    cached = db.one("SELECT payload FROM document_paper_briefs WHERE version_id=? AND cache_key=?", (version_id, cache_key))
    if cached:
        return {"paper_brief": json_loads(cached["payload"], None), "model_status": "used"}
    try:
        brief = generate_paper_brief(source, parsed.get("pages", []), provider)
    except (RuntimeError, ValueError):
        return {"paper_brief": None, "model_status": "unavailable"}
    if not any(brief.values()):
        return {"paper_brief": None, "model_status": "no_evidence"}
    saved = db.run(
        "INSERT INTO document_paper_briefs(version_id,cache_key,payload) "
        "SELECT version_id,?,? FROM document_versions WHERE document_id=? AND version_id=? "
        "AND parsed_content=? AND extracted_text=? AND status IN ('parsed','indexed') "
        "ON CONFLICT(version_id) DO UPDATE SET cache_key=excluded.cache_key,payload=excluded.payload",
        (cache_key, json_dumps(brief), document_id, version_id, source["parsed_content"], source["extracted_text"]),
    )
    if not saved:
        raise AppError(code="SOURCE_CHANGED", message="文档版本已更新，请刷新后继续", status_code=409)
    return {"paper_brief": brief, "model_status": "used"}


@router.post("/{document_id}/versions/{version_id}/analysis", summary="用模型标注文档并保存原文注解")
def run_model_analysis(
    document_id: str, version_id: str,
    db: SQLiteDatabase = Depends(get_database),
    provider: LLMProvider = Depends(get_llm_provider),
    current_user: dict[str, object] | None = Depends(get_request_user),
):
    source = _source(db, document_id, version_id, current_user)
    if provider.provider_name == "mock":
        raise AppError(code="LLM_NOT_CONFIGURED", message="请在后端配置可用的大模型后再运行 AI 标注", status_code=409)
    try:
        result = generate_model_annotations(source, provider)
    except (RuntimeError, ValueError) as exc:
        raise AppError(code="MODEL_ANNOTATION_FAILED", message="AI 标注暂未完成，请稍后重试", status_code=502, retryable=True) from exc
    if result["analyzed_chars"] == 0:
        label = "实验数据" if result["annotation_mode"] == RESEARCH_ANNOTATION_MODE else "关键数据"
        message = f"当前版本未定位到可用于 AI 注解的{label}"
        raise AppError(code="MODEL_ANNOTATION_NO_TEXT", message=message, status_code=409)
    payload = json_dumps(result)
    # Check both source and prior review so two simultaneous requests cannot overwrite each other's progress.
    saved = db.run(
        "INSERT INTO document_model_annotations(version_id,payload) "
        "SELECT version_id,? FROM document_versions WHERE document_id=? AND version_id=? "
        "AND parsed_content=? AND extracted_text=? AND status IN ('parsed','indexed') "
        "AND (SELECT payload FROM document_model_annotations WHERE version_id=document_versions.version_id) IS ? "
        "ON CONFLICT(version_id) DO UPDATE SET payload=excluded.payload",
        (payload, document_id, version_id, source["parsed_content"], source["extracted_text"], source["model_annotation_payload"]),
    )
    if not saved:
        raise AppError(code="SOURCE_CHANGED", message="文档或标注进度已更新，请刷新后继续", status_code=409)
    return _public_analysis({**source, "model_annotation_payload": payload})


@router.get("/{document_id}/versions/{version_id}/annotated", summary="下载标注副本")
def download_annotated_document(
    document_id: str, version_id: str,
    db: SQLiteDatabase = Depends(get_database),
    storage: ObjectStorage = Depends(get_storage),
    current_user: dict[str, object] | None = Depends(get_request_user),
):
    source = _source(db, document_id, version_id, current_user)
    try:
        with storage.open(source["object_key"]) as stream:
            data = stream.read()
    except FileNotFoundError as error:
        raise AppError(code="SOURCE_NOT_FOUND", message="文档原件不存在", status_code=404) from error
    if sha256(data).hexdigest() != source["content_sha256"]:
        raise AppError(code="SOURCE_CHANGED", message="原件内容与已解析版本不一致，请重新上传", status_code=409)
    result = analyze_document(source)
    content, filename, mime, count = annotated_copy(
        data, source["filename"], result["annotations"], research=result["archive"]["category"] == "research",
    )
    return Response(content, media_type=mime, headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "X-DocPilot-Annotations": str(count),
    })
