"""审阅 HTTP 入口、Agent 证据和用户范围的集成回归。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.core.config import Settings
from app.core.middleware import wrap_http_app
from app.infrastructure.database import SQLiteDatabase, json_dumps, json_loads, utc_now
from app.main import create_app


@pytest.fixture
def review_app():
    """构建独立测试应用，允许在启动前注入离线模型。"""

    backend = Path(__file__).resolve().parents[1]
    root = backend / ".test-storage" / uuid4().hex
    root.mkdir(parents=True)
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{(root / 'review.db').as_posix()}",
        upload_dir=root / "uploads",
        embedding_provider="disabled",
        auth_required=False,
        task_workers=1,
    )
    try:
        yield create_app(settings)
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def review_client(review_app):
    """用独立 SQLite 和禁用向量模型的应用测试真实 HTTP 工作流。"""
    with TestClient(wrap_http_app(review_app)) as client:
        yield client, review_app.state.database


def _seed_document(db: SQLiteDatabase, owner_id: str | None, text: str) -> tuple[str, str]:
    """插入一份已索引的合同和真实字符范围，避免测试依赖模型或 PDF 渲染器。"""

    document_id = f"doc_{uuid4().hex}"
    version_id = f"ver_{uuid4().hex}"
    chunk_id = f"chunk_{uuid4().hex}"
    now = utc_now()
    db.run(
        "INSERT INTO documents(document_id,owner_id,display_name,filename,mime_type,status,"
        "latest_version_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (document_id, owner_id, "测试合同", "contract.pdf", "application/pdf", "indexed", version_id, now, now),
    )
    db.run(
        "INSERT INTO document_versions(version_id,document_id,version_number,filename,mime_type,"
        "size_bytes,content_sha256,object_key,status,extracted_text,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (version_id, document_id, 1, "contract.pdf", "application/pdf", len(text.encode()),
         uuid4().hex, "test.pdf", "indexed", text, now, now),
    )
    db.run(
        "INSERT INTO chunks(chunk_id,document_id,version_id,page,text,char_start,char_end,"
        "content_sha256,section_path,token_estimate,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (chunk_id, document_id, version_id, 1, text, 0, len(text), uuid4().hex,
         "合同条款", len(text), now),
    )
    return document_id, version_id


def test_chat_reranks_before_top_k_and_falls_back_on_invalid_scores(review_app, monkeypatch):
    """从 HTTP 入口验证候选前移、范围隔离、引用坐标与回退。"""
    query = "付款期限"
    distractor = "付款期限以付款期限补充协议为准。"
    answer = "验收合格后30日内付款。"

    class TestReranker:
        invalid = False

        def rank(self, question, passages):
            assert question == query
            assert passages == [distractor, answer]
            return [0.0, float("nan") if self.invalid else 0.9]

    ranker = TestReranker()
    monkeypatch.setattr("app.main.create_reranker", lambda _: ranker)
    with TestClient(wrap_http_app(review_app)) as client:
        db = review_app.state.database
        first_id, first_version = _seed_document(db, None, distractor)
        second_id, second_version = _seed_document(db, None, answer)
        _seed_document(db, None, "范围之外的付款期限是15日。")
        scope = {"document_ids": [first_id, second_id]}
        session = client.post("/api/v1/chat/sessions", json=scope)
        assert session.status_code == 201
        path = f"/api/v1/chat/{session.json()['session_id']}/ask"
        body = {**scope, "question": query, "top_k": 1}

        response = client.post(path, json=body)
        assert response.status_code == 200
        citation, = response.json()["citations"]
        assert citation["version_id"] == second_version
        assert answer[citation["char_start"]:citation["char_end"]] == citation["quote"] == answer
        assert response.json()["status"] == "answered"

        ranker.invalid = True
        response = client.post(path, json=body)
        assert response.status_code == 200
        citation, = response.json()["citations"]
        assert citation["version_id"] == first_version
        assert citation["quote"] == distractor
        assert response.json()["status"] == "insufficient_evidence"
        assert response.json()["answer"] is None


def test_chat_only_answers_with_replayable_question_specific_evidence(review_client):
    """付款期限不能充当违约金依据，冲突与无法回放时均不作答。"""
    client, db = review_client
    direct, _ = _seed_document(db, None, "验收合格后30日内付款。")
    conflicting, _ = _seed_document(db, None, "验收合格后60日内付款。")
    invoice, _ = _seed_document(db, None, "收到有效发票后30日内付款。")
    partial, _ = _seed_document(db, None, "合同金额：100万元，具体以补充协议为准。")
    prefix = "合同金额：100万元"
    db.run("UPDATE chunks SET text=?,char_end=? WHERE document_id=?", (prefix, len(prefix), partial))
    session = client.post(
        "/api/v1/chat/sessions", json={"document_ids": [direct, conflicting, invoice, partial]},
    )
    session.raise_for_status()
    path = f"/api/v1/chat/{session.json()['session_id']}/ask"

    def ask(question, document_ids):
        response = client.post(path, json={"question": question, "document_ids": document_ids})
        response.raise_for_status()
        return response.json()

    result = ask("验收后多久付款？", [direct])
    assert result["evidence_status"] == "supported"
    assert "验收合格后30日内付款。" in result["answer"]

    for question, scope, expected in (
        ("逾期付款的违约金是多少？", [direct], "related_insufficient"),
        ("验收后多久付款？", [invoice], "related_insufficient"),
        ("验收后多久付款？", [direct, conflicting], "related_insufficient"),
        ("合同金额是多少？", [partial], "related_insufficient"),
        ("联系电话是多少？", [direct], "not_found"),
    ):
        result = ask(question, scope)
        assert result["status"] == "insufficient_evidence"
        assert result["evidence_status"] == expected
        assert result["answer"] is None and result["needs_confirmation"]
        assert result["reason"].startswith("无依据")
        assert bool(result["citations"]) == (expected == "related_insufficient")

    db.run("UPDATE chunks SET text=? WHERE document_id=?", ("验收合格后90日内付款。", direct))
    mismatch = ask("验收后多久付款？", [direct])
    assert mismatch["answer"] is None and mismatch["citations"] == []
    assert mismatch["status"] == "insufficient_evidence"


def test_chat_model_selects_verified_original_evidence(review_client, review_app):
    client, db = review_client
    quote = "设备采购采用分批验收。"
    text = f"项目说明。{quote}验收合格后30日内付款。"
    document_id, _ = _seed_document(db, None, text)
    scope = {"document_ids": [document_id]}
    session = client.post("/api/v1/chat/sessions", json=scope).raise_for_status().json()
    endpoint = f"/api/v1/chat/{session['session_id']}/ask"

    class ModelProvider:
        provider_name = "test-model"
        calls = 0
        forged = False

        def generate(self, prompt, *, response_schema):
            self.calls += 1
            evidence, = json_loads(prompt.split("\n输入：", 1)[1], {})["evidence"]
            return json_dumps({"spans": [{"citation_id": evidence["citation_id"],
                                         "quote": "设备采购采用统一验收。" if self.forged else quote}]})

    provider = ModelProvider()
    review_app.state.llm_provider = provider
    question = {**scope, "question": "设备采购的验收方式是什么？"}
    answer = client.post(endpoint, json=question).raise_for_status().json()
    assert answer["answer_source"] == "llm" and quote in answer["answer"]
    citation, = answer["citations"]
    assert text[citation["char_start"]:citation["char_end"]] == citation["quote"] == quote

    provider.forged = True
    rejected = client.post(endpoint, json=question).raise_for_status().json()
    assert rejected["answer"] is None and rejected["model_status"] == "unverified"
    guard = client.post(endpoint, json={**scope, "question": "逾期付款的违约金是多少？"}).raise_for_status().json()
    assert guard["answer"] is None and provider.calls == 2


def test_chat_answers_total_from_full_original_clause_for_synonymous_questions(review_client):
    """金额跨行时，从同一页补齐大小写及前提，并精确回放证据。"""

    client, db = review_client
    header = "第三条 合同金额\n\n"
    amount = "在服务符合约定的前提下，合同金额小写：1500000\n\n大写：壹佰伍拾万元整"
    text = header + amount + "\n\n履约保证金另行约定。"
    doc_id, version_id = _seed_document(db, None, text)
    db.run("UPDATE document_versions SET parsed_content=? WHERE version_id=?", (
        json_dumps({"pages": [{"page": 1, "text": text, "text_source": "native"}]}), version_id,
    ))
    preview_end = text.index("\n\n大写")
    db.run("UPDATE chunks SET text=?,char_end=? WHERE version_id=?", (text[:preview_end], preview_end, version_id))
    scope = {"version_ids": [version_id]}
    session = client.post("/api/v1/chat/sessions", json=scope)
    session.raise_for_status()
    path = f"/api/v1/chat/{session.json()['session_id']}/ask"

    for question in ("合同金额是多少？", "请问合同载明的合同总金额是多少？"):
        response = client.post(path, json={**scope, "question": question})
        response.raise_for_status()
        result = response.json()
        citation, = result["citations"]
        assert result["evidence_status"] == "supported" and amount in result["answer"]
        assert citation["document_id"] == doc_id and citation["version_id"] == version_id
        assert citation["page"] == 1 and citation["char_start"] == len(header)
        assert text[citation["char_start"]:citation["char_end"]] == citation["quote"] == amount

    for question in ("预算金额是多少？", "保证金是合同总价的多少？", "最终结算金额是多少？"):
        response = client.post(path, json={**scope, "question": question})
        response.raise_for_status()
        assert response.json()["answer"] is None


def test_chat_refuses_total_when_another_page_disagrees(review_client):
    """检索只找到一页时，仍按同一版本核对其他页的明确总价。"""

    client, db = review_client
    first, second = "合同金额为100万元。", "合同总价为120万元。"
    _, version_id = _seed_document(db, None, first + "\n\n" + second)
    pages = [{"page": index, "text": text} for index, text in enumerate((first, second), 1)]
    db.run("UPDATE document_versions SET parsed_content=? WHERE version_id=?", (
        json_dumps({"pages": pages}), version_id,
    ))
    db.run("UPDATE chunks SET text=?,char_end=? WHERE version_id=?", (first, len(first), version_id))
    scope = {"version_ids": [version_id]}
    session = client.post("/api/v1/chat/sessions", json=scope)
    session.raise_for_status()
    response = client.post(f"/api/v1/chat/{session.json()['session_id']}/ask", json={
        **scope, "question": "合同金额是多少？", "top_k": 1,
    })
    response.raise_for_status()
    result = response.json()
    assert result["evidence_status"] == "related_insufficient" and result["answer"] is None
    assert "不同的总价" in result["reason"]


def _check_source(db, kind, text, *, owner_id=None, text_source="native"):
    """给跨文档核对提供带原页和字符坐标的已索引测试版本。"""

    document, version = _seed_document(db, owner_id, text)
    db.run("UPDATE documents SET document_type=? WHERE document_id=?", (kind, document))
    db.run("UPDATE document_versions SET parsed_content=? WHERE version_id=?", (
        json_dumps({"pages": [{"page": 1, "text": text, "text_source": text_source}]}), version,
    ))
    return document, version


@pytest.mark.parametrize("kind", ["contract", "policy", "tender", "bid", "other"])
def test_document_checks_compare_exact_clauses_across_types(review_client, kind):
    client, db = review_client
    left_text, right_text = "验收标准：按交付清单逐项确认。", "验收标准：按测试报告确认。"
    _, left = _check_source(db, kind, left_text)
    _, right = _check_source(db, "other", right_text)
    scope = {"left_version_id": left, "right_version_id": right}
    candidates = client.post("/api/v1/document-checks/candidates", json={**scope, "query": "验收标准"})
    candidates.raise_for_status()
    assert candidates.json()["left"][0]["quote"] == left_text
    assert candidates.json()["right"][0]["quote"] == right_text

    body = {**scope, "mode": "clause_text", "item": "验收标准",
            "left_evidence": {"page": 1, "quote": left_text}, "right_evidence": {"page": 1, "quote": right_text}}
    result = client.post("/api/v1/document-checks", json=body)
    assert result.status_code == 201
    data = result.json()
    assert data["status"] == "difference"
    for side, version, text in (("left", left, left_text), ("right", right, right_text)):
        citation = data[side]["citation"]
        assert citation["version_id"] == version
        assert text[citation["char_start"]:citation["char_end"]] == citation["quote"]

    missing = client.post("/api/v1/document-checks", json={**body, "right_evidence": None})
    assert missing.status_code == 201 and missing.json()["status"] == "insufficient_evidence"


@pytest.mark.parametrize(("award_text", "expected"), [
    ("中标金额（含税）：人民币1,000,000.00元。", "match"),
    ("成交金额为人民币99万元，含税。", "difference"),
    ("中标金额（不含税）：人民币100万元。", "basis_unconfirmed"),
    ("中标金额为人民币100万元。", "basis_unconfirmed"),
    ("中标金额为人民币100万元，含税年度总价。", "basis_unconfirmed"),
    ("采购预算为人民币100万元。", "insufficient_evidence"),
    ("拟中标金额为人民币100万元，含税。", "insufficient_evidence"),
    ("中标金额为人民币100万元，含税。\n成交金额为人民币120万元，含税。", "insufficient_evidence"),
])
def test_document_checks_compare_procurement_totals_only_with_matching_basis(review_client, award_text, expected):
    client, db = review_client
    header = "项目编号：TEST-001\n标包号：01\n供应商名称：测试供应商\n"
    _, left = _check_source(db, "contract", header + "合同总价（含税）：100万元。")
    _, right = _check_source(db, "other", header + award_text)
    response = client.post("/api/v1/document-checks", json={
        "left_version_id": left, "right_version_id": right, "mode": "procurement_total", "item": "采购总价",
    })
    assert response.status_code == 201
    data = response.json()
    assert data["status"] == expected
    assert data["left"]["citation"]["quote"] == "合同总价（含税）：100万元。"
    assert data["left"]["scope"]["project"]["citation"]["quote"] == "项目编号：TEST-001"


def test_document_checks_do_not_equate_totals_from_different_lots(review_client):
    client, db = review_client
    _, left = _check_source(db, "contract", "项目编号：TEST-001\n标包号：1\n乙方：测试供应商\n合同总价（含税）：100万元。")
    _, right = _check_source(db, "other", "项目编号：TEST-001\n标包号：2\n成交供应商：测试供应商\n成交金额（含税）：100万元。")
    response = client.post("/api/v1/document-checks", json={
        "left_version_id": left, "right_version_id": right, "mode": "procurement_total", "item": "采购总价",
    })
    assert response.status_code == 201
    assert response.json()["status"] == "basis_unconfirmed"
    assert "标包不一致" in response.json()["reason"]


def test_document_checks_reject_bad_evidence_and_inaccessible_versions(review_client):
    client, db = review_client
    text = "保密期限自终止日起两年。"
    _, left = _check_source(db, "policy", text)
    _, ocr = _check_source(db, "other", text, text_source="ocr")
    _, private = _check_source(db, "other", text, owner_id="other-user")
    body = {"left_version_id": left, "mode": "clause_text", "item": "保密期限",
            "left_evidence": {"page": 1, "quote": text}, "right_evidence": {"page": 1, "quote": text}}
    assert client.post("/api/v1/document-checks", json={**body, "right_version_id": private}).status_code == 404
    assert client.post("/api/v1/document-checks/candidates", json={
        "left_version_id": left, "right_version_id": private, "query": "保密期限",
    }).status_code == 404
    response = client.post("/api/v1/document-checks", json={**body, "right_version_id": ocr})
    assert response.status_code == 422 and response.json()["error"]["code"] == "CHECK_EVIDENCE_UNVERIFIED"
    response = client.post("/api/v1/document-checks", json={**body, "right_version_id": left})
    assert response.status_code == 422


def test_document_checks_keep_decision_history_separate_from_automatic_result(review_client, review_app, legacy_identity):
    client, db = review_client
    left_doc, left = _check_source(db, "tender", "交付地点：甲仓库。")
    right_doc, right = _check_source(db, "bid", "交付地点：乙仓库。")
    body = {"left_version_id": left, "right_version_id": right, "mode": "clause_text", "item": "交付地点",
            "left_evidence": {"page": 1, "quote": "交付地点：甲仓库。"}, "right_evidence": {"page": 1, "quote": "交付地点：乙仓库。"}}
    first = client.post("/api/v1/document-checks", json=body, headers={"Idempotency-Key": "check-01"}).json()
    check_id = first["check_id"]
    replay = client.post("/api/v1/document-checks", json=body, headers={"Idempotency-Key": "check-01"})
    assert replay.json()["check_id"] == check_id
    mismatch = client.post("/api/v1/document-checks", json={**body, "item": "其他"}, headers={"Idempotency-Key": "check-01"})
    assert mismatch.status_code == 409
    path = f"/api/v1/document-checks/{check_id}"
    first_decision = {"decision": "needs_material", "note": "确认交付依据", "expected_version": 1}
    updated = client.post(path + "/decision", json=first_decision)
    assert updated.json()["version"] == 2
    assert client.post(path + "/decision", json=first_decision).status_code == 409
    updated = client.post(path + "/decision", json={"decision": "returned", "note": "按已确认的要求修订", "expected_version": 2})
    assert updated.json()["version"] == 3
    assert [entry["decision"] for entry in updated.json()["decisions"]] == ["needs_material", "returned"]
    for document in (left_doc, right_doc):
        history = client.get("/api/v1/document-checks", params={"document_id": document}).json()
        assert [item["check_id"] for item in history["items"]] == [check_id]
    exported = client.get(path + "/report")
    assert exported.json() == updated.json() and exported.json()["status"] == "difference"
    assert exported.headers["content-disposition"].endswith('.json"')

    _, headers = legacy_identity(db, review_app.state.settings.jwt_secret, "different-check@example.invalid")
    assert client.get(path, headers=headers).status_code == 404
    assert client.get(path + "/report", headers=headers).status_code == 404
    assert client.post(path + "/decision", headers=headers, json=first_decision).status_code == 404


def _wait_for_task(client: TestClient, task_id: str, headers: dict[str, str] | None = None) -> dict:
    """有限轮询后台任务，避免测试依赖线程调度时机。"""

    for _ in range(200):
        response = client.get(f"/api/v1/tasks/{task_id}", headers=headers)
        assert response.status_code == 200
        task = response.json()
        if task["status"] in {"succeeded", "waiting_human", "failed"}:
            return task
        time.sleep(0.01)
    raise AssertionError("审阅任务未在预期时间内结束")


def test_review_api_runs_agent_and_persists_real_evidence(review_client):
    """入口真正运行 Agent；引用必须来自所选版本的已索引原文。"""

    client, db = review_client
    source = "合同金额：人民币120万元。合同期限：365天。付款期限：60天。高风险：乙方承担无限责任。"
    document_id, version_id = _seed_document(db, None, source)
    created = client.post(
        "/api/v1/reviews",
        json={"document_ids": [document_id]},
        headers={"Idempotency-Key": "same-contract-review"},
    )
    assert created.status_code == 202
    replay = client.post(
        "/api/v1/reviews",
        json={"document_ids": [document_id]},
        headers={"Idempotency-Key": "same-contract-review"},
    )
    assert replay.json() == created.json()
    review_id = created.json()["review_id"]
    task = _wait_for_task(client, created.json()["task_id"])
    assert task["status"] in {"succeeded", "waiting_human"}, task

    workflow = client.get(f"/api/v1/reviews/{review_id}/workflow")
    assert workflow.status_code == 200
    state = workflow.json()["state"]
    assert state["task_type"] == "review"
    assert state["node_results"]["verify"]["status"] == "succeeded"
    assert state["evidence"]
    for citation in state["evidence"]:
        assert citation["document_id"] == document_id
        assert citation["version_id"] == version_id
        assert citation["quote"] in source

    findings = client.get(f"/api/v1/reviews/{review_id}/findings").json()["items"]
    assert findings, "明确标注的高风险合同应产生可核验的风险项"
    for finding in findings:
        assert finding["document_id"] == document_id
        assert finding["version_id"] == version_id
        assert all(citation["quote"] in source for citation in finding["citations"])
    report = client.get(f"/api/v1/reviews/{review_id}/report?format=json")
    assert report.status_code == 200
    assert report.json()["agent"]["fields"]
    # 全部风险确认后，审阅和后台任务都应离开人工等待状态。
    for finding in findings:
        decided = client.post(
            f"/api/v1/reviews/{review_id}/findings/{finding['finding_id']}/decision",
            json={"decision": "approved", "note": "人工确认", "expected_version": finding["version"]},
        )
        assert decided.status_code == 200
    assert client.get(f"/api/v1/reviews/{review_id}").json()["status"] == "completed"
    assert client.get(f"/api/v1/tasks/{created.json()['task_id']}").json()["status"] == "succeeded"
    # 同一合同再次审阅应有自己的风险项，不能被全局 finding_id 去重掉。
    next_review = client.post("/api/v1/reviews", json={"document_ids": [document_id]}).json()
    assert _wait_for_task(client, next_review["task_id"])["status"] == "waiting_human"
    next_findings = client.get(f"/api/v1/reviews/{next_review['review_id']}/findings").json()["items"]
    assert next_findings
    assert next_findings[0]["finding_id"] != findings[0]["finding_id"]


def test_review_idempotency_replays_after_scope_changes_and_rejects_conflicts(review_client):
    """A valid replay returns the original IDs without revalidating mutable document state."""

    client, db = review_client
    first_document_id, _ = _seed_document(db, None, "合同金额：100万元。付款期限：30天。")
    second_document_id, _ = _seed_document(db, None, "合同金额：200万元。付款期限：60天。")
    headers = {"Idempotency-Key": "review-replay-after-change"}
    created = client.post("/api/v1/reviews", json={"document_ids": [first_document_id]}, headers=headers)
    assert created.status_code == 202
    _wait_for_task(client, created.json()["task_id"])

    # The original resource may change after creation. Replaying the same
    # client operation must still return its original resource identifiers.
    db.run("UPDATE documents SET status='failed' WHERE document_id=?", (first_document_id,))
    replay = client.post("/api/v1/reviews", json={"document_ids": [first_document_id]}, headers=headers)
    assert replay.status_code == 202
    assert replay.json() == created.json()

    conflict = client.post("/api/v1/reviews", json={"document_ids": [second_document_id]}, headers=headers)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert db.one("SELECT COUNT(*) AS total FROM reviews")["total"] == 1
    assert db.one("SELECT COUNT(*) AS total FROM tasks")["total"] == 1
    assert db.one("SELECT COUNT(*) AS total FROM idempotency_keys WHERE operation='review'")["total"] == 1


def test_review_idempotency_treats_reordered_scope_as_the_same_request(review_client):
    """Document order has no business meaning, so it must not create another Agent task."""

    client, db = review_client
    first_document_id, _ = _seed_document(db, None, "合同金额：100万元。")
    second_document_id, _ = _seed_document(db, None, "合同金额：200万元。")
    headers = {"Idempotency-Key": "review-scope-order"}
    first = client.post(
        "/api/v1/reviews",
        json={"document_ids": [first_document_id, second_document_id]},
        headers=headers,
    )
    second = client.post(
        "/api/v1/reviews",
        json={"document_ids": [second_document_id, first_document_id]},
        headers=headers,
    )
    assert first.status_code == second.status_code == 202
    assert second.json() == first.json()
    assert db.one("SELECT COUNT(*) AS total FROM reviews")["total"] == 1
    assert db.one("SELECT COUNT(*) AS total FROM tasks")["total"] == 1


def test_review_idempotency_concurrent_requests_create_one_review_and_task(review_client):
    """Concurrent HTTP retries claim one key and cannot leave an orphan Review."""

    client, db = review_client
    document_id, _ = _seed_document(db, None, "合同金额：100万元。付款期限：30天。")
    headers = {"Idempotency-Key": "review-concurrent-claim"}

    def create_once():
        return client.post("/api/v1/reviews", json={"document_ids": [document_id]}, headers=headers)

    # A pool creates real overlapping route calls instead of relying on two
    # sequential requests that cannot expose a select-then-insert race.
    with ThreadPoolExecutor(max_workers=12) as executor:
        responses = list(executor.map(lambda _index: create_once(), range(12)))

    assert {response.status_code for response in responses} == {202}
    identifiers = {(response.json()["review_id"], response.json()["task_id"]) for response in responses}
    assert len(identifiers) == 1
    assert db.one("SELECT COUNT(*) AS total FROM reviews")["total"] == 1
    assert db.one("SELECT COUNT(*) AS total FROM tasks")["total"] == 1
    assert db.one("SELECT COUNT(*) AS total FROM task_events")["total"] >= 1
    assert db.one("SELECT COUNT(*) AS total FROM idempotency_keys WHERE operation='review'")["total"] == 1
    _wait_for_task(client, next(iter(identifiers))[1])


def test_review_creation_rolls_back_when_task_persistence_fails(review_client):
    """A Task insertion failure cannot leave a Review or idempotency record behind."""

    client, db = review_client
    document_id, _ = _seed_document(db, None, "合同金额：100万元。")
    db.run(
        "CREATE TRIGGER reject_review_task BEFORE INSERT ON tasks "
        "WHEN NEW.task_type='review' "
        "BEGIN SELECT RAISE(ABORT, 'injected review task failure'); END"
    )
    # The outer ASGI wrapper deliberately re-raises unexpected exceptions in
    # TestClient mode after emitting the production 500 response.
    with pytest.raises(RuntimeError, match="IntegrityError"):
        client.post(
            "/api/v1/reviews",
            json={"document_ids": [document_id]},
            headers={"Idempotency-Key": "review-transaction-rollback"},
        )
    assert db.one("SELECT COUNT(*) AS total FROM reviews")["total"] == 0
    assert db.one("SELECT COUNT(*) AS total FROM tasks")["total"] == 0
    assert db.one("SELECT COUNT(*) AS total FROM task_events")["total"] == 0
    assert db.one("SELECT COUNT(*) AS total FROM idempotency_keys WHERE operation='review'")["total"] == 0


def test_review_scope_blocks_anonymous_and_foreign_versions(review_client, review_app, legacy_identity):
    """匿名身份不能读取历史账号资源，比较接口不能引用范围外版本。"""

    client, db = review_client
    secret = review_app.state.settings.jwt_secret
    first, first_headers = legacy_identity(db, secret, "review-a@example.invalid")
    second, second_headers = legacy_identity(db, secret, "review-b@example.invalid")
    first_doc, first_version = _seed_document(db, first, "合同金额：100万元。")
    _, second_version = _seed_document(db, second, "合同金额：200万元。")

    assert client.post("/api/v1/reviews", json={"version_ids": [first_version]}).status_code == 404
    assert client.post("/api/v1/reviews", json={"version_ids": [second_version]}, headers=first_headers).status_code == 404
    created = client.post("/api/v1/reviews", json={"document_ids": [first_doc]}, headers=first_headers)
    assert created.status_code == 202
    review_id = created.json()["review_id"]
    task_id = created.json()["task_id"]
    assert client.get(f"/api/v1/reviews/{review_id}").status_code == 404
    assert client.get(f"/api/v1/reviews/{review_id}/workflow", headers=second_headers).status_code == 404
    assert client.get(f"/api/v1/tasks/{task_id}").status_code == 404
    assert client.get(f"/api/v1/documents/{first_doc}").status_code == 404
    compared = client.post(
        f"/api/v1/reviews/{review_id}/compare",
        json={"base_version_id": first_version, "target_version_id": second_version},
        headers=first_headers,
    )
    assert compared.status_code == 404


def test_screening_starts_agent_only_for_matching_documents(review_client):
    """深度分析只为命中的合同创建审阅，非命中合同没有子任务。"""

    client, db = review_client
    first_doc, _ = _seed_document(db, None, "合同金额：200万元。高风险：无限责任。")
    second_doc, _ = _seed_document(db, None, "合同金额：50万元。")
    db.run("UPDATE documents SET extracted_facts=? WHERE document_id=?", ('{"amount":2000000}', first_doc))
    db.run("UPDATE documents SET extracted_facts=? WHERE document_id=?", ('{"amount":500000}', second_doc))

    ambiguous = client.post(
        "/api/v1/documents/screen",
        json={"document_ids": [first_doc], "query": "金额超过100万元"},
    )
    assert ambiguous.status_code == 422
    assert ambiguous.json()["error"]["code"] == "SCREENING_CONDITIONS_REQUIRED"

    request = {
        "document_ids": [first_doc, second_doc],
        "query": "金额超过100万元",
        "conditions": {"amount": {"field": "amount", "operator": "gt", "value": 1000000}},
        "deep_analysis": True,
    }
    created = client.post(
        "/api/v1/documents/screen",
        json=request,
        headers={"Idempotency-Key": "screen-and-review"},
    )
    assert created.status_code == 202
    replay = client.post(
        "/api/v1/documents/screen",
        json=request,
        headers={"Idempotency-Key": "screen-and-review"},
    )
    assert replay.json() == created.json()
    assert _wait_for_task(client, created.json()["task_id"])["status"] == "succeeded"
    result = client.get(f"/api/v1/tasks/{created.json()['task_id']}/screening-result").json()
    assert result["total"] == 2
    assert result["matched"] == 1
    matched = next(item for item in result["items"] if item["document_id"] == first_doc)
    unmatched = next(item for item in result["items"] if item["document_id"] == second_doc)
    assert matched["review_id"] and matched["review_task_id"]
    assert "review_id" not in unmatched
    assert _wait_for_task(client, matched["review_task_id"])["status"] in {"succeeded", "waiting_human"}
    assert client.get(f"/api/v1/reviews/{matched['review_id']}/workflow").json()["state"]


def test_legacy_fact_cache_does_not_override_contract_source(review_client):
    """已有文档的旧金额和旧风险不能继续影响详情、筛选和新审阅。"""
    client, db = review_client
    document, version = _seed_document(
        db, None, "履约保证金金额为10万元。合同金额：200万元。合同约定不承担无限责任。"
    )
    legacy = '{"amount":100000,"risk":"high"}'
    db.run("UPDATE documents SET extracted_facts=? WHERE document_id=?", (legacy, document))
    db.run("UPDATE document_versions SET extracted_facts=? WHERE version_id=?", (legacy, version))
    detail = client.get(f"/api/v1/documents/{document}")
    detail.raise_for_status()
    assert detail.json()["facts"]["amount"] == 2_000_000
    assert detail.json()["facts"]["risk"] is None

    screening = client.post("/api/v1/documents/screen", json={
        "document_ids": [document],
        "query": "金额超过100万元",
        "conditions": {"amount": {"field": "amount", "operator": "gt", "value": 1000000}},
        "deep_analysis": True,
    })
    screening.raise_for_status()
    task_id = screening.json()["task_id"]
    assert _wait_for_task(client, task_id)["status"] == "succeeded"
    item, = client.get(f"/api/v1/tasks/{task_id}/screening-result").json()["items"]
    assert item["matched"]
    assert _wait_for_task(client, item["review_task_id"])["status"] == "succeeded"
    review_id = item["review_id"]
    workflow = client.get(f"/api/v1/reviews/{review_id}/workflow").json()["state"]
    amount, = (field for field in workflow["report"]["fields"] if field["name"] == "amount")
    assert amount["value"] == 2_000_000
    assert workflow["report"]["risks"] == []


def test_human_supplement_creates_new_task_and_keeps_original_snapshot(review_client):
    """缺证据可补证；错误引文、越界版本和重复提交不改变任务。"""
    client, db = review_client
    header = "文本说明。"
    text = header + "合同金额为100万元。"
    document, version = _seed_document(db, None, text)
    _, other_version = _seed_document(db, None, text)
    db.run("UPDATE document_versions SET parsed_content=? WHERE version_id=?",
           (json_dumps({"pages": [{"page": 1, "text": text}]}), version))
    db.run("UPDATE chunks SET text=?,char_end=? WHERE version_id=?", (header, len(header), version))

    opened = client.post("/api/v1/reviews", json={"document_ids": [document]})
    opened.raise_for_status()
    review_id = opened.json()["review_id"]
    previous_task = opened.json()["task_id"]
    assert _wait_for_task(client, previous_task)["status"] == "waiting_human"
    route = f"/api/v1/reviews/{review_id}"
    snapshot = client.get(route + "/workflow").json()
    assert snapshot["state"]["node_results"]["retrieve"]["output"]["issues"][0]["code"] == "not_retrieved"
    body = {"version_id": version, "page": 1, "quote": "合同金额为100万元", "note": "人工核对金额", "expected_version": 1}
    assert client.post(route + "/supplement", json={**body, "version_id": other_version}).status_code == 404
    assert client.post(route + "/supplement", json={**body, "quote": "合同金额为200万元"}).status_code == 422
    started = client.post(route + "/supplement", json=body)
    started.raise_for_status()
    assert client.post(route + "/supplement", json=body).status_code == 409
    next_task = started.json()["task_id"]
    assert next_task != previous_task
    assert _wait_for_task(client, next_task)["status"] == "succeeded"
    assert client.get(f"/api/v1/tasks/{previous_task}").json()["status"] == "cancelled"
    assert client.get(route + "/workflow", params={"task_id": previous_task}).json()["state"]["report"] is None
    current = client.get(route + "/workflow").json()
    assert current["task_id"] == next_task
    assert current["version"] == 2
    report = current["state"]["report"]
    assert report["supplement"]["previous_task_id"] == previous_task
    amount, = (field for field in report["fields"] if field["name"] == "amount")
    assert amount["value"] == 1_000_000
    assert amount["citations"][0]["quote"] == "合同金额为100万元。"
    assert "人工核对金额" in client.get(route + "/report", params={"format": "markdown"}).text


@pytest.mark.parametrize(("source_kind", "expected_issue"), [
    ("empty", "parse_incomplete"), ("ocr", "ocr_unconfirmed"),
])
def test_review_distinguishes_pages_that_need_human_confirmation(review_client, source_kind, expected_issue):
    """解析缺页和未经人工核对的 OCR，有明确状态且不能出自动结论。"""
    client, db = review_client
    text = "合同金额为100万元。"
    document, version = _seed_document(db, None, text)
    pages = [{"page": 1, "text": text, "text_source": "ocr" if source_kind == "ocr" else "native"}]
    if source_kind == "empty":
        pages.append({"page": 2, "text": ""})
    db.run("UPDATE document_versions SET parsed_content=?,extracted_text=? WHERE version_id=?",
           (json_dumps({"pages": pages}), "\n\n".join(page["text"] for page in pages), version))
    opened = client.post("/api/v1/reviews", json={"document_ids": [document]})
    opened.raise_for_status()
    task_id = opened.json()["task_id"]
    assert _wait_for_task(client, task_id)["status"] == "waiting_human"
    route = f"/api/v1/reviews/{opened.json()['review_id']}"
    state = client.get(route + "/workflow").json()["state"]
    assert state["node_results"]["retrieve"]["output"]["issues"][0]["code"] == expected_issue
    assert state["report"] is None
    if source_kind == "ocr":
        body = {"version_id": version, "page": 1, "quote": text, "note": "已对照原件", "expected_version": 1}
        assert client.post(route + "/supplement", json={**body, "quote": "100万元"}).status_code == 422
        resumed = client.post(route + "/supplement", json=body)
        resumed.raise_for_status()
        assert _wait_for_task(client, resumed.json()["task_id"])["status"] == "succeeded"


def test_compare_endpoint_uses_verified_two_sided_agent_citations(review_client):
    """同一合同的两个版本通过 Agent 比较，并能回到双方原文位置。"""

    client, db = review_client
    base_text = "付款期限：30天。"
    target_text = "付款期限：60天。"
    document_id, base_version = _seed_document(db, None, base_text)
    target_version = f"ver_{uuid4().hex}"
    now = utc_now()
    db.run(
        "UPDATE document_versions SET parsed_content=? WHERE version_id=?",
        (json_dumps({"pages": [{"page": 1, "section": "付款", "text": base_text}]}), base_version),
    )
    db.run(
        "INSERT INTO document_versions(version_id,document_id,version_number,filename,mime_type,"
        "size_bytes,content_sha256,object_key,status,parsed_content,extracted_text,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (target_version, document_id, 2, "contract-v2.pdf", "application/pdf", len(target_text.encode()),
         uuid4().hex, "test-v2.pdf", "indexed",
         json_dumps({"pages": [{"page": 1, "section": "付款", "text": target_text}]}), target_text, now, now),
    )
    created = client.post("/api/v1/reviews", json={"document_ids": [document_id]})
    assert created.status_code == 202
    result = client.post(
        f"/api/v1/reviews/{created.json()['review_id']}/compare",
        json={"base_version_id": base_version, "target_version_id": target_version},
    )
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["changed"] is True
    assert body["changes"][0]["base_citation"]["quote"] == base_text
    assert body["changes"][0]["target_citation"]["quote"] == target_text
    assert {item["version_id"] for item in body["citations"]} == {base_version, target_version}
