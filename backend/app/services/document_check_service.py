"""在两个固定版本之间核对原文或采购总价。"""

from __future__ import annotations

import re
from decimal import Decimal
from unicodedata import normalize

from app.core.exceptions import AppError
from app.domain.schemas import DocumentCheckCreateRequest, DocumentCheckEvidence, DocumentCheckScope
from app.infrastructure.database import SQLiteDatabase, json_loads
from app.rag.citations import citation_from_page, replay_chunk_citations
from app.rag.search import search_chunks
from app.services.extraction_service import award_amount_evidence, contract_amount_evidence


RULE_VERSION = "document_check_v1"
# 项目、标包和供应商都必须有独立的原文依据。重复的相同记录可合并。
_SCOPE_PATTERNS = {
    "project": re.compile(r"(?<![子原])(?:项目编号|采购编号|招标(?:文件)?编号)[ \t]*[:：|][ \t]*([A-Za-zＡ-Ｚａ-ｚ0-9０-９][A-Za-zＡ-Ｚａ-ｚ0-9０-９_./－-]{0,99})"),
    "lot": re.compile(r"(?:合同包号|采购包号|标包号|包号)[ \t]*[:：|][ \t]*([A-Za-z0-9０-９一二三四五六七八九十-]{1,20})|(?:合同包|采购包|标包)[ \t]*([0-9０-９]{1,4})(?![0-9０-９])"),
    "supplier": re.compile(r"(?:中标(?:人|供应商)|成交供应商|供应商名称|乙方)(?:名称)?[ \t]*[:：|][ \t]*([^\n\r；;。|，,]{1,140})"),
}
_SCOPE_NAMES = {"project": "项目编号", "lot": "标包", "supplier": "供应商"}
_TAX = re.compile(r"不含税|未税|含税")
_RESTRICTED_TOTAL = re.compile(r"年度|每[年月]|[年月]度|[一二三四五六七八九十\d]+[年月]总[价额]|前提下|分包|分项")
_INVALID_AWARD = re.compile(
    r"(?:中标|成交)(?:结果)?[已被]?取消|取消原?(?:中标|成交)|更正前|更正公告|成交结果无效|废标|流标|"
    r"候选人公示|拟中标|拟成交|原中标金额|原成交金额"
)


def load_check_versions(db: SQLiteDatabase, scope: DocumentCheckScope, owner_id: str | None) -> tuple[dict, dict]:
    """同时验证两个确切版本的归属与索引状态。"""

    requested = (scope.left_version_id, scope.right_version_id)
    rows = db.all(
        "SELECT v.version_id,v.document_id,v.version_number,v.status,v.extracted_text,v.parsed_content,"
        "v.content_sha256,d.display_name,d.document_type FROM document_versions v "
        "JOIN documents d ON d.document_id=v.document_id WHERE v.version_id IN (?,?) AND d.owner_id IS ?",
        (*requested, owner_id),
    )
    versions = {row["version_id"]: row for row in rows}
    if len(versions) != 2:
        raise AppError(code="CHECK_VERSION_NOT_FOUND", message="核对范围内的文档版本不存在", status_code=404)
    if any(row["status"] != "indexed" for row in rows):
        raise AppError(code="DOCUMENT_NOT_READY", message="两份文档都需要完成索引", status_code=409)
    return versions[requested[0]], versions[requested[1]]


def candidate_citations(db: SQLiteDatabase, version: dict, query: str, owner_id: str | None) -> list[dict]:
    """用同一版索引提供可回放的候选供用户选择。"""

    version_id = version["version_id"]
    rows = search_chunks(db, query, version_ids=[version_id], top_k=5)
    return replay_chunk_citations(db, [row.chunk for row in rows], owner_id, explicit_versions=(version_id,))


def _pages(version: dict) -> list[dict]:
    return (json_loads(version["parsed_content"], {}) or {}).get("pages", [])


def _citation(version: dict, page: int, quote: str) -> dict | None:
    """引用必须来自指定页的原生文本并能逐字定位。"""

    if not any(row.get("page") == page and row.get("text_source") != "ocr" for row in _pages(version)):
        return None
    result = citation_from_page(version, page, quote)
    return result.model_dump() if result else None


def _side(version: dict) -> dict:
    return {
        **{key: version[key] for key in ("document_id", "version_id", "version_number", "display_name", "document_type", "content_sha256")},
        "citation": None, "value": None, "currency": None, "tax_basis": None, "scope": {}, "reason": None,
    }


def _text_side(version: dict, evidence: DocumentCheckEvidence | None) -> dict:
    side = _side(version)
    if evidence is None:
        return {**side, "reason": "未选择原文摘录。"}
    citation = _citation(version, evidence.page, evidence.quote.strip())
    if citation is None:
        raise AppError(code="CHECK_EVIDENCE_UNVERIFIED", message="摘录无法在指定版本和页码唯一定位，或来源是 OCR 页。", status_code=422,
                       details={"version_id": version["version_id"], "page": evidence.page})
    return {**side, "citation": citation}


