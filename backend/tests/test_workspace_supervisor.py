"""End-to-end routing, evidence hand-off and checkpoint tests, without external APIs."""
import json

import pytest

from test_agent_review_api import _seed_document, review_app, review_client  # noqa: F401
from test_document_comparison_agent import upload
from test_workbench import BASE, TABLE, ask, collect


def auto(client, versions, question, **options):
    return ask(client, versions, question, mode="auto", **options)


def answer(client, versions, question, **options):
    _, result = auto(client, versions, question, **options)
    assert result["type"] == "completed"
    return result["report"]


def test_qa_rule_and_unverified_candidates(review_client):
    client, db = review_client
    v = _seed_document(db, None, "服务期限：三年。测试设备最大负载为10千克。")[1]
    result = answer(client, [v], "服务期限是多久？")
    assert result["supervisor"]["route"] == "qa"
    assert result["complete"] and "三年" in result["summary"]
    assert result["rounds"] == 0 and result["evidence"][0]["citation"]["version_id"] == v
    gap = answer(client, [v], "测试设备的保修期限是多久？")
    assert not gap["complete"] and gap["evidence"] == [] and gap["question_result"]["candidates"]
    assert "10千克" not in gap["summary"]


def test_table_and_follow_up_keep_task_memory(review_client):
    client, _ = review_client
    v = upload(client, "账单", TABLE, "other")
    key, event = auto(client, [v], "统计表格「金额」")
    assert event["report"]["supervisor"]["route"] == "task"
    assert event["report"]["stats"][0]["total"] == "1851"
    second = answer(client, [v], "只看类别=设备", previous=key)
    assert second["stats"][0]["total"] == "1051"


def test_hybrid_pause_resume_and_scope(review_client):
    client, db = review_client
    first = _seed_document(db, None, "服务期限：三年。")[1]
    second = upload(client, "清单", "服务期限：七年。\n\n"+TABLE, "other")
    goal = "查询第一份文档的服务期限，统计第二份文档的「金额」合计"
    key, event = auto(client, [first, second], goal, pause_after_plan=True)
    path = f"{BASE}/{key}"
    assert event["type"] == "paused"
    assert [s["node"] for s in client.get(path).json()["trace"]] == ["supervisor","plan"]
    _, final = collect(client.post(path+"/resume"))
    result = final["report"]
    assert result["complete"] and result["goal"] == goal
    assert result["supervisor"]["route"] == "hybrid" and result["rounds"] == 0
    assert result["summary"].count("三年") == 1 and "七年" not in result["summary"]
    assert result["stats"][0]["total"] == "1851" and result["stats"][0]["document"] == 1
    assert {e["document"] for e in result["evidence"]} == {0,1}
    assert sum(t["node"]=="supervisor" for t in result["trace"]) == 1
    assert client.get(path).json()["report"] == result
    assert client.get(path+"/report.xlsx").status_code == 200
    assert client.post(path+"/resume").status_code == 409


def test_missing_qa_keeps_verified_statistics_but_is_incomplete(review_client):
    client, _ = review_client
    v = upload(client, "报价", TABLE, "other")
    report = answer(client, [v], "统计表格「金额」，并查询服务期限")
    assert report["stats"][0]["total"] == "1851" and not report["complete"]
    assert not report["question_result"]["supported"]
    assert all(e["label"] == "表格原文" for e in report["evidence"])


def test_blocked_scope_and_owner(review_client):
    client, db = review_client
    v = _seed_document(db, None, "保密资料。")[1]
    foreign = _seed_document(db, "different", "别人的资料。")[1]
    r = answer(client, [v], "查询第三份文档的服务期限")
    assert r["supervisor"]["route"] == "blocked" and not r["complete"] and not r["evidence"]
    assert client.post(BASE, json=dict(goal="提问",mode="auto",version_ids=[foreign])).status_code == 404
    assert client.post(BASE, json=dict(goal="提问",mode="invent",version_ids=[v])).status_code == 422


