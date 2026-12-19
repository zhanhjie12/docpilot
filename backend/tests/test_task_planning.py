"""DAG execution, negative controls and data-constraint regressions."""
import json
from threading import Barrier

import pytest

from app.agents import workbench
from app.agents.task_planning import Plan, validate_plan
from test_agent_review_api import review_app, review_client  # noqa: F401
from test_document_comparison_agent import upload
from test_workbench import BASE, TABLE, ask, collect


def node(key, deps=(), **kwargs):
    return dict(id=key, objective="核验原文", tool="search", depends_on=list(deps)) | kwargs


@pytest.mark.parametrize("tasks", [
    [node("a"), node("a")],
    [node("a", ["b"])],
    [node("a", ["b"]), node("b", ["a"])],
    [node("a", documents=[3])],
    [node("a", tool="delta")],
    [node("a", tool="compare", documents=[1])],
    [node("a", tool="shell")],
    [node("a", version_ids=["foreign"])],
    [node("a", tool="statistics", query="not a search")],
])
def test_invalid_graph(tasks):
    with pytest.raises(ValueError):
        validate_plan(Plan(tasks=tasks), {"documents":[1,2], "required":[], "table":None})


def test_plan_replacement_guards():
    rules = {"documents":[1,2], "required":["compare"], "table":None}
    tasks = validate_plan(Plan(tasks=[node("a", tool="compare"), node("b", ["a"])]), rules)
    tasks[0]["status"] = "done"
    for bad in [[node("a", tool="compare", objective="替换原任务"), node("b")],
                [node("a", tool="compare")], [node("a"), node("b")]]:
        with pytest.raises(ValueError):
            validate_plan(Plan(tasks=bad), rules, tasks)


def test_table_constraints_and_followups(review_client):
    c, _ = review_client
    ids = [upload(c, "数据", TABLE, "other")]
    key, first = ask(c, ids, "统计设备类的「金额」合计")
    assert first["report"]["stats"][0]["total"] == "1051"
    _, reset = ask(c, ids, "取消筛选", previous=key)
    assert reset["report"]["stats"][0]["total"] == "1851"
    for prompt, totals in [
        ("只统计「金额」大于100元的记录，求合计", ["1800.5"]),
        ("按类别分组，分别汇总「金额」", ["1051", "800"]),
        ("统计表格，类别=设备，汇总「金额」", ["1051"]),
        ("统计「金额」>=800", ["1800.5"]),
        ("统计「金额」低于800元", ["50.5"]),
    ]:
        _, out = ask(c, ids, prompt)
        assert [s["total"] for s in out["report"]["stats"]] == totals, prompt
    _, out = ask(c, ids, "统计「金额」大于100元且小于500元")
    assert not out["report"]["complete"] and not out["report"]["stats"]


def papers(client):
    return [upload(client, name, f"# Methods\n\nWe use the news dataset.\n\n# Results\n\n{metric} was {score}%.")
            for name, metric, score in [("A","Accuracy","86.4"), ("B","Accuracy","91.2"), ("C","Recall","94")]]


def test_subset_and_metric_do_not_change(review_client):
    c, _ = review_client
    ids = papers(c)
    for goal in ["只比较 A 和 C 的准确率差值", "仅比较召回率，计算召回率差了多少个百分点"]:
        _, out = ask(c, ids, goal)
        report = out["report"]
        assert not report["changes"] and not report["complete"]
        if "A" in goal:
            assert {e["document"] for e in report["evidence"]} == {0,2}
    _, out = ask(c, ids, "第二篇论文使用了什么方法？")
    assert {e["document"] for e in out["report"]["evidence"]} == {1}
    _, out = ask(c, ids, "第四篇论文使用了什么方法？")
    assert out["report"]["calls"] == 0


def test_frontier_really_overlaps_and_delta_waits(review_client, monkeypatch):
    c, _ = review_client
    ids = papers(c)
    gate = Barrier(2, timeout=6)
    original = workbench._perform
    observed = []

    def wrapped(name, args, task, state, ctx):
        if name in ("compare","search"):
            gate.wait()
        if name == "delta":
            assert "comparison" in state["artifacts"]["C"]
        observed.append(name)
        return original(name, args, task, state, ctx)

    monkeypatch.setattr(workbench, "_perform", wrapped)
    _, out = ask(c, ids, "检索 dataset 原文依据，比较准确率差值")
    assert set(observed[:2]) == {"search","compare"} and observed[2:] == ["delta"]
    assert out["report"]["changes"][0]["difference"] == "4.8"


class Script:
    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = []

    def call_tools(self, system, payload, history, specs):
        name, args = self.steps.pop(0)
        assert name in {s["name"] for s in specs}
        self.calls.append(name)
        return {"calls":[{"id":str(len(self.calls)), "name":name, "arguments":json.dumps(args)}],
                "tokens":10, "responses":False}


