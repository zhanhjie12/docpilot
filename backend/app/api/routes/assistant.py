"""Version-pinned assistant runs, streamed progress, durable checkpoints and exports."""
import json
import logging
from hashlib import sha256
from time import time
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse
from langgraph.checkpoint.sqlite import SqliteSaver
from pydantic import Field

from app.agents.analysis_tables import workbook
from app.agents.document_comparison import Context
from app.agents.qa import Scope
from app.agents.workbench import workflow
from app.agents.workspace_supervisor import RECALL, workflow as supervised_workflow
from app.api.deps import get_database, get_request_user
from app.core.exceptions import AppError
from app.domain.schemas import DocumentIds, NonBlankString, RequestModel
from app.infrastructure.database import SQLiteDatabase, json_dumps, json_loads
from app.infrastructure.llm.client import MockLLMProvider
from app.services.document_analysis import resolve_archive

router = APIRouter()
log = logging.getLogger("docpilot.assistant")


class RunRequest(RequestModel):
    mode: Literal["task", "auto"] = "task"
    version_ids: DocumentIds = Field(min_length=1, max_length=6)
    goal: NonBlankString = Field(max_length=500)
    previous: str | None = Field(default=None, min_length=1, max_length=80)
    online: bool = Field(default=False, strict=True)
    pause_after_plan: bool = Field(default=False, strict=True)


def _owner(current_user: dict[str, object] | None = Depends(get_request_user)):
    return str(current_user["user_id"]) if current_user else None


def _load(db, owner, ids):
    items = db.all(
        "SELECT v.version_id,v.document_id,v.status,v.filename,v.parsed_content,v.extracted_text,"
        "d.display_name,d.document_type FROM document_versions v JOIN documents d ON d.document_id=v.document_id "
        "WHERE d.owner_id IS ? AND v.version_id IN (" + ",".join("?" for _ in ids) + ")", (owner, *ids))
    if len(items) != len(ids):
        raise AppError("DOCUMENT_NOT_FOUND", "部分版本不存在或无法访问", status_code=404)
    if len({item["document_id"] for item in items}) != len(items):
        raise AppError("DUPLICATE_DOCUMENT", "每份文档只能选择一个版本", status_code=422)
    ordered = sorted(items, key=lambda row: ids.index(row["version_id"]))
    digest = sha256()
    for item in ordered:
        if item["status"] != "indexed":
            raise AppError("NOT_INDEXED", "请等待所选文档索引完成", status_code=409)
        digest.update(json_dumps([item[k] for k in ("document_id", "version_id", "extracted_text",
                                                    "parsed_content", "document_type")]).encode())
        parsed = json_loads(item.pop("parsed_content"), {}) or {}
        item["category"] = resolve_archive(item["filename"], item["document_type"], parsed)["category"]
        item["extracted_text"] = item["extracted_text"] or ""
        item["pages"] = parsed.get("pages") or []
    return tuple(ordered), digest.hexdigest()


def _row(db, owner, key):
    row = db.one("SELECT * FROM assistant_runs WHERE run_id=? AND owner_id IS ?", (key, owner))
    if not row:
        raise AppError("RUN_NOT_FOUND", "任务不存在", status_code=404)
    row["request"] = json.loads(row["request"])
    row["result"] = json_loads(row["result"], None)
    return row


def _current(db, owner, key):
    row = _row(db, owner, key)
    sources, digest = _load(db, owner, row["request"]["version_ids"])
    if digest != row["fingerprint"]:
        raise AppError("STALE_RUN", "原文或版本已变化，请新建任务", status_code=409)
    return row, sources


def _memory(db, owner, payload, fingerprint):
    key = payload.previous
    items = []
    while key and len(items) < 3:
        previous = _row(db, owner, key)
        if (previous["fingerprint"] != fingerprint or previous["request"]["version_ids"] != payload.version_ids
                or previous["status"] != "completed" or not previous["result"]):
            raise AppError("MEMORY_SCOPE", "只能追问同一组选定版本内已完成的任务", status_code=409)
        result = previous["result"]
        items.append({"goal": result["goal"], "summary": result["summary"],
                      "excerpts": [e["citation"]["quote"][:140] for e in result["evidence"][:3]],
                      "stats": result["stats"][:2], "changes": result["changes"][:2]})
        if payload.mode == "auto" and RECALL.fullmatch(payload.goal.strip()):
            items[-1]["replay"] = result["evidence"]
            break
        key = previous["request"].get("previous")
    return list(reversed(items))


def _event(kind, **kwargs):
    return "data: " + json_dumps({"type": kind, **kwargs}) + "\n\n"


def _graph(conn, mode):
    build = supervised_workflow if mode == "auto" else workflow
    return build(SqliteSaver(conn))


