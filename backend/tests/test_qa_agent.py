"""Integration cases for bounded tool routing, replay and session isolation."""
from __future__ import annotations

import json

import pytest

from app.agents.qa import Scope, run_question
from app.infrastructure.llm.client import MockLLMProvider
from test_agent_review_api import _seed_document, review_app, review_client  # noqa: F401


def _start(client, *docs):
    res = client.post("/api/v1/chat/sessions", json={"document_ids": docs}).raise_for_status()
    return f"/api/v1/chat/{res.json()['session_id']}"


def _ask(client, path, doc, question):
    return client.post(path + "/ask", json={"document_ids": [doc], "question": question}).raise_for_status().json()


def test_two_sentences_merge_adjacent_chunks_and_replay_after_refresh(review_client):
    client, db = review_client
    a, b = "货物已验收合格。", "甲方应在十日内付清货款。"
    doc, ver = _seed_document(db, None, a+b)
    db.run("UPDATE chunks SET text=?,char_end=? WHERE version_id=?", (a, len(a), ver))
    db.run("INSERT INTO chunks(chunk_id,document_id,version_id,page,text,char_start,char_end,content_sha256,created_at) "
           "VALUES(?,?,?,?,?,?,?,?,?)", ("extra", doc, ver, 1, b, len(a), len(a+b), "test", "now"))
    session = _start(client, doc)
    response = _ask(client, session, doc, "付款条件是什么？")
    assert response["status"] == "answered"
    assert response["citations"][0]["quote"] == a+b
    assert "rewrite" in [s["node"] for s in response["agent_trace"]["steps"]]
    assert 1 < response["agent_trace"]["tool_calls"] <= 3
    assert a not in json.dumps(response["agent_trace"], ensure_ascii=False)
    items = client.get(session + "/messages").json()["items"]
    assert [item["role"] for item in items] == ["user", "assistant"]
    assert items[1]["agent_trace"] == response["agent_trace"]
    replay = _ask(client, session, doc, "上一条的依据是什么？")
    assert replay["citations"] == response["citations"]
    db.run("UPDATE document_versions SET extracted_text='changed' WHERE version_id=?", (ver,))
    assert not _ask(client, session, doc, "依据是什么？")["citations"]


@pytest.mark.parametrize("text,question,yes", [
    ("甲方逾期付款，每日按应付金额的0.2%承担违约金。", "迟延付款违约金如何计算？", True),
    ("迟延交货，每日按应付金额的0.2%承担违约金。", "逾期付款的违约金是多少？", False),
    ("预计验收合格后付款，具体以补充协议为准。", "付款条件是什么？", False),
    ("验收合格。未开票不得支付。", "付款条件是什么？", False),
    ("验收合格。违约金支付期限为10日。", "付款条件是什么？", False),
    ("验收合格后应支付违约金。", "付款条件是什么？", False),
    ("验收合格后30日内付款。双方另有约定的除外。", "付款条件是什么？", False),
    ("逾期付款，每日按合同金额的1‰收取违约金。（二）其他违约责任以协议为准。", "逾期付款违约金是多少？", True),
    ("分期付款：\n支付金额（元）\n1\n验收合格后一次性付清。", "付清货款须满足什么条件？", True),
    ("支付金额（元）\n1\n货物验收合格。\n1000.00\n2\n其后十天内付款。", "付款条件是什么？", False),
    ("迟付第二周至第五周，每周迟延付款违约金为付款金额的1%；", "迟付第二周至第五周每周违约金率是多少？", True),
    ("迟付第二周至第五周，每周迟延付款违约金为付款金额的1%；", "迟付第二周至第六周每周违约金率是多少？", False),
    ("服务期限：三年，包含维保。服务期限：四年，含维护。", "服务期限是多久？", False),
    ("服务期限：三年，包含维保。", "服务期是多久？", True),
    ("收到发票后8个工作日内支付预付款。", "收票后几个自然日内支付预付款？", False),
    ("收到发票后8个工作日内支付预付款。", "收票后几个工作日内支付预付款？", True),
    ("收货后支付，验收要求以附件为准。", "付款条件是什么？", False),
    ("分期付款：\n1 | 验收合格后付款。 | 2026-02-01\n2 | 留质保金，一年后无息付 款。 | 2027-02-01", "质保金何时退还，是否计息？", True),
    ("1 | 质保金。 | 第二年无息付款。", "质保金何时退还，是否计息？", False),
    ("质保金于两年后无息退还。", "质保金何时退还，是否计息？", True),
])
def test_guards(review_client, text, question, yes):
    client, db = review_client
    doc, _ = _seed_document(db, None, text)
    resp = _ask(client, _start(client, doc), doc, question)
    assert bool(resp["answer"]) is yes
    for c in resp["citations"]:
        assert text[c["char_start"]:c["char_end"]] == c["quote"]


