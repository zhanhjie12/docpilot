"""Compound questions use scoped retrieval, bounded retries and original source offsets."""
import json

import pytest

from app.agents.qa import Scope, run_question
from app.agents.qa_coverage import assess, merge_blocks
from test_agent_review_api import _seed_document, review_app, review_client  # noqa: F401


class Model:
    provider_name = "openai_compatible"

    def __init__(self, *actions):
        self.actions = iter(actions)
        self.calls = []

    def generate(self, prompt, *, response_schema):
        self.calls.append(response_schema["title"])
        action = next(self.actions)
        if isinstance(action, Exception):
            raise action
        if callable(action):
            action = action(json.loads(prompt.split("\n输入：")[1]))
        return json.dumps(action)


def check(i, *numbers, query=""):
    return dict(part=i, sentences=list(numbers), status="supported" if numbers else "missing", query=query)


def verdict(*checks):
    return dict(covers_question=True, checks=list(checks))


PLAN = dict(tool="split", questions=["主站容量", "备用站容量"])
Q = "主站和备用站容量分别是多少？"


def test_refill_only_missing_and_recheck_every_part(review_client, monkeypatch):
    _, db = review_client
    a = "设备。主站容量为12箱。"
    b = "备份区可容纳7箱。"
    docs = tuple(_seed_document(db, None, t)[0] for t in (a, b))
    _seed_document(db, None, "备份区容量为999箱。")
    queries = []
    search = Scope.search_part

    def record(scope, query):
        queries.append(query)
        return search(scope, query)

    def evaluate(data):
        sentences = {t: int(i) for p in data["passages"] for i, t in p.items()}
        assert "999" not in str(sentences)
        first = check(1, sentences["主站容量为12箱。"])
        if b not in sentences:
            return verdict(first, check(2, query="备份区"))
        return verdict(first, check(2, sentences[b]))

    monkeypatch.setattr(Scope, "search_part", record)
    model = Model(PLAN, evaluate, evaluate)
    result = run_question(Scope(db, docs, (), None, model), Q)
    assert queries == [*PLAN["questions"], "备份区"]
    assert model.calls == ["InitialPlan", "Coverage", "Coverage"]
    assert result["status"] == "answered"
    assert [c["quote"] for c in result["citations"]] == ["主站容量为12箱。", b]
    for c in result["citations"]:
        source = {docs[0]: a, docs[1]: b}[c["document_id"]]
        assert source[c["char_start"]:c["char_end"]] == c["quote"]
    nodes = [step["node"] for step in result["agent_trace"]["steps"]]
    assert nodes[-4:] == ["parts", "coverage", "refill", "coverage"]
    assert "备份区" not in str(result["agent_trace"])


@pytest.mark.parametrize("decision", [
    verdict(check(1, 1), check(2, 98)),
    verdict(check(1, 1), check(1, 1)),
    verdict(check(1, 1), check(3, 1)),
    verdict(check(1, 1), dict(part=2, status="conflict", sentences=[])),
    verdict(check(1, 1), dict(part=2, status="supported", sentences=[])),
    dict(covers_question=False, checks=[check(1, 1), check(2, 1)]),
    RuntimeError("private"),
])
def test_invalid_coverage_never_publishes_partial_answer(review_client, decision):
    _, db = review_client
    doc, _ = _seed_document(db, None, "主站容量为12箱。")
    result = run_question(Scope(db, (doc,), (), None, Model(PLAN, decision)), Q)
    assert result["status"] == "insufficient_evidence" and not result["answer"]
    assert "private" not in str(result)
    assert not any(s["node"] == "refill" for s in result["agent_trace"]["steps"])


def test_omitted_check_retries_once_and_stops_even_with_new_results(review_client):
    _, db = review_client
    docs = tuple(_seed_document(db, None, t)[0] for t in ("主站容量为12箱。", "备份区暂未测量。"))
    model = Model(PLAN, verdict(check(1, 1), check(2, query="备份区")), verdict(check(1, 1)))
    result = run_question(Scope(db, docs, (), None, model), Q)
    assert not result["answer"] and "1/2" in result["reason"]
    assert [t["node"] for t in result["agent_trace"]["steps"]].count("refill") == 1


def test_no_new_sources_ends_without_identical_model_retry(review_client):
    _, db = review_client
    doc, _ = _seed_document(db, None, "主站容量为12箱。")
    model = Model(PLAN, verdict(check(1, 1)))
    result = run_question(Scope(db, (doc,), (), None, model), Q)
    assert not result["answer"] and len(model.calls) == 2
    assert result["agent_trace"]["steps"][-1]["node"] == "refill"


@pytest.mark.parametrize("plan", [
    dict(PLAN, document_ids=["outside"]), dict(PLAN, questions=["主站"] * 2),
    dict(PLAN, questions=["无效"]), dict(PLAN, questions=list("12345")),
])
def test_invalid_plan_never_reaches_parts(review_client, plan):
    _, db = review_client
    doc, _ = _seed_document(db, None, "主站容量为12箱。")
    result = run_question(Scope(db, (doc,), (), None, Model(plan)), Q)
    assert not result["answer"] and result["agent_trace"]["tool_calls"] == 1


def test_empty_sources_and_balanced_merge():
    assert assess(Model(), Q, PLAN["questions"], []) == ([], {1:"主站容量", 2:"备用站容量"}, None)
    a,b,c = [{"quote": t} for t in "abc"]
    assert merge_blocks([], [[a,b], [c,a]], 2) == [a,c]


def test_model_queries_never_go_to_remote_embedding(review_client):
    _, db = review_client
    doc, _ = _seed_document(db, None, "主站容量为12箱。")
    class Remote:
        provider_name = "openai_compatible"
        def embed(self, texts):
            pytest.fail("generated query must stay local")
    assert Scope(db, (doc,), (), None, Model(), embedding=Remote()).search_part("主站容量")