def _stream(request, db, owner, sources, key, payload, memory, resume):
    lease = uuid4().hex
    now = time()
    updated = db.run(
        "UPDATE assistant_runs SET status='running',lease=?,updated=? WHERE run_id=? AND owner_id IS ? "
        "AND (status IN ('ready','paused','failed') OR (status='running' AND updated<?))",
        (lease, now, key, owner, now-300))
    if not updated:
        raise AppError("ALREADY_RUNNING", "任务正在运行或已完成", status_code=409)
    app = request.app.state
    model = app.llm_provider if payload.online else MockLLMProvider()
    # A generated query never leaves the server via a remote embedding vendor.
    embedding = app.embedding_provider if app.settings.embedding_provider == "local" else None
    scopes = tuple(Scope(db, (), (v,), owner, MockLLMProvider(), embedding, app.reranker,
                         min_score=app.settings.embedding_min_score, rerank_candidates=app.settings.rerank_candidates)
                   for v in payload.version_ids)
    ctx = Context(sources, scopes, model)
    config = {"configurable": {"thread_id": key}, "recursion_limit": 64}

    def events():
        status = "paused"
        try:
            yield _event("started", run_id=key)
            with db.connection() as conn:
                graph = _graph(conn, payload.mode)
                prior = graph.get_state(config).values if resume else None
                seed = None if prior else {"goal": payload.goal.strip(), "memory": memory, "online": payload.online}
                state = prior or {}
                if not state.get("report"):
                    for state in graph.stream(seed, config, context=ctx, stream_mode="values", durability="sync",
                                              interrupt_after=["plan"] if payload.pause_after_plan and not resume else None):
                        if not db.run("UPDATE assistant_runs SET updated=? WHERE run_id=? AND lease=?", (time(),key,lease)):
                            return
                        if state.get("trace"):
                            yield _event("progress", trace=state["trace"])
                report = state.get("report")
                if report:
                    _current(db, owner, key)
                    if db.run("UPDATE assistant_runs SET status='completed',result=?,lease=NULL,updated=? "
                              "WHERE run_id=? AND lease=?", (json_dumps(report), time(), key, lease)):
                        yield _event("completed", report=report)
                    return
        except Exception as exc:
            status = "failed"
            log.warning("Assistant run interrupted (%s)", type(exc).__name__)
        finally:
            db.run("UPDATE assistant_runs SET status=?,lease=NULL,updated=? WHERE run_id=? AND lease=?",
                   (status, time(), key, lease))
        yield _event(status)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.post("/runs", summary="执行文档任务并流式返回进度")
def start(payload: RunRequest, request: Request, db: SQLiteDatabase = Depends(get_database),
          owner: str | None = Depends(_owner)):
    sources, digest = _load(db, owner, payload.version_ids)
    memory = _memory(db, owner, payload, digest)
    key = "run_" + uuid4().hex
    db.run("INSERT INTO assistant_runs(run_id,owner_id,request,fingerprint,status,updated) VALUES(?,?,?,?,'ready',?)",
           (key, owner, payload.model_dump_json(), digest, time()))
    return _stream(request, db, owner, sources, key, payload, memory, False)


@router.post("/runs/{key}/resume", summary="从已保存的检查点继续")
def resume(key: str, request: Request, db: SQLiteDatabase = Depends(get_database), owner: str | None = Depends(_owner)):
    row, sources = _current(db, owner, key)
    payload = RunRequest.model_validate(row["request"])
    return _stream(request, db, owner, sources, key, payload, _memory(db, owner, payload, row["fingerprint"]), True)


@router.get("/runs/{key}", summary="按用户与版本读取任务")
def get_run(key: str, db: SQLiteDatabase = Depends(get_database), owner: str | None = Depends(_owner)):
    row, _ = _current(db, owner, key)
    status = row["status"]
    if status == "running" and row["updated"] < time()-300:
        status = "paused"
    trace = []
    if status in {"paused", "failed"}:
        with db.connection() as conn:
            snapshot = _graph(conn, row["request"].get("mode")).get_state({"configurable": {"thread_id": key}})
            trace = snapshot.values.get("trace", [])
    return {"run_id": key, "status": status, "goal": row["request"]["goal"], "online": row["request"]["online"],
            "trace": trace, "report": row["result"]}


@router.get("/runs/{key}/report.xlsx", summary="导出多工作表分析报告")
def report_excel(key: str, db: SQLiteDatabase = Depends(get_database), owner: str | None = Depends(_owner)):
    row, _ = _current(db, owner, key)
    if row["status"] != "completed":
        raise AppError("NOT_FINISHED", "请先完成任务", status_code=409)
    return Response(workbook(row["result"]), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="DocPilot.xlsx"', "Cache-Control": "no-store"})
