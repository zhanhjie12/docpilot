"""Regression cases from the live model decision review. No network needed."""
from types import SimpleNamespace

import pytest

from app.agents.workbench import _observation, _operation
from app.agents.task_planning import (
    Plan, numeric_bound, plan_payload, table_options, validate_plan,
)
from test_agent_review_api import review_app, review_client  # noqa: F401
from test_document_comparison_agent import upload
from test_task_planning import node, Script, papers
from test_workbench import ask, TABLE


@pytest.mark.parametrize("term, op", [
    ("不高于", "<="), ("不大于", "<="), ("不超过", "<="), ("不多于", "<="),
    ("高于", ">"), ("多于", ">"), ("不低于", ">="), ("不小于", ">="),
    ("不少于", ">="), ("低于", "<"), ("小于或等于", "<="), ("＞＝", ">="),
])
def test_numeric_words(term, op):
    bound, token = numeric_bound("统计金额"+term+"100元的记录")
    assert bound == {"operator":op, "threshold":"100", "threshold_unit":"元"}
    assert token == term+"100元"


@pytest.mark.parametrize("question", ["金额不高于100且超过10", "金额并非高于100元",
                                     "金额不足一百元", "金额大于10美元", "金额超过1,000元"])
def test_ambiguous_conditions_are_rejected(question):
    with pytest.raises(ValueError):
        numeric_bound(question)


def test_inclusive_aggregates(review_client):
    client, _ = review_client
    ids = [upload(client, "账单", TABLE.replace("1,000.50", "100"), "other")]
    for prompt, expected in [
        ("合计「金额」不高于100元", "150.5"),
        ("合计「金额」不低于100元", "900"),
        ("合计「金额」100元以下", "150.5"),
        ("「金额」加起来是多少钱", "950.5")
    ]:
        _, response = ask(client, ids, prompt)
        assert response["report"]["stats"][0]["total"] == expected


def test_indices_at_model_boundary_and_in_history():
    source = {"stats":[{"document":0}], "changes":[{"base":0, "target":2}]}
    ctx = SimpleNamespace(sources=[dict(display_name="A")])
    view = plan_payload({"rules":{"documents":[1]}, "goal":"继续", "memory":[source]},ctx)
    for data in (view["previous"][0], _observation(source)):
        assert data["stats"][0]["document"] == 1
        assert data["changes"] == [{"base":1, "target":3}]
    assert source["stats"][0]["document"] == 0 and source["changes"][0]["target"] == 2


def test_table_documents_and_scope():
    rules = dict(documents=[1,2,3], table_documents=[1,3], table={"column":"金额"},
                 required=["statistics","search"])
    plan = Plan(tasks=[node("s",documents=[2]),node("t", tool="statistics", documents=[1,3])])
    assert validate_plan(plan, rules)[1]["documents"] == [1,3]
    for invalid in [[1],[1,3,4]]:
        plan.tasks[1].documents = invalid
        with pytest.raises(ValueError):
            validate_plan(plan, rules)


def test_numeric_repair_must_be_grounded():
    rules = dict(documents=[1], table_documents=[1], required=["statistics"], bound_text="不高于100元",
                 table=dict(column="金额", operator=">", threshold="100", threshold_unit="元"))
    old = validate_plan(Plan(tasks=[node("a", tool="statistics")]), rules)
    old[0].update(status="retry", attempts=1)
    new = validate_plan(Plan(tasks=[node("a", tool="statistics", condition="不高于100元")]), rules, old)
    assert table_options(rules, new[0])["operator"] == "<="
    assert _operation(new[0],rules) != _operation(old[0],rules)
    with pytest.raises(ValueError):
        validate_plan(Plan(tasks=[node("a",tool="statistics",condition="不高于200元")]),rules,old)


def verdict(key, status):
    return ("evaluate", {"evaluations":[dict(id=key, status=status, reason="检查结果")]})


def test_column_fix_changes_execution(review_client,review_app,monkeypatch):
    client, _ = review_client
    v = upload(client, "表格", TABLE.replace("金额", "成本"), "other")
    model = Script(
        ("submit_plan", {"tasks":[node("t",tool="statistics",column="费用")]}),
        ("statistics", {"task_id":"t","column":"费用"}), verdict("t","retry"),
        ("revise_plan", {"tasks":[node("t",tool="statistics",column="成本")]}),
        ("statistics", {"task_id":"t","column":"成本"}), verdict("t","accept"),
    )
    monkeypatch.setattr(review_app.state, "llm_provider", model)
    _, event = ask(client, [v], "统计表格中成本合计", online=True)
    result = event["report"]
    assert result["complete"] and result["replans"] == 1 and not model.steps
    assert result["stats"][0]["total"] == "1851"


def test_stop_noop_replan_and_keep_valid_excerpts(review_client,review_app,monkeypatch):
    client, _ = review_client
    ids = papers(client)
    initial = node("compare",tool="compare",profile="research")
    model = Script(
        ("submit_plan", {"tasks":[initial]}),
        ("compare", {"task_id":"compare","profile":"research"}), verdict("compare","retry"),
        ("revise_plan", {"tasks":[dict(initial,objective="改一下描述")]}),
    )
    monkeypatch.setattr(review_app.state, "llm_provider", model)
    _, event = ask(client, ids, "比较论文的研究方法",online=True)
    result = event["report"]
    assert result["calls"] == 1 and result["replans"] == 1 and not model.steps
    assert not result["complete"] and "提前停止" in str(result["warnings"])
    assert {e["document"] for e in result["evidence"]} == {0,1,2}


def test_partial_comparison_and_non_comparable_pair(review_client,review_app,monkeypatch):
    client, _ = review_client
    ids = papers(client)
    for goal, valid in [("比较三篇论文准确率差值",True),("只比较 A 和 C 的准确率差值",False)]:
        model = Script(
            ("submit_plan", {"tasks":[node("C",tool="compare"),node("D",["C"],tool="delta")]}),
            ("compare", {"task_id":"C"}), verdict("C","partial"),
            ("delta", {"task_id":"D"}), verdict("D","partial" if valid else "retry"),
        )
        monkeypatch.setattr(review_app.state, "llm_provider", model)
        _, event = ask(client, ids, goal, online=True)
        result = event["report"]
        assert bool(result["changes"]) == result["complete"] == valid
        assert result["replans"] == 0 and result["evidence"] and not model.steps
        if not valid:
            assert "无法计算" in str(result["warnings"])


def test_irrelevant_duration_cannot_prove_warranty(review_client):
    client, _ = review_client
    v = upload(client, "电源", "备用电池可维持供电37分钟。", "other")
    _, event = ask(client, [v], "备用电池的保修期限是几年？")
    assert not event["report"]["complete"] and not event["report"]["evidence"]
