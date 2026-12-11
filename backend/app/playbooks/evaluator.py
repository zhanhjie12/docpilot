"""Deterministic risk decisions from cited fields and a pinned playbook."""

from __future__ import annotations

import re
from hashlib import sha256

from app.agents.state import EvidenceRef, ExtractedField, RiskFinding
from app.services.extraction_service import clause_requires_review, extract_facts

from .loader import load_playbook
from .models import PlaybookRule


_RENEWAL_NEGATION = re.compile(
    r"不(?:得|能|会|予|再|设)?自动续|未(?:约定)?自动续|(?:取消|停止)自动续|"
    r"须另行签订|(?:可|可以|可能)自动续|"
    r"自动续[^。；;\n]{0,24}(?:须|需)(?:经)?双方(?:书面)?同意"
)
_AUTO_RENEWAL = re.compile(r"自动续约|自动续期|自动延长")
_RENEWAL_NOTICE = re.compile(
    r"提前\s*(\d{1,3})\s*(?:个)?(?:自然)?[日天]\s*(?:向对方)?(?:书面)?(?:通知|提出异议)"
)
_PARTY = r"(?:甲方|乙方|双方|违约方|供应商|采购人|买方|卖方)"
_LIABILITY_CLAUSE = re.compile(
    rf"^(?:本(?:合同|协议)约定[，,:：]?\s*)?(?:{_PARTY}\s*(?:应|须|必须)?\s*"
    rf"(?:承担|负有|负)(?:连带)?无限(?:赔偿)?责任|(?:{_PARTY}(?:的)?\s*)?"
    rf"(?:(?:不设|无)(?:赔偿)?责任上限|(?:赔偿)?责任(?:不设|无)上限))(?=$|[，, \t])"
)
_LIABILITY_LIMIT = re.compile(
    r"不(?:应|须|再)?承担无限|无需承担无限|不适用无限|不属于无限|"
    r"(?:赔偿|责任).{0,10}(?:不超过|以[^。；;\n]+为限|上限为)"
)
_COUNTERPARTY_FORUM = re.compile(
    r"(?:争议|纠纷).{0,16}(?:由|提交|向)对方所在地(?:有管辖权的)?(?:人民)?法院"
    r"(?:管辖|审理|提起诉讼)"
)


def _renewal_notice_days(text: str) -> int | None:
    """确认自动续约及通知窗口同时成立，排除需额外同意的续约。"""

    days: set[int] = set()
    for sentence in re.split(r"[。；;\n]", text):
        renewal = _AUTO_RENEWAL.search(sentence)
        if not renewal:
            continue
        if _RENEWAL_NEGATION.search(sentence) or clause_requires_review(sentence):
            return None
        match = _RENEWAL_NOTICE.search(sentence, renewal.end())
        if match:
            notice_context = sentence[renewal.end():match.start()].strip(" ，,")
            if not notice_context or re.search(r"不续约|不续期|终止|异议", notice_context):
                days.add(int(match.group(1)))
    return next(iter(days)) if len(days) == 1 else None


def _unlimited_liability(text: str) -> bool:
    """条款明确承担无限责任或不设上限，且引文中没有抵触的限制或例外。"""

    if _LIABILITY_LIMIT.search(text):
        return False
    return any(
        _LIABILITY_CLAUSE.match(sentence.strip()) and not clause_requires_review(sentence)
        for sentence in re.split(r"[。；;\n]", text)
    )


def _supports(rule: PlaybookRule, field: ExtractedField, quote: str) -> bool:
    """Evaluate only explicitly supported positive evidence."""

    if field.status != "found" or field.name != rule.field:
        return False
    if rule.predicate == "explicit_high_risk":
        return field.value == "high" and extract_facts(quote).get("risk") == "high"
    if rule.predicate == "payment_days_gt":
        return (
            type(field.value) in (int, float)
            and field.value > rule.threshold_days
            and extract_facts(quote).get("payment_days") == field.value
        )
    if rule.predicate == "auto_renewal_short_notice":
        days = _renewal_notice_days(quote)
        return days is not None and days < rule.threshold_days
    if rule.predicate == "unlimited_liability":
        return _unlimited_liability(quote)
    if rule.predicate == "counterparty_venue":
        return any(
            _COUNTERPARTY_FORUM.search(sentence)
            and not clause_requires_review(sentence)
            and not re.search(r"不(?:应|得|可)?(?:由|提交|向)|(?:可|可以)(?:由|提交|向)|或", sentence)
            for sentence in re.split(r"[。；;\n]", quote)
        )
    return False


def evaluate_playbook(task_id: str, fields: list[ExtractedField]) -> list[RiskFinding]:
    """Create stable findings; every finding carries the exact supporting quotes."""

    playbook = load_playbook()
    findings: list[RiskFinding] = []
    scopes = sorted({(field.document_id, field.version_id) for field in fields if field.document_id and field.version_id})
    for document_id, version_id in scopes:
        scoped = [field for field in fields if field.document_id == document_id and field.version_id == version_id]
        for rule in playbook.rules:
            citations: dict[str, EvidenceRef] = {}
            for field in scoped:
                if field.name == rule.field:
                    context = "\n".join(citation.quote for citation in field.citations)
                    if rule.predicate == "unlimited_liability" and _LIABILITY_LIMIT.search(context):
                        continue
                    if rule.predicate == "auto_renewal_short_notice" and _renewal_notice_days(context) is None:
                        continue
                for citation in field.citations:
                    if (
                        citation.document_id == document_id
                        and citation.version_id == version_id
                        and _supports(rule, field, citation.quote)
                    ):
                        citations[citation.citation_id] = citation
            if not citations:
                continue
            raw_id = f"{task_id}\0{document_id}\0{version_id}\0{playbook.playbook_id}\0{playbook.version}\0{rule.rule_id}"
            findings.append(
                RiskFinding(
                    finding_id=f"finding_{sha256(raw_id.encode('utf-8')).hexdigest()[:24]}",
                    document_id=document_id,
                    version_id=version_id,
                    playbook_id=playbook.playbook_id,
                    severity=rule.severity,
                    rule_id=rule.rule_id,
                    rule_version=playbook.version,
                    title=rule.title,
                    rule_hit=True,
                    explanation=rule.explanation,
                    recommendation=rule.recommendation,
                    citations=list(citations.values()),
                )
            )
    return findings
