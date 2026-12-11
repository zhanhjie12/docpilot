"""回归保护试点评测的引用和人工暂停口径。"""

from evals.scripts.evaluate_zh_contract_e2e import score_question, score_review


def test_correct_value_requires_a_replayed_gold_page():
    quote = "合同金额为100万元。"
    document = {
        "document_id": "doc",
        "latest_version": {
            "extracted_text": "标题\n\n" + quote,
            "parsed_content": {"pages": [{"page": 1, "text": "标题"}, {"page": 2, "text": quote}]},
        },
    }
    label = {"id": "q", "category": "amount", "answerable": True,
             "source": {"page": 2, "tokens": ["100万元"]}}
    citation = {"document_id": "doc", "version_id": "v", "page": 2,
                "char_start": 4, "char_end": 4 + len(quote), "quote": quote}
    result = {"status": "answered", "answer": quote, "citations": [citation]}
    assert score_question(label, result, document, "v")["outcome"] == "correct_answer"
    result["answer"] = "合同金额为200万元。"
    assert score_question(label, result, document, "v")["outcome"] == "wrong_answer"
    result["citations"] = [{**citation, "page": 1}]
    assert score_question(label, result, document, "v")["outcome"] == "unverified_answer"
    result = {"status": "insufficient_evidence", "answer": None, "citations": []}
    assert score_question(label, result, document, "v")["outcome"] == "false_refusal"
    assert score_question({**label, "answerable": False}, result, document, "v")["outcome"] == "correct_refusal"


def test_waiting_review_is_not_a_true_negative():
    case = {"fields": [{"name": "amount", "expected": 100}],
            "risks": [{"rule_id": "unlimited_liability", "expected": False}]}
    document = {
        "facts": {"amount": 100}, "document_id": "doc",
        "latest_version": {"extracted_text": "", "parsed_content": {"pages": []}},
    }
    reviewed = score_review(case, {"agent": None, "findings": []}, document, "v")
    assert not reviewed["report_published"]
    assert reviewed["fields"][0]["metadata"] == "correct"
    assert reviewed["fields"][0]["outcome"] == "blocked"
    assert reviewed["risks"][0]["outcome"] == "blocked"