def _scope_facts(version: dict, pages: list[dict]) -> dict:
    scope = {}
    for field, pattern in _SCOPE_PATTERNS.items():
        values = {}
        for page in pages:
            for match in pattern.finditer(page["text"]):
                value = next(group for group in match.groups() if group is not None).strip()
                if not value:
                    continue
                key = normalize("NFKC", value).casefold()
                if field == "lot" and key.isascii() and key.isdecimal():
                    key = key.lstrip("0") or "0"
                if key not in values:
                    values[key] = (value, page["page"], match.group().strip())
        if len(values) == 1:
            key, (value, page, quote) = next(iter(values.items()))
            citation = _citation(version, page, quote)
            if citation:
                scope[field] = {"key": key, "value": value, "citation": citation}
    return scope


def _amount_side(version: dict, *, award: bool) -> dict:
    """扫描被授权的完整版本，确认有唯一可回放的总价及其口径。"""

    side = _side(version)
    pages = _pages(version)
    if not pages or any(not page.get("text", "").strip() or page.get("text_source") == "ocr" for page in pages):
        return {**side, "reason": "版本有未确认 OCR 或不可读页面，无法确认总价覆盖。"}
    side["scope"] = _scope_facts(version, pages)
    evidence = []
    for page in pages:
        text = page["text"]
        if award and _INVALID_AWARD.search(text):
            return {**side, "reason": "发现成交结果更正或取消表述，需要人工确认适用的结果。"}
        amounts = award_amount_evidence(text) if award else contract_amount_evidence(text, allow_tax_basis=True)
        if amounts is None:
            return {**side, "reason": "发现冲突、非人民币金额或未明确的总价条件。"}
        for amount in amounts:
            quote = text[amount.start:amount.end]
            citation = _citation(version, page["page"], quote)
            if citation is None:
                return {**side, "reason": "总价摘录无法回放到该版本原文。"}
            tax = {"inclusive" if marker == "含税" else "exclusive" for marker in _TAX.findall(quote)}
            basis = next(iter(tax)) if len(tax) == 1 else None
            evidence.append((amount.value, basis, len(tax) > 1 or bool(_RESTRICTED_TOTAL.search(quote)), citation))
    if len({entry[0] for entry in evidence}) != 1:
        return {**side, "reason": "未找到唯一明确的成交总价。" if award else "未找到唯一明确的合同总价。"}
    bases = {entry[1] for entry in evidence if entry[1] is not None}
    selected = next((entry for entry in evidence if entry[1] is not None), evidence[0])
    value, _, _, citation = selected
    basis = next(iter(bases)) if len(bases) == 1 and not any(entry[2] for entry in evidence) else None
    return {**side, "value": format(value, "f"), "currency": "CNY", "tax_basis": basis, "citation": citation}


def evaluate_document_check(payload: DocumentCheckCreateRequest, left: dict, right: dict) -> dict:
    """只有证据及口径均成立时返回自动比对结果。"""

    if payload.mode == "clause_text":
        left_side = _text_side(left, payload.left_evidence)
        right_side = _text_side(right, payload.right_evidence)
        if left_side["citation"] and right_side["citation"]:
            equal = " ".join(left_side["citation"]["quote"].split()) == " ".join(right_side["citation"]["quote"].split())
            result = ("match", "所选摘录文字一致。") if equal else ("difference", "所选摘录文字存在差异，请核对条款含义。")
        else:
            result = "insufficient_evidence", "无依据。请选择两侧可定位的原文。"
    else:
        if left["document_type"] != "contract":
            raise AppError(code="CHECK_CONTRACT_REQUIRED", message="采购总价核对的左侧应为合同。", status_code=422)
        left_side, right_side = _amount_side(left, award=False), _amount_side(right, award=True)
        missing = [name for name in _SCOPE_NAMES if name not in left_side["scope"] or name not in right_side["scope"]]
        differs = [name for name in _SCOPE_NAMES if name not in missing
                   and left_side["scope"][name]["key"] != right_side["scope"][name]["key"]]
        if not left_side["citation"] or not right_side["citation"]:
            result = "insufficient_evidence", "无依据。需要两侧可核验的总价原文。"
        elif differs or missing:
            fields = "、".join(_SCOPE_NAMES[name] for name in differs or missing)
            result = "basis_unconfirmed", f"{fields}{'不一致' if differs else '缺少可核实依据'}，请确认两份材料的采购范围。"
        elif not left_side["tax_basis"] or left_side["tax_basis"] != right_side["tax_basis"]:
            result = "basis_unconfirmed", "两侧含税口径或适用期间需要确认。"
        elif Decimal(left_side["value"]) == Decimal(right_side["value"]):
            result = "match", "项目、标包和供应商已核对，人民币总价一致。"
        else:
            result = "difference", "项目、标包和供应商已核对，两侧人民币总价存在差异。"
    return {"status": result[0], "reason": result[1], "left": left_side, "right": right_side}
