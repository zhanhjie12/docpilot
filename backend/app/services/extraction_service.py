"""从合同原文抽取可由筛选和审阅共同使用的结构化事实。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, localcontext
from math import isfinite
from typing import Any


FACTS_VERSION = 3
_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
_STATEMENTS = re.compile(r"(?<=[。！？；;])|\.(?=\s|$)|[\r\n]+")
_UNRESOLVED = re.compile(
    r"若|如果|如(?=未|有|发|因|需|不|经|遇)|除非|除外|例外|除[^。；;\n]{1,26}外|仅在|仅当|"
    r"以[^。；;\n]{1,40}为准|另行(?:约定|协商|确认)|另有约定|经[^。；;\n]{1,24}同意|"
    r"方可|才可|\b(?:if|subject to|unless|except)\b",
    re.I,
)

# 只接受明确的总价标签。金额识别使用等长的全角转换，引用仍指向原文。
_PRICE_WIDTH = str.maketrans("０１２３４５６７８９，．：￥（）／｜", "0123456789,.:¥()/|")
_PRICE_LABEL = re.compile(
    r"本?合同(?:含税)?(?:总承包费用|总金额|总价款?|总额|价款|金额)(?:\(或者报酬\))?|签约合同价|"
    r"(?<!\w)(?:total\s+(?:contract\s+)?(?:amount|price)|contract\s+(?:total\s+)?(?:amount|price))\b|"
    r"^总(?:价款?|金额)",
    re.I | re.M,
)
_AWARD_PRICE_LABEL = re.compile(r"(?:中标\(成交\)|中标|成交|中选)(?:总金额|总价款?|金额|价款)")
_PRICE_TAX_MARK = re.compile(r"[ \t]*\((?:不含税|未税|含税)\)")
_PRICE_SEPARATOR = re.compile(
    r"[ \t]*(?:(?:为|是|计)[ \t]*)?(?:[:|][ \t]*)?(?:(?:\((?:小写|大写)\)|小写|大写)[ \t]*[:|]?)?"
)
_PRICE_VALUE = re.compile(
    rf"(?P<currency>人民币|RMB|CNY|¥)?[ \t]*(?:"
    rf"(?P<number>{_NUMBER})[ \t]*(?P<unit>亿元|万元|亿|万|元|人民币|RMB|CNY)?(?:整)?|"
    r"(?P<written>[零〇一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟]+)[元圆]"
    r"(?:(?P<jiao>[壹贰叁肆伍陆柒捌玖])角)?(?:零?(?P<fen>[壹贰叁肆伍陆柒捌玖])分)?(?:整|正)?)",
    re.I,
)
_PRICE_MARK = re.compile(r"[ \t]*\((大写|小写)\)")
_PRICE_PAIR = re.compile(
    r"[ \t\r\n]*(?:[,|][ \t\r\n]*)?(?:"
    r"(?P<paren>\()[ \t]*(?:(?P<paren_mark>大写|小写)[ \t]*[:|][ \t]*)?|"
    r"(?P<marked>大写|小写)[ \t]*[:|][ \t]*)"
)
_PRICE_BOUNDARY = re.compile(r"[。！？；;\r\n]|[.!?](?=\s|$)")
_PRICE_CONTINUATION = re.compile(r"[ \t\r\n]+(?:[,、]|(?:但|其中|实际|具体|最终)(?:金额|价款|结算)|以)")
_PRICE_SPACE = re.compile(r"[ \t\r\n]*")
_PRICE_CLOSING = re.compile(r"[ \t]*\)")
_PRICE_UNCLEAR = re.compile(
    r"[ \t:]*(?:暂定|待定|估算|预估|不超过|不得超过|调整|变更|另行|以.{0,40}为准|约[ \t]*[0-9])"
)
_FOREIGN_CURRENCY = re.compile(r"美元|欧元|港元|港币|英镑|日元|澳元|加元|USD|EUR|HKD|GBP|JPY|AUD|CAD|[$€£]", re.I)
_PARTIAL_PRICE = re.compile(r"保证金|分项|分部分项|标包|包件|单价|分包|预算|预付款|首付|尾款|税额")
_PRICE_EXCEPTION = re.compile(
    r"暂定|待定|预估|预计|估算|参考|例如|假设|另行结算|不超过|不得超过|为限|上限|下限|另计|每(?:月|年)|"
    r"按实际.{0,12}结算|据实结算|原合同|上一版本"
)
_EXCLUDES_TAX = re.compile(r"不含税|未税")
_CNY_MULTIPLIERS = {"亿": 100_000_000, "亿元": 100_000_000, "万": 10_000, "万元": 10_000}
_WRITTEN_DIGITS = str.maketrans("零〇一二两三四五六七八九壹贰叁肆伍陆柒捌玖拾佰仟", "001223456789123456789十百千")
_WRITTEN_GROUP = re.compile(r"(?:(?P<thousands>[1-9])千)?(?:0?(?P<hundreds>[1-9])百)?(?:0?(?P<tens>[1-9]|^)十)?(?:0?(?P<ones>[1-9]))?")
_GROUP_PLACES = (1000, 100, 10, 1)
_CONTRACT_DURATION = re.compile(
    rf"(?:合同期限|协议期限|有效期限|有效期|服务期限|服务期|履行期限|履行期|"
    rf"(?:contract|agreement|service)\s+(?:duration|term)|\bduration\b|(?<!payment\s)\bterm\b)"
    rf"[^0-9。！？；;\r\n]{{0,25}}({_NUMBER})\s*(天|日|个月|月|年|days?|months?|years?)",
    re.I,
)

_DIRECT_DAY_UNITS = {"天", "日", "个自然日", "自然日", "calendar day", "calendar days", "day", "days"}
_PAYMENT_TIME = (
    rf"(?P<number>{_NUMBER})\s*(?P<unit>个工作日|工作日|个自然日|自然日|天|日|个月|月|年|"
    rf"(?:business\s+|calendar\s+)?days?|months?|years?)(?![A-Za-z0-9元])"
)
_PAYMENT_EVENT = (
    r"(?:验收(?:合格|通过)?|合同(?:签订|生效)|收到(?:合规|合法|有效)?发票|完成交付|交付)"
    r"(?:之日)?(?:后|起)"
)
_PAYMENT_AFTER = (
    r"(?:\s+(?P<after>(?:after|from)\s+"
    r"(?:acceptance|delivery|receipt of (?:the )?invoice|signing)))?"
)
_PAYMENT_PATTERNS = (
    re.compile(
        rf"(?:付款期限|支付期限|付款周期|账期|\bpayment\s+(?:terms?|period)\b)"
        rf"\s*(?:[:：]|为|是|is)?\s*(?P<trigger>{_PAYMENT_EVENT})?\s*{_PAYMENT_TIME}{_PAYMENT_AFTER}",
        re.I,
    ),
    re.compile(
        rf"(?P<trigger>{_PAYMENT_EVENT})\s*[，,]?\s*{_PAYMENT_TIME}内\s*"
        rf"(?:完成)?(?:付款|支付|付清)",
        re.I,
    ),
    re.compile(rf"\bpayment\s+is\s+due\s+within\s+{_PAYMENT_TIME}{_PAYMENT_AFTER}", re.I),
)
_INSTALLMENT = re.compile(r"首期|首付(?:款)?|预付(?:款)?|尾款|进度款|分期|第[一二三四五六七八九十\d]+期")
_PAYMENT_CONTEXT = re.compile(r"付款|支付|结算|账期|\bpayment\b", re.I)
_RISK_LABEL = re.compile(
    r"^(?:(?:风险等级|风险级别|风险评级)\s*[:：为]\s*(?P<level>[高中低])(?:风险)?|"
    r"(?:本合同\s*(?:属于|为)\s*)?(?P<label>[高中低]风险|(?:high|medium|low)\s+risk))"
    r"(?=\s*(?:$|[:：。.!！?？；;]))",
    re.I,
)
_RISK_LEVEL = {"高": "high", "中": "medium", "低": "low"}


def clause_requires_review(text: str) -> bool:
    """遇到依赖补充约定、前置条件或例外的描述时，转人工判断。"""

    return bool(_UNRESOLVED.search(text))


@dataclass(frozen=True)
class ContractAmount:
    """金额和包含其适用条件的原文区间。"""

    value: Decimal
    start: int
    end: int
    label_start: int


def _written_integer(value: str) -> int | None:
    """按人民币金额的大单位分组，跳过含糊的口语缩写。"""

    remaining = value.translate(_WRITTEN_DIGITS)
    total = 0
    for separator, multiplier in (("亿", 100_000_000), ("万", 10_000), ("", 1)):
        if separator and separator not in remaining:
            continue
        group, remaining = remaining.split(separator, 1) if separator else (remaining, "")
        if not group and not separator:
            return total
        if not group or re.search(r"千(?:0[1-9]百|[1-9]十)|百0[1-9]十|十0[1-9]|[千百][1-9]$", group):
            return None
        if group == "0" and total == 0 and not separator:
            return 0
        match = _WRITTEN_GROUP.fullmatch(group)
        if match is None:
            return None
        total += multiplier * sum(
            int(digit or "1") * place
            for digit, place in zip(match.groups(), _GROUP_PLACES)
            if digit is not None
        )
    return total


def _price_value(match: re.Match[str]) -> tuple[Decimal | None, bool]:
    """返回可比较的数值，以及该写法是否明确标出人民币。"""

    if match["written"]:
        integer = _written_integer(match["written"])
        if integer is None:
            return None, True
        jiao = (match["jiao"] or "0").translate(_WRITTEN_DIGITS)
        fen = (match["fen"] or "0").translate(_WRITTEN_DIGITS)
        return Decimal(f"{integer}.{jiao}{fen}"), True
    unit = match["unit"]
    number = match["number"].replace(",", "")
    with localcontext() as context:
        # 单位换算保留每一位数字，避免两处总价因 Decimal 的默认精度而被判成相同。
        context.prec = max(context.prec, len(number) + 8)
        value = Decimal(number) * _CNY_MULTIPLIERS.get(unit, 1)
    return value, bool(match["currency"] or (unit and unit not in {"万", "亿"}))


def _amount_evidence(text: str, label_pattern: re.Pattern[str], *, allow_tax_basis: bool) -> list[ContractAmount] | None:
    """按已知语义标签提取金额，保留原文，拒绝不确定的金额写法。"""
    source = text.translate(_PRICE_WIDTH)
    amounts: list[ContractAmount] = []
    boundaries = iter(_PRICE_BOUNDARY.finditer(source))
    boundary = next(boundaries, None)
    start = 0
    for label in label_pattern.finditer(source):
        while boundary and boundary.end() <= label.start():
            start = boundary.end()
            boundary = next(boundaries, None)
        prefix = source[start:label.start()]
        if _PARTIAL_PRICE.search(prefix.rsplit(",", 1)[-1]):
            continue
        tax = _PRICE_TAX_MARK.match(source, label.end()) if allow_tax_basis else None
        separator = _PRICE_SEPARATOR.match(source, tax.end() if tax else label.end())
        assert separator is not None
        offset = _PRICE_SPACE.match(source, separator.end()).end() if separator.group().strip() else separator.end()
        first = _PRICE_VALUE.match(source, offset)
        if first is None:
            if _PRICE_UNCLEAR.match(source, offset) or _FOREIGN_CURRENCY.match(source, offset):
                return None
            continue
        value, cny = _price_value(first)
        end = first.end()
        tax = _PRICE_TAX_MARK.match(source, end) if allow_tax_basis else None
        if tax:
            end = tax.end()
        marker = _PRICE_MARK.match(source, end)
        if marker:
            end = marker.end()
        pair = _PRICE_PAIR.match(source, end)
        second = _PRICE_VALUE.match(source, pair.end() if pair else end) if pair or marker else None
        if pair and (pair["marked"] or pair["paren_mark"]) and second is None:
            return None
        if second:
            alternate, alternate_cny = _price_value(second)
            end = second.end()
            if pair and pair["paren"]:
                closing = _PRICE_CLOSING.match(source, end)
                if closing is None:
                    return None
                end = closing.end()
            other_marker = _PRICE_MARK.match(source, end)
            if not pair and (other_marker is None or other_marker[1] == marker[1]):
                return None
            if other_marker:
                end = other_marker.end()
            if value != alternate:
                return None
            cny = cny or alternate_cny
        terminal = _PRICE_BOUNDARY.search(source, end)
        stop = terminal.start() if terminal else len(source)
        tail = source[end:stop].strip()
        if _FOREIGN_CURRENCY.match(tail):
            return None
        if tail and (tail[0] not in ",|" or re.match(r",\s*[0-9]", tail)):
            continue
        following = _PRICE_CONTINUATION.match(source, stop)
        if following:
            next_boundary = _PRICE_BOUNDARY.search(source, following.end())
            stop = next_boundary.start() if next_boundary else len(source)
        clause = source[start:stop]
        if clause_requires_review(clause) or _PRICE_EXCEPTION.search(clause) or (
            not allow_tax_basis and _EXCLUDES_TAX.search(clause)
        ):
            return None
        if value is None or not cny:
            continue
        end = terminal.end() if terminal and terminal.start() == stop and terminal.group() not in "\r\n" else stop
        # 表格中的总价必须与表格标签一起引用，正文也保留前置适用条件。
        quote = text[start:end]
        amounts.append(ContractAmount(
            value, start + len(quote) - len(quote.lstrip()), start + len(quote.rstrip()), label.start(),
        ))
    return amounts


def contract_amount_evidence(text: str, *, allow_tax_basis: bool = False) -> list[ContractAmount] | None:
    """找出明确的合同总价；跨文档核对可以保留未税金额及其口径。"""

    return _amount_evidence(text, _PRICE_LABEL, allow_tax_basis=allow_tax_basis)


def award_amount_evidence(text: str) -> list[ContractAmount] | None:
    """只读取明确的中标或成交金额标签，沿用合同金额的数值和冲突检查。"""

    return _amount_evidence(text, _AWARD_PRICE_LABEL, allow_tax_basis=True)


def contract_amounts(text: str) -> set[float]:
    """保持事实与筛选接口的数值类型，审核按原文中的金额差异判断。"""

    values = {item.value for item in contract_amount_evidence(text) or []}
    converted = {float(value) for value in values}
    return converted if len(converted) == len(values) and all(isfinite(value) for value in converted) else set()


def _payment_schedule(text: str) -> list[dict[str, Any]]:
    """保留原始期限、起算事件和摘录，多个阶段各自独立。"""

    schedule: list[dict[str, Any]] = []
    for statement in _STATEMENTS.split(text):
        clause = statement.strip()
        matches: dict[int, re.Match[str]] = {}
        for pattern in _PAYMENT_PATTERNS:
            for match in pattern.finditer(clause):
                matches.setdefault(match.start("number"), match)
        for _, match in sorted(matches.items()):
            number = float(match["number"].replace(",", ""))
            if not isfinite(number):
                continue
            groups = match.groupdict()
            trigger = groups.get("trigger") or groups.get("after")
            prefix = clause[:match.start()]
            compound = bool(trigger and re.search(r"(?:并|且|同时)\s*$", prefix))
            schedule.append({
                "trigger": None if compound else trigger,
                "value": number,
                "unit": match["unit"],
                "installment": bool(_INSTALLMENT.search(clause)),
                "requires_review": compound or clause_requires_review(clause),
                "quote": clause,
            })
    return schedule


def _payment_days(schedule: list[dict[str, Any]], text: str) -> int | None:
    """仅把单一、明确且可直接按日比较的付款期限提供给规则。"""

    if not schedule or any(
        term["installment"] or term["requires_review"] or term["unit"].lower() not in _DIRECT_DAY_UNITS
        or not term["value"].is_integer()
        for term in schedule
    ):
        return None
    if any(
        _PAYMENT_CONTEXT.search(clause) and (_INSTALLMENT.search(clause) or clause_requires_review(clause))
        for clause in _STATEMENTS.split(text)
    ):
        return None
    terms = {(term["trigger"], term["value"], term["unit"].lower()) for term in schedule}
    return int(schedule[0]["value"]) if len(terms) == 1 else None


def _duration_days(text: str) -> int | None:
    """保持现有合同存续期限的天数口径，付款期限单独处理。"""

    values: set[int] = set()
    for match in _CONTRACT_DURATION.finditer(text):
        number = float(match[1].replace(",", ""))
        if isfinite(number) and number.is_integer():
            unit = match[2].lower()
            multiplier = 30 if unit in {"个月", "月", "month", "months"} else 365 if unit in {"年", "year", "years"} else 1
            values.add(int(number) * multiplier)
    return next(iter(values)) if len(values) == 1 else None


def _risk_level(text: str) -> str | None:
    """风险等级只从明确的风险评级获取，具体风险由 Playbook 独立判断。"""

    levels = set()
    for statement in _STATEMENTS.split(text):
        match = _RISK_LABEL.match(statement.strip())
        if match:
            label = match["level"] or match["label"]
            levels.add(_RISK_LEVEL.get(label[0], label.lower().split()[0]))
    return next(iter(levels)) if len(levels) == 1 else None


def extract_facts(text: str) -> dict[str, Any]:
    """提取能被原文直接支撑的合同字段，保留付款原文供查看。"""

    amounts = contract_amounts(text)
    schedule = _payment_schedule(text)
    facts = {
        "extraction_version": FACTS_VERSION,
        "amount": next(iter(amounts)) if len(amounts) == 1 else None,
        "duration_days": _duration_days(text),
        "payment_days": _payment_days(schedule, text),
        "payment_schedule": schedule,
        "risk": _risk_level(text),
    }
    return {
        **facts,
        "missing_fields": [field for field in ("amount", "duration_days", "risk") if facts[field] is None],
    }


def resolve_extracted_facts(cached: dict[str, Any], source: str | None) -> dict[str, Any]:
    """旧缓存以已保存的原文重新计算。缺少可回放正文时按证据不足处理。"""

    if source and isinstance(cached, dict) and cached.get("extraction_version") == FACTS_VERSION:
        return cached
    return extract_facts(source or "")
