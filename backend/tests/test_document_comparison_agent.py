"""Exercise real indexing, version isolation, comparison and model validation."""
import json
import time

import pytest

from test_agent_review_api import _seed_document, review_app, review_client  # noqa: F401


ENDPOINT = "/api/v1/research/compare-agent"


def upload(client, title, text, kind="research"):
    data = client.post("/api/v1/documents", data={"document_type": kind},
                       files={"file": (title + ".md", text.encode(), "text/markdown")}).raise_for_status().json()
    for _ in range(200):
        status = client.get("/api/v1/tasks/" + data["task_id"]).json()["status"]
        if status in {"failed", "succeeded"}:
            assert status == "succeeded"
            return data["version_id"]
        time.sleep(0.02)
    pytest.fail("index timed out")


def compare(client, versions, **opts):
    return client.post(ENDPOINT, json={"version_ids": versions, **opts}).raise_for_status().json()


def test_parallel_research_comparison(review_client):
    client, db = review_client
    a = upload(client, "A", "# Methods\n\nWe use reranking on a news dataset.\n\n# Results\n\nAccuracy was 91%.")
    b = upload(client, "B", "# Methods\n\nWe use classification on a news dataset.\n\n# Results\n\nAccuracy was 80%.")
    c = upload(client, "C", "# Methods\n\nWe use classification on a news dataset.\n\n# Limitations\n\nLimited to English data.")
    upload(client, "outside", "# Methods\n\nWe use reranking on an unrelated SECRET dataset.")
    result = compare(client, [c, a, b], question="reranking")
    assert result["profile"] == "research" and result["model_status"] == "off"
    assert [d["version_id"] for d in result["documents"]] == [c, a, b]
    assert "SECRET" not in str(result)
    rows = {r["key"]: r for r in result["rows"]}
    assert rows["question"]["missing"] == [0, 2]
    assert rows["method"]["groups"] == [[0, 2], [1]]
    assert rows["result"]["missing"] == [0] and rows["result"]["kind"] == "different"
    assert rows["limitations"]["kind"] == "insufficient"
    assert rows["result"]["highlights"] == {"1": "Accuracy was 91%", "2": "Accuracy was 80%"}
    expanded = compare(client, [a, b], question="论文使用了哪些数据集？")
    assert not expanded["rows"][0]["missing"]
    assert all("同义词补检" in d["tools"] for d in expanded["documents"])
    for d in result["documents"]:
        text = db.one("SELECT extracted_text FROM document_versions WHERE version_id=?", (d["version_id"],))["extracted_text"]
        for item in d["evidence"].values():
            if item:
                assert item["version_id"] == d["version_id"] and item["document_id"] == d["document_id"]
                assert text[item["char_start"]:item["char_end"]] == item["quote"]


def test_focus_on_sentence_and_distinguish_method_from_innovation(review_client):
    client, _ = review_client
    ids = [upload(client, str(i), f"# 研究方法\n\n采用模型{i}进行排序。\n\n使用新闻数据集进行测试。\n\n本文提出改进的训练策略。")
           for i in range(2)]
    result = compare(client, ids, question="各篇论文使用哪些数据集？")
    for i, doc in enumerate(result["documents"]):
        evidence = doc["evidence"]
        assert evidence["method"]["quote"] == f"采用模型{i}进行排序。"
        assert evidence["innovation"]["quote"] == "本文提出改进的训练策略。"
        assert evidence["question"]["quote"] == "使用新闻数据集进行测试。"


def test_contract_and_mixed_profiles(review_client):
    client, _ = review_client
    ids = [upload(client, str(i), f"合同总金额为{i}元。验收合格后十日内付款。", "contract") for i in (10000, 20000)]
    rows = compare(client, ids)["rows"]
    assert rows[0]["kind"] == "different_amount" and rows[1]["kind"] == "identical"
    assert rows[1]["highlights"] == {"0": "十日内", "1": "十日内"}
    other = upload(client, "other", "# Methods\n\nWe use a bilingual dataset.")
    assert compare(client, [*ids, other])["profile"] == "general"
    assert compare(client, ids, profile="general", use_model=True)["model_status"] == "not_configured"


def test_no_ambiguous_or_ocr_or_corrupt_evidence(review_client):
    client, db = review_client
    ids = [upload(client, str(i), text, "contract") for i, text in enumerate((
        "合同总金额为100元。合同总金额为200元。", "合同总金额为300元。", "合同总金额为400元。"))]
    db.run("UPDATE document_versions SET parsed_content=? WHERE version_id=?",
           (json.dumps({"pages": [{"page": 1, "text": "合同总金额为300元。", "text_source": "ocr"}]}), ids[1]))
    db.run("UPDATE document_versions SET extracted_text='tampered' WHERE version_id=?", (ids[2],))
    result = compare(client, ids, profile="contract", question="合同总金额")
    assert result["rows"][1]["missing"] == [0, 1, 2]
    assert result["rows"][0]["missing"] == [1, 2]
    assert "歧义" in result["documents"][0]["warning"]
    assert "OCR" in result["documents"][1]["warning"]


def test_authorization_and_validation(review_client):
    client, db = review_client
    doc, a = _seed_document(db, None, "first")
    _, b = _seed_document(db, None, "second")
    _, foreign = _seed_document(db, "other", "secret")
    for ids, code in (([a], 422), ([a, a], 422), (list("1234567"), 422), ([a, foreign], 404), ([a, "gone"], 404)):
        assert client.post(ENDPOINT, json={"version_ids": ids}).status_code == code
    db.run("UPDATE document_versions SET status='parsed' WHERE version_id=?", (b,))
    assert client.post(ENDPOINT, json={"version_ids": [a, b], "question": "term"}).status_code == 409
    db.run("UPDATE document_versions SET document_id=?, version_number=2 WHERE version_id=?", (doc, b))
    assert client.post(ENDPOINT, json={"version_ids": [a, b]}).status_code == 422


@pytest.mark.parametrize("mode", ["valid", "unseen", "number", "repeat", "invalid", "down"])
def test_optional_model_requires_multiple_real_sources(review_client, review_app, mode):
    client, _ = review_client
    ids = [upload(client, word, f"# Methods\n\nWe use {word} on a news dataset.") for word in ("classification", "regression")]

    class Model:
        provider_name = "test"
        calls = 0

        def generate(self, prompt, *, response_schema):
            self.calls += 1
            assert "classification" in prompt and "regression" in prompt
            if mode == "down":
                raise RuntimeError("SECRET")
            if mode == "invalid":
                return "SECRET"
            return json.dumps({"findings": [{
                "dimension": "method", "refs": {"unseen": [0, 2], "repeat": [1, 1]}.get(mode, [0, 1]),
                "summary": "准确率为99%" if mode == "number" else "同用新闻数据，方法分别为分类和回归。",
            }]})

    model = Model()
    original = review_app.state.llm_provider
    try:
        review_app.state.llm_provider = model
        assert not compare(client, ids)["notes"] and model.calls == 0
        result = compare(client, ids, use_model=True)
        assert model.calls == 1 and bool(result["notes"]) == (mode == "valid")
        assert "SECRET" not in str(result)
        assert all(d["evidence"]["method"] for d in result["documents"])
    finally:
        review_app.state.llm_provider = original