def test_isolated_history_and_ocr(review_client):
    client, db = review_client
    first, version = _seed_document(db, None, "服务期限：三年，含维保。")
    second, _ = _seed_document(db, None, "服务期限：五年。")
    path = _start(client, first, second)
    assert _ask(client, path, first, "服务期限是多久？")["answer"]
    assert not _ask(client, path, second, "依据是什么？")["citations"]
    assert not _ask(client, _start(client, first), first, "依据是什么？")["citations"]
    db.run("UPDATE document_versions SET parsed_content=? WHERE version_id=?",
           (json.dumps({"pages": [{"page": 1, "text_source": "ocr"}]}), version))
    assert not _ask(client, path, first, "服务期限是多久？")["citations"]


class Planner:
    provider_name = "openai_compatible"

    def __init__(self, outputs):
        self.outputs = iter(outputs)
        self.schemas = []

    def generate(self, prompt, *, response_schema):
        self.schemas.append(response_schema["title"])
        if response_schema["title"] == "QuestionEvidence":
            source = json.loads(prompt.split("\n输入：")[1])["evidence"][0]
            return json.dumps({"spans": [source]})
        action = next(self.outputs)
        if isinstance(action, Exception):
            raise action
        return json.dumps(action)


def test_model_can_retrieve_again_and_select_a_quote(review_client):
    _, db = review_client
    doc, _ = _seed_document(db, None, "设备配置双路冗余供电。")
    other, _ = _seed_document(db, None, "设备配置保密资料。")
    model = Planner([{"tool": "rewrite", "query": "冗余供电"}, {"tool": "neighbors"}])
    result = run_question(Scope(db, (doc,), (), None, model), "电源架构如何？")
    assert model.schemas == ["Action", "Action", "QuestionEvidence"]
    assert result["answer_source"] == "llm"
    assert result["agent_trace"]["tool_calls"] == 3
    assert all(c["document_id"] == doc for c in result["citations"])
    assert other not in str(result)


@pytest.mark.parametrize("action", [{"tool": "abstain"}, {"tool": "external"}, RuntimeError("secret")])
def test_unknown_action_or_unavailable_planner_never_expands_scope(review_client, action):
    _, db = review_client
    doc, _ = _seed_document(db, None, "已批准。")
    model = Planner([action])
    result = run_question(Scope(db, (doc,), (), None, model), "新版本的发布日期？")
    assert not result["answer"] and "secret" not in str(result)
    assert result["agent_trace"]["tool_calls"] == 1


def test_model_cannot_overrule_conflicting_terms(review_client):
    _, db = review_client
    doc, _ = _seed_document(db, None, "验收合格后10日内付款。验收合格后20日内付款。")
    model = Planner([])
    result = run_question(Scope(db, (doc,), (), None, model), "验收后多久付款？")
    assert not result["answer"] and not model.schemas


def test_forged_quote_is_never_published(review_client):
    _, db = review_client
    doc, _ = _seed_document(db, None, "设备配置双路冗余供电。")

    class Forged(Planner):
        def generate(self, prompt, *, response_schema):
            if response_schema["title"] == "QuestionEvidence":
                span = json.loads(prompt.split("\n输入：")[1])["evidence"][0]
                return json.dumps({"spans": [{**span, "quote": "设备配置单路供电。"}]})
            return super().generate(prompt, response_schema=response_schema)

    model = Forged([{"tool": "rewrite", "query": "冗余供电", "document_ids": ["unauthorized"]}])
    result = run_question(Scope(db, (doc,), (), None, model), "设备配置如何？")
    assert result["agent_trace"]["tool_calls"] == 1
    assert result["model_status"] == "unverified" and not result["answer"]
    assert "单路供电" not in str(result)


def test_mcp_stdio(tmp_path):
    import asyncio
    import sys
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    path = tmp_path / "manual.md"
    path.write_text("前言。" + "数据。" * 250 + "设备配置双路冗余供电。\n\n| 类型 | 金额 |\n|---|---|\n| A | 12 |\n| B | 8 |", encoding="utf-8")

    async def run():
        config = StdioServerParameters(command=sys.executable, args=["-B", "-m", "app.mcp_server", "--file", str(path)])
        async with stdio_client(config) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                tools = await session.list_tools()
                assert {item.name for item in tools.tools} == {"search_document", "read_neighbors", "verify_quote", "table_statistics"}
                stats = await session.call_tool("table_statistics", {})
                assert not stats.isError and stats.structuredContent["stats"][0]["total"] == "20", stats.content
                hits = await session.call_tool("search_document", {"query": "冗余供电"})
                assert not hits.isError
                cite = hits.structuredContent["result"][0]["citation_id"]
                neighbors = await session.call_tool("read_neighbors", {"citation_id": cite})
                assert neighbors.structuredContent["result"]
                for phrase, valid in [("设备配置双路冗余供电。", True), ("双路不间断供电。", False)]:
                    checked = await session.call_tool("verify_quote", {"citation_id": cite, "quote": phrase})
                    assert checked.structuredContent["verified"] is valid
    asyncio.run(asyncio.wait_for(run(), timeout=35))
