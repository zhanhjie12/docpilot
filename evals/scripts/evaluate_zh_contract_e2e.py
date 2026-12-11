"""运行本地真实采购合同试标评测。输出只含样本 ID、状态、计数和耗时。"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
import json
import logging
import math
import os
from pathlib import Path
from shutil import rmtree
import sys
from time import perf_counter, sleep
import unicodedata
from uuid import uuid4

import pymupdf
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.core.config import Settings  # noqa: E402
from app.core.middleware import wrap_http_app  # noqa: E402
from app.main import create_app  # noqa: E402
from app.playbooks.loader import load_playbook  # noqa: E402


RAW_DIR = ROOT / "evals" / "raw" / "zh_procurement"
WORK_DIR = ROOT / "evals" / "processed" / "zh_procurement_e2e_v1"
MANIFEST = ROOT / "evals" / "zh_procurement_manifest_v1.json"
MODEL = "BAAI/bge-small-zh-v1.5"
FINAL = {"succeeded", "waiting_human", "failed", "cancelled"}


class EvaluationError(Exception):
    """可公开记录的评测失败代码，避免复制接口正文。"""


@contextmanager
def scratch_directory():
    """继承工作区目录权限，每次运行使用独立的 SQLite 和上传目录。"""

    WORK_DIR.mkdir(exist_ok=True)
    root = WORK_DIR.resolve()
    path = root / f"run-{uuid4().hex}"
    path.mkdir()
    try:
        yield path
    finally:
        if path.resolve() != path or path.parent != root:
            raise RuntimeError("evaluation scratch path changed")
        rmtree(path)


def normalized(text: str) -> str:
    """只统一空白、全半角和大小写，保留金额、单位和标点区别。"""

    return "".join(unicodedata.normalize("NFKC", text).split()).casefold()


def contains(text: str, tokens: list[str]) -> bool:
    return all(normalized(token) in text for token in tokens)


def load_cases(labels: Path) -> tuple[dict, list[tuple[dict, Path]]]:
    """校验来源、哈希、独立标注状态和每条标签在原始 PDF 的页码。"""

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    sources = {item["id"]: item for item in manifest["files"] if item["document_type"] == "contract"}
    dataset = json.loads(labels.read_text(encoding="utf-8"))
    if dataset.get("schema_version") != 1 or not dataset.get("cases") or not dataset.get("annotator"):
        raise ValueError("invalid evaluation dataset header")
    cases = []
    seen: set[str] = set()
    groups: dict[str, str] = {}
    valid_rule_ids = {rule.rule_id for rule in load_playbook().rules}
    for case in dataset["cases"]:
        case_id, split, group = case["case_id"], case["split"], case["source_group"]
        if case_id not in sources or case_id in seen or split not in {"pilot", "diagnostic"}:
            raise ValueError(f"invalid evaluation case: {case_id}")
        if not group or groups.setdefault(group, split) != split:
            raise ValueError(f"mixed split for source group: {case_id}")
        if (
            case["annotation_status"] not in {"pending_human_review", "human_reviewed"}
            or (case["annotation_status"] == "human_reviewed" and not dataset.get("reviewer"))
        ):
            raise ValueError(f"invalid annotation review status: {case_id}")
        seen.add(case_id)
        source = sources[case_id]
        path = (ROOT / source["raw_path"]).resolve()
        if not path.is_relative_to(RAW_DIR.resolve()) or path.suffix.lower() != ".pdf":
            raise ValueError(f"unexpected source path: {case_id}")
        if sha256(path.read_bytes()).hexdigest() != case["source_sha256"] or case["source_sha256"] != source["sha256"]:
            raise ValueError(f"source content hash changed: {case_id}")
        questions, fields, risks = case["questions"], case["fields"], case["risks"]
        if not questions or any(type(item["answerable"]) is not bool or not item["question"].strip() for item in questions):
            raise ValueError(f"unlabelled questions: {case_id}")
        if len({item["id"] for item in questions}) != len(questions):
            raise ValueError(f"duplicate question IDs: {case_id}")
        if any(item["rule_id"] not in valid_rule_ids or type(item["expected"]) is not bool for item in risks):
            raise ValueError(f"invalid risk assertion: {case_id}")
        with pymupdf.open(path) as document:
            pages = [normalized(page.get_text()) for page in document]
        for label in [*questions, *fields, *risks]:
            page, tokens = label["source"]["page"], label["source"]["tokens"]
            if not (1 <= page <= len(pages) and tokens and all(normalized(token) for token in tokens)):
                raise ValueError(f"invalid evidence anchor: {case_id}, page {page}")
            if not contains(pages[page - 1], tokens):
                raise ValueError(f"evidence anchor does not replay: {case_id}, page {page}")
        cases.append((case, path))
    if not any(case["split"] == "pilot" for case, _ in cases):
        raise ValueError("at least one pilot case is required")
    return dataset, cases


def checked(response, step: str):
    """只把接口和状态码带进评测报告。"""

    if not response.is_success:
        raise EvaluationError(f"{step}:http_{response.status_code}")
    return response


def wait_for_task(client: TestClient, task_id: str, timeout: float) -> dict:
    limit = perf_counter() + timeout
    while perf_counter() < limit:
        task = checked(client.get(f"/api/v1/tasks/{task_id}"), "task").json()
        if task["status"] in FINAL:
            return task
        sleep(0.1)
    raise EvaluationError("task:timeout")


def replayed_citations(citations: list[dict], document: dict, version_id: str) -> list[dict]:
    """独立核对文档、版本、页码、偏移和逐字原文，保留真实引用。"""

    version = document["latest_version"]
    text = version["extracted_text"]
    page_ranges: dict[int, tuple[int, int]] = {}
    cursor = 0
    for page in version["parsed_content"]["pages"]:
        end = cursor + len(page["text"])
        page_ranges[page["page"]] = (cursor, end)
        cursor = end + 2
    exact = []
    for citation in citations:
        start, end = citation.get("char_start"), citation.get("char_end")
        first, last = page_ranges.get(citation.get("page"), (-1, -1))
        if (
            citation.get("document_id") == document["document_id"]
            and citation.get("version_id") == version_id
            and type(start) is int and type(end) is int and 0 <= first <= start < end <= last <= len(text)
            and text[start:end] == citation.get("quote")
        ):
            exact.append(citation)
    return exact


def has_gold_evidence(citations: list[dict], label: dict) -> bool:
    source = label["source"]
    passages = [normalized(item["quote"]) for item in citations if item["page"] == source["page"]]
    return all(any(normalized(token) in passage for passage in passages) for token in source["tokens"])


def score_question(label: dict, result: dict, document: dict, version_id: str) -> dict:
    citations = result.get("citations", [])
    exact = replayed_citations(citations, document, version_id)
    evidence_hit = has_gold_evidence(exact, label) if label["answerable"] else None
    if result["status"] == "answered" and result.get("answer"):
        matches = contains(normalized(result["answer"]), label["source"]["tokens"])
        if not label["answerable"]:
            outcome = "false_answer"
        elif not exact or len(exact) != len(citations):
            outcome = "unverified_answer"
        elif matches and evidence_hit:
            outcome = "correct_answer"
        else:
            outcome = "wrong_answer"
    elif result["status"] == "insufficient_evidence" and result.get("answer") is None:
        outcome = "false_refusal" if label["answerable"] else "correct_refusal"
    else:
        outcome = "unexpected_response"
    return {
        "id": label["id"], "category": label["category"], "answerable": label["answerable"],
        "outcome": outcome, "evidence_status": result.get("evidence_status"), "gold_evidence_hit": evidence_hit,
        "citations": len(citations), "replayed": len(exact),
    }


def score_review(label_case: dict, export: dict, document: dict, version_id: str) -> dict:
    agent = export.get("agent")
    findings = export.get("findings", [])
    field_results = []
    for label in label_case["fields"]:
        name, expected = label["name"], label["expected"]
        meta = document["facts"].get(name)
        metadata = "correct" if meta == expected else "missing" if meta is None else "wrong"
        outcome = "blocked"
        if agent:
            field = next((item for item in agent["fields"] if item["name"] == name), None)
            if field is None or field.get("status") != "found":
                outcome = "correct" if expected is None else "missing"
            elif field.get("value") != expected:
                outcome = "wrong"
            else:
                exact = replayed_citations(field["citations"], document, version_id)
                outcome = "correct" if has_gold_evidence(exact, label) else "wrong_evidence"
        field_results.append({"name": name, "metadata": metadata, "outcome": outcome})

    risk_results = []
    for label in label_case["risks"]:
        rule_id, expected = label["rule_id"], label["expected"]
        matching = [item for item in findings if item["rule_id"] == rule_id]
        if agent is None:
            outcome = "blocked"
        elif not matching:
            outcome = "false_negative" if expected else "true_negative"
        elif not expected:
            outcome = "false_positive"
        else:
            supports = any(has_gold_evidence(replayed_citations(item["citations"], document, version_id), label)
                           for item in matching)
            outcome = "true_positive" if supports else "wrong_evidence"
        risk_results.append({"rule_id": rule_id, "expected": expected, "outcome": outcome})

    citations = agent.get("citations", []) if agent else []
    return {
        "report_published": agent is not None,
        "fields": field_results,
        "risks": risk_results,
        "agent_citations": len(citations),
        "agent_citations_replayed": len(replayed_citations(citations, document, version_id)),
    }


def evaluate_case(client: TestClient, case: dict, path: Path, timeout: float) -> dict:
    row = {"id": case["case_id"], "split": case["split"], "questions": []}
    try:
        started = perf_counter()
        upload = checked(client.post("/api/v1/documents", files={
            "file": (case["case_id"] + ".pdf", path.read_bytes(), "application/pdf"),
        }), "upload").json()
        indexed = wait_for_task(client, upload["task_id"], timeout)
        row["upload_ms"] = round((perf_counter() - started) * 1000, 2)
        row["index_status"] = indexed["status"]
        if indexed["status"] != "succeeded":
            raise EvaluationError("index:" + indexed["status"])
        doc_id, version_id = upload["document_id"], upload["version_id"]
        document = checked(client.get(f"/api/v1/documents/{doc_id}"), "document").json()
        pages = document["latest_version"]["parsed_content"]["pages"]
        row["pages"] = len(pages)
        row["ocr_pages"] = [item["page"] for item in pages if item.get("text_source") == "ocr"]
        row["unreadable_pages"] = [item["page"] for item in pages if not item["text"].strip()]
        scope = {"document_ids": [doc_id], "version_ids": [version_id]}
        chat = checked(client.post("/api/v1/chat/sessions", json=scope), "chat").json()
        for question in case["questions"]:
            started = perf_counter()
            answer = checked(client.post(f"/api/v1/chat/{chat['session_id']}/ask", json={
                **scope, "question": question["question"], "top_k": 5,
            }), "ask").json()
            scored = score_question(question, answer, document, version_id)
            row["questions"].append({**scored, "latency_ms": round((perf_counter() - started) * 1000, 2)})
        started = perf_counter()
        review = checked(client.post("/api/v1/reviews", json=scope), "review").json()
        task = wait_for_task(client, review["task_id"], timeout)
        row["review_ms"] = round((perf_counter() - started) * 1000, 2)
        row["review_status"] = task["status"]
        review_path = f"/api/v1/reviews/{review['review_id']}"
        state = checked(client.get(review_path + "/workflow"), "workflow").json()["state"] or {}
        row["review_node"] = state.get("current_node")
        row["issue_codes"] = sorted({
            issue["code"]
            for node in state.get("node_results", {}).values()
            for issue in node.get("output", {}).get("issues", [])
        })
        export = checked(client.get(review_path + "/report"), "report").json()
        row["analysis"] = score_review(case, export, document, version_id)
        for fmt, expect in (("markdown", "# 文档审阅报告"), ("csv", "finding_id,severity,rule_id")):
            response = checked(client.get(review_path + "/report", params={"format": fmt}), "export_" + fmt)
            if not response.text.startswith(expect):
                raise EvaluationError("export_" + fmt + ":invalid_body")
        row["exports_ok"] = True
    except EvaluationError as exc:
        row["failure"] = str(exc)
    return row


def distribution(values: list[float]) -> dict:
    ordered = sorted(values)
    return {
        "n": len(ordered),
        **{f"p{p}_ms": ordered[math.ceil(len(ordered) * p / 100) - 1] if ordered else None for p in (50, 95)},
    }


def summarize(rows: list[dict], cases: list[tuple[dict, Path]]) -> dict:
    pilot = [row for row in rows if row["split"] == "pilot"]
    all_questions = [item for row in pilot for item in row["questions"]]
    positive = [item for item in all_questions if item["answerable"]]
    negative = [item for item in all_questions if not item["answerable"]]
    analyses = [row["analysis"] for row in pilot if "analysis" in row]
    fields = [item for analysis in analyses for item in analysis["fields"]]
    risks = [item for analysis in analyses for item in analysis["risks"]]
    ok_exports = sum(bool(row.get("exports_ok")) for row in pilot)
    return {
        "pilot_documents": len(pilot),
        "indexed_documents": sum(row.get("index_status") == "succeeded" for row in pilot),
        "reports_published": sum(analysis["report_published"] for analysis in analyses),
        "exports_ok": ok_exports,
        "expected_qa": sum(len(case["questions"]) for case, _ in cases if case["split"] == "pilot"),
        "executed_qa": len(all_questions),
        "answerable": len(positive),
        "unanswerable": len(negative),
        "qa": dict(Counter(item["outcome"] for item in all_questions)),
        "gold_page_hits": sum(bool(item["gold_evidence_hit"]) for item in positive),
        "qa_citations": sum(item["citations"] for item in all_questions),
        "qa_citations_replayed": sum(item["replayed"] for item in all_questions),
        "agent_citations": sum(item["agent_citations"] for item in analyses),
        "agent_citations_replayed": sum(item["agent_citations_replayed"] for item in analyses),
        "metadata_fields": dict(Counter(item["metadata"] for item in fields)),
        "agent_fields": dict(Counter(item["outcome"] for item in fields)),
        "risk_labels": {"positive": sum(item["expected"] for item in risks), "negative": sum(not item["expected"] for item in risks)},
        "risk": dict(Counter(item["outcome"] for item in risks)),
        "upload": distribution([row["upload_ms"] for row in pilot if "upload_ms" in row]),
        "question": distribution([item["latency_ms"] for item in all_questions]),
        "review": distribution([row["review_ms"] for row in pilot if "review_ms" in row]),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--device", choices=["lexical", "cpu", "cuda"], default="lexical")
    parser.add_argument("--ocr-dir", type=Path)
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args()
    if args.output.resolve() == args.labels.resolve() or args.output.resolve().is_relative_to(RAW_DIR.resolve()):
        parser.error("output must differ from input and be outside the raw directory")
    if args.timeout <= 0:
        parser.error("task timeout must be positive")
    if args.ocr_dir and any(not (args.ocr_dir / f"{lang}.traineddata").is_file() for lang in ("chi_sim", "eng")):
        parser.error("OCR directory must contain chi_sim.traineddata and eng.traineddata")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    dataset, cases = load_cases(args.labels)
    with scratch_directory() as local:
        provider = "disabled" if args.device == "lexical" else "local"
        settings = Settings(
            _env_file=None, database_url=f"sqlite:///{(local / 'analysis.db').as_posix()}",
            upload_dir=local / "uploads", task_workers=1, auth_required=False,
            llm_provider="mock", llm_wire_api="chat_completions", embedding_provider=provider,
            embedding_model=MODEL, embedding_device="cpu" if provider == "disabled" else args.device,
            embedding_min_score=0.25, embedding_batch_size=16, rerank_model="",
            ocr_tessdata_dir=args.ocr_dir.resolve() if args.ocr_dir else None, ocr_languages="chi_sim+eng",
        )
        with TestClient(wrap_http_app(create_app(settings)), raise_server_exceptions=False) as client:
            logging.getLogger("docpilot.http").setLevel(logging.WARNING)
            checked(client.get("/ready"), "ready")
            rows = []
            for case, path in cases:
                row = evaluate_case(client, case, path, args.timeout)
                rows.append(row)
                print(f"{row['id']} {row.get('failure') or row.get('review_status')}", flush=True)

    output = {
        "dataset_id": dataset["dataset_id"], "labels_sha256": sha256(args.labels.read_bytes()).hexdigest(),
        "annotation_status": dict(Counter(case.get("annotation_status") for case, _ in cases)),
        "configuration": {
            "device": args.device, "embedding_model": MODEL if provider == "local" else None,
            "ocr": bool(args.ocr_dir), "parser": pymupdf.VersionBind, "top_k": 5,
            "playbook": load_playbook().version, "llm_provider": "mock", "reranker": "disabled", "auth_required": False,
        },
        "summary": summarize(rows, cases),
        "rows": rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Report saved: {args.output}", flush=True)


if __name__ == "__main__":
    main()