def test_review_can_reject_nonempty_evidence_and_repair(review_client, review_app, monkeypatch):
    c, _ = review_client
    v = upload(c, "证据", "设备具备冗余供电。\n\n温度不得超过四十度。")
    model = Script(
        ("submit_plan", {"tasks":[node("s", query="温度")]}),
        ("search", {"task_id":"s", "query":"温度"}),
        ("evaluate", {"evaluations":[dict(id="s", status="retry", reason="证据主题不符")]}),
        ("revise_plan", {"tasks":[node("s", query="冗余供电")]}),
        ("search", {"task_id":"s", "query":"冗余供电"}),
        ("evaluate", {"evaluations":[dict(id="s", status="accept", reason="发现供电信息")]}),
    )
    monkeypatch.setattr(review_app.state, "llm_provider", model)
    key, event = ask(c, [v], "如何供电", online=True, pause_after_plan=True)
    assert event["type"] == "paused" and model.calls == ["submit_plan"]
    path = BASE + "/" + key
    assert c.get(path).json()["trace"][0]["tasks"][0]["id"] == "s"
    _, out = collect(c.post(path + "/resume"))
    r = out["report"]
    assert not model.steps and r["complete"] and r["replans"] == 1
    assert r["tasks"][0]["attempts"] == 2
    assert "1 条引文" in r["trace"][2]["detail"]
    assert "冗余供电" in r["evidence"][0]["citation"]["quote"]


def test_model_cannot_approve_missing_evidence_or_start_dependent(review_client, review_app, monkeypatch):
    c, _ = review_client
    v = upload(c, "证据", "只有设备名称。")
    model = Script(
        ("submit_plan", {"tasks":[node("x",query="missing"),node("y",["x"])]}),
        ("search", {"task_id":"x", "query":"missing"}),
        ("evaluate", {"evaluations":[dict(id="x", status="accept", reason="误判")]}),
        ("revise_plan", {"tasks":[node("x",["y"]),node("y",["x"])]}),
        ("lookup", {"task_id":"x", "query":"missing"}),
        ("evaluate", {"evaluations":[dict(id="x", status="insufficient", reason="缺少依据")]}),
    )
    monkeypatch.setattr(review_app.state, "llm_provider", model)
    _, out = ask(c, [v], "请找合同结算周期", online=True)
    r = out["report"]
    assert not r["complete"] and not r["evidence"] and r["tasks"][1]["attempts"] == 0
    assert "修订计划不可用" in str(r["warnings"])


def test_untrusted_tool_arguments_fall_back_to_pinned_scope(review_client, review_app, monkeypatch):
    c, _ = review_client
    v = upload(c, "金额", TABLE, "other")
    model = Script(
        ("submit_plan", {"tasks":[node("x", tool="statistics", column="完成率")]}),
        ("statistics", {"task_id":"x", "column":"金额", "where_column":"类别",
                        "equals":"人工", "version_ids":["foreign"]}),
    )
    monkeypatch.setattr(review_app.state, "llm_provider", model)
    _, out = ask(c, [v], "统计设备类的「金额」", online=True)
    r = out["report"]
    assert [s["total"] for s in r["stats"]] == ["1051"]
    assert "foreign" not in str(r) and "工具参数" in str(r["warnings"])


def test_reflection_adds_omitted_work_without_repeating_passed_step(review_client, review_app, monkeypatch):
    c, _ = review_client
    v = upload(c, "证据", "主电源供电。备用电池续航三小时。")
    initial = node("s", query="主电源")
    extra = node("more", ["s"], query="备用电池")
    model = Script(
        ("submit_plan", {"tasks":[initial]}),
        ("search", {"task_id":"s", "query":"主电源"}),
        ("evaluate", {"evaluations":[dict(id="s", status="accept", reason="已找到主电源")],
                      "missing":["缺少备用电池的续航"]}),
        ("revise_plan", {"tasks":[initial,extra]}),
        ("search", {"task_id":"more", "query":"备用电池"}),
        ("evaluate", {"evaluations":[dict(id="more", status="accept", reason="已找到备用电池")]}),
    )
    monkeypatch.setattr(review_app.state, "llm_provider", model)
    _, out = ask(c, [v], "说明主电源和备用电池的续航", online=True)
    r = out["report"]
    assert not model.steps and r["complete"] and r["calls"] == 2 and r["replans"] == 1
    assert [t["id"] for t in r["tasks"]] == ["s","more"]


def test_model_cannot_run_dependent_task_early(review_client, review_app, monkeypatch):
    c, _ = review_client
    v = upload(c, "证据", "主电源供电。备用电池续航三小时。")
    model = Script(
        ("submit_plan", {"tasks":[node("s", query="主电源"), node("dependent", ["s"], query="备用电池")]}),
        ("search", {"task_id":"dependent", "query":"备用电池"}),
    )
    monkeypatch.setattr(review_app.state, "llm_provider", model)
    _, out = ask(c, [v], "说明主电源和备用电池的续航", online=True)
    r = out["report"]
    assert "工具参数" in str(r["warnings"])
    assert [s["detail"] for s in r["trace"] if s["node"] == "decision"] == [
        "执行 s · search", "执行 dependent · search"]


def test_review_receives_a_sample_from_each_document():
    items = [{"document": i, "label": "原文", "citation": {"quote": str(i)*500}}
             for i in range(6) for _ in range(8)]
    observation = workbench._observation({"evidence": items})
    assert observation["counts"]["evidence"] == 48
    assert {e["document"] for e in observation["evidence"]} == set(range(1, 7))
    assert all(len(e["quote"]) == 180 for e in observation["evidence"])
    assert len(observation["evidence"]) == 12
