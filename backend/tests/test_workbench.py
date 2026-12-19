"""Offline API, model transport and checkpoint acceptance tests."""
import io
import json

import httpx
import pytest
from openpyxl import load_workbook

from app.infrastructure.llm.client import OpenAICompatibleLLMProvider
from test_agent_review_api import _seed_document, review_app, review_client  # noqa: F401
from test_document_comparison_agent import upload
from test_llm_evidence import _settings

BASE = "/api/v1/assistant/runs"
TABLE = """| 类别 | 金额 | 完成率 | 数量 | 编号 |
|---|---|---|---|---|
| 设备 | 1,000.50 | 10% | 12件 | 100 |
| 设备 | 50.50 | 30% | 5人 | 200 |
| 人工 | 800 | 20% | 6件 | 300 |
"""


def collect(r):
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    data = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
    assert data[0]["type"] == "started" and data[1]["type"] == "progress"
    return data[0]["run_id"], data[-1]


def ask(client, ids, goal, **args):
    return collect(client.post(BASE, json={"version_ids": ids, "goal": goal, **args}))


def test_checkpoint_filter_and_excel(review_client):
    client, db = review_client
    version = upload(client, "统计", TABLE, "other")
    key, status = ask(client, [version], "统计表格，类别=设备", pause_after_plan=True)
    path = BASE + "/" + key
    assert status["type"] == "paused"
    restored = client.get(path).json()
    assert restored["status"] == "paused"
    assert [step["node"] for step in restored["trace"]] == ["plan"]
    assert client.get(path + "/report.xlsx").status_code == 409
    assert db.one("SELECT count(*) n FROM checkpoints WHERE thread_id=?", (key,))["n"] > 0
    _, out = collect(client.post(path + "/resume"))
    report = out["report"]
    assert sum(t["node"] == "plan" for t in report["trace"]) == 1
    assert [s["column"] for s in report["stats"]] == ["金额", "完成率"]
    amount, rate = report["stats"]
    assert amount["total"] == "1051" and amount["mean"] == "525.5"
    assert rate["total"] is None and rate["mean"] == "20"
    assert client.post(path + "/resume").status_code == 409
    assert client.get(path).json()["report"] == report
    book = load_workbook(io.BytesIO(client.get(path + "/report.xlsx").content))
    assert book["数值统计"]["G2"].value == 1051
    assert book["原文证据"]["F2"].value.startswith("| 类别")
    assert len(report["evidence"]) == 1


def test_excel_keeps_long_decimals(review_client):
    client, _ = review_client
    version = upload(client, "精度", TABLE.replace("1,000.50", "12345678901234.12"), "other")
    key, _ = ask(client, [version], "统计表格「金额」")
    book = load_workbook(io.BytesIO(client.get(f"{BASE}/{key}/report.xlsx").content))
    assert book["数值统计"]["G2"].value == "12345678902084.62"


def test_formulas_in_goal_stay_plain_text(review_client):
    client, _ = review_client
    key, _ = ask(client, [upload(client, "表", TABLE)], "=1+2")
    book = load_workbook(io.BytesIO(client.get(f"{BASE}/{key}/report.xlsx").content))
    assert book["任务"]["B2"].data_type == "s"


def test_no_cross_owner_history_and_no_stale_export(review_client):
    client, db = review_client
    foreign = _seed_document(db, "else", "hello")[1]
    v = upload(client, "A", "服务期限：三年。")
    other = upload(client, "B", "服务期限：五年。")
    key, out = ask(client, [v], "服务期限是多久？")
    assert out["report"]["evidence"][0]["citation"]["version_id"] == v
    for ids, status in [([foreign], 404), ([other], 409), ([v, v], 422), ([], 422)]:
        assert client.post(BASE, json={"goal":"追问","version_ids":ids,"previous":key}).status_code == status
    db.run("UPDATE document_versions SET extracted_text='new' WHERE version_id=?", (v,))
    assert client.get(BASE+"/"+key+"/report.xlsx").status_code == 409
    db.run("UPDATE assistant_runs SET owner_id='else' WHERE run_id=?", (key,))
    assert client.get(BASE+"/"+key).status_code == 404


