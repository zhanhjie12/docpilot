"""在同一版本内补取相邻条款和被引用的编号标题。"""

from __future__ import annotations

import re

from .chunker import Chunk


_LABEL = r"(?:第[ \t]*[一二三四五六七八九十百零〇两0-9]+[ \t]*条|附件[ \t]*[一二三四五六七八九十百零〇两0-9]+|[0-9]+(?:\.[0-9]+)+[ \t]*条?)"
_HEADING = re.compile(rf"^[ \t]*(?P<label>{_LABEL})(?=$|[ \t:：、.])", re.M)
_REFERENCE = re.compile(rf"(?:详见|参见|按照|依据|依照|根据|见|按)[ \t]*(?P<label>{_LABEL})")
_MAX_EXTRA_CONTEXT = 12


def _label(value: str) -> str:
    """统一编号里的空格，保留文件所写的条款编号。"""

    return re.sub(r"\s+", "", value)


def expand_review_context(
    chunks: list[Chunk], anchors: list[Chunk], supplements: list[tuple[int, str]],
) -> tuple[list[Chunk], list[str]]:
    """优先补取唯一的引用目标，再补取同一章节的相邻分块。"""

    context: dict[str, Chunk] = {}
    indexes = {chunk.chunk_id: index for index, chunk in enumerate(chunks)}
    known = {chunk.chunk_id for chunk in anchors}
    headings: dict[str, dict[int, Chunk | None]] = {}
    for chunk in chunks:
        for match in _HEADING.finditer(chunk.text):
            hits = headings.setdefault(_label(match["label"]), {})
            hits.setdefault(chunk.char_start + match.start("label"), chunk)

    for start, quote in supplements:
        for match in _HEADING.finditer(quote):
            positions = headings.setdefault(_label(match["label"]), {})
            positions.setdefault(start + match.start("label"), None)
    sources = [chunk.text for chunk in anchors] + [quote for _, quote in supplements]
    references = dict.fromkeys(_label(match["label"]) for text in sources for match in _REFERENCE.finditer(text))
    unresolved: list[str] = []
    for label in references:
        targets = headings.get(label, {})
        # 同一编号指向不同位置时，需要用户确认适用的是哪一处。
        if len(targets) != 1:
            unresolved.append(label)
            continue
        target = next(iter(targets.values()))
        if target is None or target.chunk_id in known:
            continue
        if target.chunk_id not in context and len(context) >= _MAX_EXTRA_CONTEXT:
            unresolved.append(label)
            continue
        context[target.chunk_id] = target

    for anchor in anchors:
        index = indexes.get(anchor.chunk_id)
        if index is None:
            continue
        for neighbor in (index - 1, index + 1):
            if (
                0 <= neighbor < len(chunks)
                and anchor.section_path
                and chunks[neighbor].section_path == anchor.section_path
            ):
                chunk = chunks[neighbor]
                context.setdefault(chunk.chunk_id, chunk)

    # 已经召回的锚点不占上下文名额，限制补取量避免膨胀上下文。
    extra = [chunk for chunk_id, chunk in context.items() if chunk_id not in known]
    return extra[:_MAX_EXTRA_CONTEXT], unresolved
