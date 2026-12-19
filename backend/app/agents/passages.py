"""Find complete, replayable passages for specific questions, including PDF line wraps."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterator

from app.services.model_evidence import cite_verbatim

_DURATION = r"[零一二两三四五六七八九十百〇\d]+(?:个)?(?:工作日|自然日|天|日|月|年)"
_FEE = r"(?:逾期付款|迟延付款|延迟付款|付款逾期)"
_PAY = r"(?:支付|付清|付款|给付)"
_EXCEPTION = re.compile(
    r"另行约定|另有约定|另行协商|以.{0,32}为准|另有规定|不适用|除外|除非|免收|"
    r"不承担|不支付|不得支付|不付款|不予支付|不计收|无需支付|详见|参见|不再适用|作废|变更为|仅供参考|示例"
)


@dataclass(frozen=True)
class Topic:
    name: str
    terms: str
    requires: tuple[str, ...]


def topic_for(question: str) -> Topic | None:
    """Select a search strategy, never infer a missing value or a missing unit."""
    q = re.sub(r"\s+", "", question).rstrip("？?。")
    q = re.sub(r"^(?:请问|按合同[，,]?|本合同|合同约定的|合同规定|该合同)", "", q)
    if re.search(r"第[\d.]+款|省略|若|假如|能否|是否可以|统一|同一个|固定|哪天|日期|无需|不需要", q):
        return None
    if re.fullmatch(r"(?:服务期限|服务期|服务时长)(?:是|为)?(?:多长时间|多久|多少年|多少个月)?", q):
        return Topic("duration", "服务期限 服务期 服务时间", (rf"服务(?:期限|期|时间)[：:为是]{{1,2}}{_DURATION}",))
    if re.fullmatch(r"(?:逾期付款|付款逾期|迟延付款|延迟付款)(?:的)?违约金(?:率)?(?:是多少|如何计算|怎么计算|多少)?", q):
        return Topic("penalty", "逾期付款 迟延付款 违约金", (
            rf"{_FEE}.{{0,60}}违约金", r"(?:每日|每天|按日|日利率)", r"\d+(?:\.\d+)?[%％‰‱]|[万千百]分之",
        ))
    week = re.fullmatch(r"(?:迟付|逾期付款|迟延付款)(?:的)?(第[一二三四五六七八九十\d]+周)(?:到|至)(第[一二三四五六七八九十\d]+周)(?:的)?每周违约金率(?:是)?多少", q)
    if week:
        return Topic("weekly", "迟延付款 逾期付款 每周 违约金", (
            rf"{week[1]}(?:到|至){week[2]}[，,]?每周{_FEE}违约金.{{0,24}}[0-9]+(?:\.[0-9]+)?[%％‰‱]",
        ))
    if re.fullmatch(r"(?:付款条件|支付条件)(?:是什么|有哪些)?|(?:付清货款|付款|支付货款)(?:需|须|需要)满足(?:哪些|什么)条件", q):
        return Topic("conditions", "支付条件 付款条件 验收 发票 付清", (
            r"(?:验收合格|收到.{0,12}发票|验收通过|试用期满)", rf"{_PAY}(?!条件|期限|计划|比例|金额|时间)",
        ))
    if re.fullmatch(r"(?:收到(?:有效|合规)?发票|收票)后(?:多少|几)(?:个)?(?:工作日|自然日|天|日)内(?:支付|给付)预付款", q):
        return Topic("advance", "收到发票 预付款 预付", (
            rf"收到.{{0,10}}发票后.{{0,10}}{_DURATION}内.{{0,15}}预付款", _PAY,
        ))
    if re.fullmatch(r"验收(?:合格|通过)?后.{0,12}试用.{0,12}(?:多久|多少天|几天)(?:内)?付款", q):
        return Topic("trial", "验收 试用 付款条件 支付款项", (
            rf"验收(?:合格|通过).{{0,45}}试用.{{0,55}}{_DURATION}内{_PAY}",
        ))
    if re.fullmatch(r"质保金(?:什么时候|何时|多久后)(?:付款|支付|返还|退还)(?:[，,、]?是否计息)?", q):
        return Topic("retention", "质保金 返还 无息 计息", (
            "质保金", _DURATION, r"返还|支付|付款|退还", *((r"无息|计息|利息",) if "息" in q else ()),
        ))
    return None


def _merge(sources: list[dict]) -> list[dict]:
    """Join adjacent verified ranges; never fill a gap with inferred characters."""
    merged: list[dict] = []
    for c in sorted(sources, key=lambda x: x["char_start"]):
        if merged and merged[-1]["page"] == c["page"] and merged[-1]["char_end"] >= c["char_start"]:
            head = merged[-1]
            overlap = head["char_end"] - c["char_start"]
            if head["char_end"] >= c["char_end"]:
                continue
            if overlap and not head["quote"].endswith(c["quote"][:overlap]):
                return []
            head["quote"] += c["quote"][overlap:]
            head["char_end"] = c["char_end"]
            head["citation_id"] = f"cite_source_{head['version_id']}_{head['char_start']}_{head['char_end']}"
        else:
            merged.append(dict(c))
    return merged


def _windows(text: str) -> Iterator[tuple[str, str]]:
    # Keep original characters for exact offsets. Only use compact text for matching.
    # The native table parser delimits cells with pipes. Treat each as its own
    # scope so an amount or exception in another installment cannot complete it.
    for cell in text.split("|"):
        yield from _plain_windows(cell)


def _plain_windows(text: str) -> Iterator[tuple[str, str]]:
    # A PDF table often serializes the row index on a separate line after
    # the amount column header or the preceding row's numeric total.
    boundary = re.compile(r"(?:支付金额[（(]元[）)]|[0-9,]+\.\d{2,})[ \t]*\r?\n[ \t]*\d{1,2}[ \t]*\r?\n")
    edges = [0, *(m.end() for m in boundary.finditer(text)), len(text)]
    for left, right in zip(edges, edges[1:]):
        yield from _row_windows(text[left:right])


def _row_windows(text: str) -> Iterator[tuple[str, str]]:
    sentences = list(re.finditer(r"[^。！？!?；;]+[。！？!?；;]", text))
    for i, first in enumerate(sentences):
        for last in sentences[i:i + 2]:
            raw = text[first.start():last.end()].strip()
            if len(raw) > 540:
                break
            compact = re.sub(r"\s+", "", raw)
            if len(compact) < 4 or _EXCEPTION.search(compact):
                continue
            yield raw, compact


def passage_answer(question: str, topic: Topic, sources: list[dict]) -> dict | None:
    """Only release one unambiguous answer, never concatenate different versions."""
    if len({(c["document_id"], c["version_id"]) for c in sources}) != 1:
        return None
    matches: dict[tuple, dict] = {}
    for src in _merge(sources):
        for quote, text in _windows(src["quote"]):
            if not all(re.search(pattern, text) for pattern in topic.requires):
                continue
            if any(unit in question and unit not in text for unit in ("工作日", "自然日")):
                continue
            if "多少年" in question and not re.search(r"[零一二三四五六七八九十百\d]年", text):
                continue
            if "多少个月" in question and "月" not in text:
                continue
            if re.search(r"分期|首期|尾款|(?:第.{1,3}期)", text):
                continue
            if topic.name != "weekly" and re.search(r"第.{1,3}周", text):
                continue
            if topic.name == "conditions":
                if re.search(r"违约金|赔偿|罚款|押金|保证金|质保金|违约责任|滞纳金|未(?:经)?验收|未收到", text):
                    continue
                if not re.search(r"(?:验收合格|验收通过|收到.{0,10}发票|试用期满).{0,50}(?:支付|付款|付清)(?!条件|计划|期限)", text):
                    continue
                if "付清" in question and not re.search(r"付清|全款|全部价款|100[%％]", text):
                    continue
            if topic.name == "duration" and len(re.findall(r"服务期(?:限)?[：:为是]", text)) > 1:
                return None
            item = cite_verbatim(src, quote)
            if item:
                right = item["char_end"] - src["char_start"]
                following = re.sub(r"\s+", "", src["quote"][right:right + 100])
                if re.match(r"但|另有|另行|除非|除外|上述.{0,10}(?:作废|无效|变更)|"
                            r"(?:双方|甲乙双方|本条|本款|上述|如|若|法律|合同|本合同|以上|该约定)[^。！？；;]{0,24}"
                            r"(?:另有约定|不适用|除外|以.{1,20}为准)", following):
                    return None
                matches[(item["char_start"], item["char_end"])] = item
    # Suppress larger overlapping windows that only add unrelated clauses.
    minimal = [v for (a, b), v in matches.items()
               if not any(a <= i and j <= b and (a, b) != (i, j) for i, j in matches)]
    if len(minimal) != 1:
        return None
    item = minimal[0]
    return {
        "status": "answered", "evidence_status": "supported", "answer_type": "quoted_evidence",
        "answer_source": "rules", "needs_confirmation": False, "citations": [item],
        "answer": f"根据原文：{item['quote']} [{item['citation_id']}]",
    }