def test_metric_dependencies_and_noncomparable_result(review_client):
    client, _ = review_client
    texts = [f"# Methods\n\nWe use the news dataset.\n\n# Results\n\n{metric} was {score}%."
             for metric, score in [("Accuracy", "86.4"), ("Accuracy","91.2"), ("Recall","94")]]
    ids = [upload(client, str(i), t) for i,t in enumerate(texts)]
    _, out = ask(client, ids, "对比论文并分析准确率提升")
    result = out["report"]
    assert result["calls"] == 2 and len(result["changes"]) == 1
    assert result["changes"][0]["difference"] == "4.8"
    assert result["changes"][0]["target"] == 1


@pytest.mark.parametrize("wire", ["responses", "chat_completions"])
def test_native_parallel_tools_then_replan_and_remember(review_client, review_app, wire):
    client, _ = review_client
    version = upload(client, "测试", "设备具备冗余供电。\n\n" + TABLE)
    previous, _ = ask(client, [version], "冗余供电")
    seen = []

    def handle(req):
        body = json.loads(req.content)
        seen.append(body)
        step = len(seen)
        table = dict(id="amount", objective="汇总金额", tool="statistics", column="金额")
        lookup = dict(id="power", objective="查找冗余供电原文", tool="search", query="不相关关键词")
        helper = dict(id="hint", objective="查找设备说明", tool="search", query="设备")
        if step == 1:
            assert "冗余供电" in json.dumps(body, ensure_ascii=False)
            actions = [("submit_plan", {"tasks": [lookup, table]})]
        elif step == 2:
            actions = [("statistics", {"task_id": "amount", "column":"金额"}),
                       ("search", {"task_id":"power", "query":"absentkeyword"})]
        elif step == 3:
            assert "1851" in json.dumps(body, ensure_ascii=False)
            actions = [("evaluate", {"evaluations": [
                {"id":"amount", "status":"accept", "reason":"金额正确"},
                {"id":"power", "status":"retry", "reason":"缺少供电依据"}]})]
        elif step == 4:
            assert "缺少供电依据" in json.dumps(body, ensure_ascii=False)
            actions = [("revise_plan", {"tasks":[table, helper, dict(lookup, depends_on=["hint"], query="冗余供电")]})]
        elif step == 5:
            actions = [("search", {"task_id":"hint","query":"设备"})]
        elif step == 6:
            actions = [("evaluate", {"evaluations":[{"id":"hint","status":"accept","reason":"找到设备"}]})]
        elif step == 7:
            actions = [("lookup", {"task_id":"power","query":"冗余供电"})]
        else:
            assert step == 8
            actions = [("evaluate", {"evaluations":[{"id":"power","status":"accept","reason":"已核对供电"}]})]
        calls = [dict(name=n,arguments=json.dumps(args)) for n,args in actions]
        usage = {"total_tokens": 25}
        if wire == "responses":
            assert req.url.path.endswith("/responses") and not body["store"]
            if step in (5, 7):
                assert body["input"][-1]["type"]=="function_call_output"
            return httpx.Response(200,json={"usage":usage,"output":[dict(type="function_call", call_id=str(i), **c)
                                                                     for i,c in enumerate(calls)]})
        assert req.url.path.endswith("/chat/completions")
        if step in (5, 7):
            assert body["messages"][-1]["role"] == "tool"
        return httpx.Response(200,json={"usage":usage,"choices":[{"message":{"tool_calls":[
            {"type":"function","id":str(i),"function":c} for i,c in enumerate(calls)]}}]})

    old = review_app.state.llm_provider
    try:
        with httpx.Client(transport=httpx.MockTransport(handle),base_url="https://relay.example/v1/") as http:
            review_app.state.llm_provider = OpenAICompatibleLLMProvider(_settings(wire), client=http)
            _, out = ask(client,[version],"它呢？同时统计「金额」并检索供电说明",online=True,previous=previous)
            report = out["report"]
            assert report["tokens"] == 200 and len(seen) == 8
            assert report["complete"] and report["calls"] == 4
            assert report["replans"] == 1
            assert [(t["id"], t["attempts"]) for t in report["tasks"]] == [
                ("amount", 1), ("hint", 1), ("power", 2)]
            assert len(report["stats"]) == 1
            assert any(t["node"] == "replan" for t in report["trace"])
            assert "foreign" not in str(report)
    finally:
        review_app.state.llm_provider = old