class Fake:
    provider_name = "openai_compatible"

    def __init__(self, assignments):
        self.assignments = assignments
        self.tools = []
        self.schemas = []

    def call_tools(self, instructions, goal, history, specs):
        name = specs[0]["name"]
        self.tools.append((name, json.loads(goal)))
        if name == "route_goal":
            action = {"questions":self.assignments}
        elif name == "submit_plan":
            action = {"tasks":[{"id":"T","tool":"statistics","objective":"汇总金额","column":"金额"}]}
        elif name == "statistics":
            action = {"task_id":"T","column":"金额"}
        elif name == "evaluate":
            action = {"evaluations":[{"id":"T","status":"accept","reason":"统计符合要求"}]}
        else:
            pytest.fail(name)
        return dict(calls=[dict(id="c",name=name,arguments=json.dumps(action))],tokens=12,responses=False)

    def generate(self, prompt, *, response_schema):
        name = response_schema["title"]
        self.schemas.append(name)
        if name == "InitialPlan":
            return json.dumps({"tool":"split","questions":["东站容量","西站容量"]})
        if name == "Coverage":
            blocks = json.loads(prompt.split("\n输入：")[1])["passages"]
            ids = {s[0]:int(n) for p in blocks for n,s in p.items()}
            return json.dumps({"covers_question":True,"checks":[
                {"part":i,"status":"supported","sentences":[ids[place]]} for i,place in enumerate("东西",1)]})
        if name == "Action":
            return '{"tool":"answer"}'
        assert name == "QuestionEvidence"
        original = json.loads(prompt.split("\n输入：")[1])["evidence"][0]
        return json.dumps({"spans":[original]})


def test_online_qa_uses_combined_scope_and_actual_model(review_client, review_app):
    client, db = review_client
    versions = [_seed_document(db,None,text)[1] for text in ("东站容量12箱。","西站容量18箱。")]
    model = Fake([1])
    review_app.state.llm_provider = model
    report = answer(client, versions, "东站和西站容量分别是多少？", online=True)
    assert report["complete"] and report["supervisor"]["origin"] == "模型分流"
    assert model.schemas == ["InitialPlan","Coverage"] and report["rounds"] == 3
    assert [e["document"] for e in report["evidence"]] == [0,1]
    assert "12箱" in report["summary"] and "18箱" in report["summary"]


def test_online_handoff_and_no_online_calls_when_disabled(review_client, review_app):
    client, _ = review_client
    version = upload(client, "报价", "服务期限：三年。\n\n"+TABLE, "other")
    model = Fake([1])
    review_app.state.llm_provider = model
    goal = "查询服务期限，并统计表格「金额」"
    assert answer(client, [version], goal)["complete"]
    assert not model.tools and not model.schemas
    report = answer(client, [version], goal, online=True)
    assert report["complete"] and report["supervisor"]["route"] == "hybrid"
    assert [name for name,_ in model.tools] == ["route_goal","submit_plan","statistics","evaluate"]
    assert "三年" in model.tools[2][1]["constraints"]["verified_qa"][0]["quote"]
    assert report["tokens"] == 48 and report["rounds"] == 4


@pytest.mark.parametrize("assignment", [[1,1],[99],[1]])
def test_invalid_dispatch_cannot_drop_required_table(review_client, review_app, assignment):
    client, _ = review_client
    version = upload(client, "报价", TABLE, "other")
    review_app.state.llm_provider = Fake(assignment)
    report = answer(client, [version], "统计表格「金额」", online=True)
    assert report["supervisor"]["origin"] == "本地规则" and report["warnings"]
    assert report["stats"][0]["total"] == "1851"


def test_replay_across_workflows_never_calls_model(review_client, review_app):
    client, _ = review_client
    v = upload(client, "清单", TABLE, "other")
    key, event = auto(client, [v], "统计金额合计")
    model = Fake([])
    review_app.state.llm_provider = model
    report = answer(client, [v], "上一条的依据是什么？", previous=key, online=True)
    assert report["complete"] and report["supervisor"]["route"] == "qa"
    assert report["evidence"] == event["report"]["evidence"]
    assert not model.tools and not model.schemas


def test_dag_search_delegates_to_evidence_graph(review_client, review_app):
    class Search(Fake):
        def call_tools(self, instructions, goal, history, specs):
            name = specs[0]["name"]
            if name == "submit_plan":
                action = {"tasks":[{"id":"T","tool":"search","objective":"取证","query":"供电方式"}]}
            elif name == "search":
                action = {"task_id":"T","query":"供电方式"}
            else:
                return super().call_tools(instructions, goal, history, specs)
            return dict(calls=[dict(id="c",name=name,arguments=json.dumps(action))],tokens=12,responses=False)
    client, db = review_client
    v = _seed_document(db,None,"供电方式为双路供电。")[1]
    model = Search([])
    review_app.state.llm_provider = model
    result = answer(client, [v], "整理供电方式的依据", online=True)
    assert result["supervisor"]["route"] == "task" and result["complete"]
    assert model.schemas == ["Action","QuestionEvidence"]
    assert result["rounds"] == 6 and "双路供电" in result["summary"]


def test_comparison_runs_before_delta_and_keeps_original_goal(review_client):
    from test_task_planning import papers
    client,_ = review_client
    goal = "对比两篇论文的准确率，计算提高多少个百分点"
    report = answer(client, papers(client)[:2], goal)
    assert report["goal"] == goal and report["supervisor"]["route"] == "task"
    assert report["changes"][0]["difference"] == "4.8"
    assert report["complete"]