def test_disabled_or_unavailable_planner(review_client, review_app):
    client, _ = review_client
    v = upload(client, "demo", TABLE)
    class Fail:
        calls = 0
        def call_tools(self, *args):
            self.calls += 1
            raise RuntimeError("SECRET")
    model = Fail()
    old = review_app.state.llm_provider
    try:
        review_app.state.llm_provider = model
        assert ask(client,[v],"统计表格")[1]["report"]["stats"]
        assert not model.calls
        report = ask(client,[v],"统计表格",online=True)[1]["report"]
        assert model.calls == 1 and report["stats"] and report["warnings"] and "SECRET" not in str(report)
    finally:
        review_app.state.llm_provider = old


def test_cross_language_retrieval(review_client):
    client, _ = review_client
    version = upload(client, "Test", "# Methods\n\nWe use a news dataset of 800 documents.")
    report = ask(client, [version], "数据集是什么？")[1]["report"]
    assert "dataset" in report["evidence"][0]["citation"]["quote"]
    assert "补检" in str(report["trace"])


def test_offline_followup_keeps_column_and_filter(review_client):
    client, _ = review_client
    ids = [upload(client, "统计", TABLE, "other")]
    key, first = ask(client, ids, "统计表格「金额」")
    assert first["report"]["stats"][0]["total"] == "1851"
    key, narrowed = ask(client, ids, "只看设备类", previous=key)
    assert len(narrowed["report"]["stats"]) == 1
    assert narrowed["report"]["stats"][0]["total"] == "1051"
    _, other = ask(client, ids, "换成类别=人工", previous=key)
    assert other["report"]["stats"][0]["total"] == "800"


def test_model_request_budget_and_duplicate_calls(review_client, review_app):
    client, _ = review_client
    version = upload(client, "demo", TABLE)
    class Repeat:
        def call_tools(self, system, payload, history, specs):
            data = json.loads(payload)
            name = specs[0]["name"]
            if name == "submit_plan":
                args = {"tasks":[dict(id=f"s{i}",objective=f"检索主题{i}",tool="search",query=f"topic{i}")
                                 for i in range(8)]}
            elif name == "evaluate":
                args = {"evaluations":[dict(id=k, status="retry",reason="未命中") for k in data["batch"]]}
            elif name == "revise_plan":
                args = {"tasks":[dict(t, query=t["query"]+"x") for t in data["original"]]}
            else:
                return {"calls":[{"id":t["id"], "name":"search", "arguments":json.dumps(
                    {"task_id":t["id"],"query":"absentkeyword"})} for t in data["ready"]],
                    "responses":False,"tokens":1}
            return {"calls":[{"id":"control","name":name,"arguments":json.dumps(args)}],
                    "responses":False,"tokens":1}
    old = review_app.state.llm_provider
    try:
        review_app.state.llm_provider = Repeat()
        _, out = ask(client,[version],"请检索各个主题",online=True)
        report = out["report"]
        assert report["calls"] == 12 and report["replans"] == 2
        assert "拦截重复调用" in str(report["trace"])
        assert not report["complete"] and "预算" in str(report["warnings"])
    finally:
        review_app.state.llm_provider = old
