"""Render annotation copies using anchors verified during document analysis."""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from html import escape
from io import BytesIO
from pathlib import Path
import re
from typing import Any

from app.services.document_parser import decode_text_source


_PDF_DATA_COLOR = (0.43, 0.68, 0.94)
_DOCX_DATA_COLOR = "215A86"
_DOCX_BODY = re.compile(r"docx:body\[(\d+)\]")
_TEXT_LINES = re.compile(r"text:lines=(\d+)-(\d+)")


def _message(mark: dict[str, Any]) -> str:
    label = mark["label"] + (" · AI 建议" if mark.get("origin") == "llm" else "")
    return f"{label}\n{mark['note']}"


def _in_block(mark: dict[str, Any]) -> tuple[int, int]:
    citation, anchor = mark["citation"], mark["anchor"]
    return citation["char_start"] - anchor["block_start"], citation["char_end"] - anchor["block_start"]


def _pdf_copy(data: bytes, marks: list[dict[str, Any]]) -> tuple[bytes, int]:
    import pymupdf

    applied = 0
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        for mark in marks:
            box = mark["anchor"]["bbox"]
            page_number = mark["citation"]["page"]
            if not box or not 1 <= page_number <= len(pdf):
                continue
            page = pdf[page_number - 1]
            rect = pymupdf.Rect(box)
            if rect.is_empty or rect.is_infinite:
                continue
            if mark["kind"] == "gap":
                annotation = page.add_text_annot(rect.tl, _message(mark))
            else:
                quote = mark["citation"]["quote"]
                text = mark["anchor"]["block_text"]
                start, _ = _in_block(mark)
                occurrences = [match.start() for match in re.finditer(re.escape(quote), text)]
                clip = rect + (-1, -1, 1, 1)
                quads = page.search_for(quote, clip=clip, quads=True)
                if start not in occurrences or len(occurrences) != len(quads):
                    continue  # Multiple possible physical positions must not mark the wrong source.
                annotation = page.add_highlight_annot(quads[occurrences.index(start)])
                annotation.set_colors(stroke=_PDF_DATA_COLOR)
                annotation.set_info(content=_message(mark))
            annotation.update()
            applied += 1
        return (pdf.tobytes(garbage=3, deflate=True) if applied else data), applied


def _color_paragraph(paragraph: Any, targets: list[tuple[int, int, dict[str, Any]]]) -> list[dict[str, Any]]:
    from docx.oxml.ns import qn
    from docx.shared import RGBColor
    from docx.text.run import Run

    color = RGBColor.from_string(_DOCX_DATA_COLOR)
    runs = paragraph.runs
    if "".join(run.text for run in runs) != paragraph.text:
        return []  # Inline markup can change editor offsets independently of the parsed text.
    spans = []
    cursor = 0
    for run in runs:
        end = cursor + len(run.text)
        simple = all(child.tag in {qn("w:rPr"), qn("w:t")} for child in run._element)
        spans.append((cursor, end, run, simple))
        cursor = end
    usable = [
        (start, end, mark) for start, end, mark in targets
        if not any(left < end and start < right and not simple and not (start <= left and right <= end)
                   for left, right, _, simple in spans)
    ]
    for left, right, run, _ in spans:
        matched = [(max(left, start) - left, min(right, end) - left)
                   for start, end, _ in usable if left < end and start < right]
        if not matched:
            continue
        text = run.text
        cuts = sorted({0, len(text), *(position for start, end in matched for position in (start, end))})
        if len(cuts) == 2:
            run.font.color.rgb = color
            continue
        for start, end in zip(cuts, cuts[1:]):
            new = Run(deepcopy(run._element), paragraph)
            run._element.addprevious(new._element)
            new.text = text[start:end]
            if any(left <= start < right for left, right in matched):
                new.font.color.rgb = color
        run._element.getparent().remove(run._element)
    return [mark for _, _, mark in usable]


def _docx_copy(data: bytes, marks: list[dict[str, Any]], *, research: bool) -> tuple[bytes, int]:
    from docx import Document
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(BytesIO(data))
    body = list(doc.element.body.iterchildren())
    targets: dict[Any, list[tuple[int, int, dict[str, Any]]]] = defaultdict(list)
    comments: dict[Any, list[str]] = defaultdict(list)
    for mark in marks:
        match = _DOCX_BODY.fullmatch(mark["anchor"]["source_ref"] or "")
        if not match or int(match.group(1)) >= len(body):
            continue
        node = body[int(match.group(1))]
        quote = mark["citation"]["quote"]
        if isinstance(node, CT_P):
            paragraph = Paragraph(node, doc)
            text = paragraph.text
            start, end = _in_block(mark)
            leading = len(text) - len(text.lstrip())
            positions = [(node, start + leading, end + leading)] if text.strip() == mark["anchor"]["block_text"] else []
        elif isinstance(node, CT_Tbl):
            table = Table(node, doc)
            paragraphs = {p._element: p.text for row in table.rows for cell in row.cells for p in cell.paragraphs}
            positions = [(element, match.start(), match.end()) for element, text in paragraphs.items()
                         for match in re.finditer(re.escape(quote), text)]
        else:
            continue
        if len(positions) != 1:
            continue
        element, start, end = positions[0]
        if Paragraph(element, doc).text[start:end] != quote:
            continue
        if mark["kind"] == "gap":
            comments[element].append(_message(mark))
        else:
            targets[element].append((start, end, mark))

    applied = 0
    for node in dict.fromkeys([*targets, *comments]):
        paragraph = Paragraph(node, doc)
        colored = _color_paragraph(paragraph, targets[node]) if node in targets else []
        gap_notes = comments.get(node, [])
        notes = [*gap_notes, *(_message(mark) for mark in colored if research or mark.get("origin") == "llm")]
        applied += len(colored)
        runs = paragraph.runs
        if notes and runs:
            doc.add_comment(runs, text="\n\n".join(notes), author="DocPilot", initials="DP")
            applied += len(gap_notes)
    if not applied:
        return data, 0
    output = BytesIO()
    doc.save(output)
    return output.getvalue(), applied


def _text_copy(data: bytes, filename: str, marks: list[dict[str, Any]], *, research: bool) -> tuple[bytes, int]:
    text = decode_text_source(data).replace("\r\n", "\n").replace("\r", "\n")
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))

    spans = []
    for mark in marks:
        match = _TEXT_LINES.fullmatch(mark["anchor"]["source_ref"] or "")
        if not match:
            continue
        first, last = map(int, match.groups())
        if not 1 <= first <= last <= len(lines):
            continue
        raw = text[offsets[first - 1]:offsets[last]]
        if raw.strip() != mark["anchor"]["block_text"]:
            continue
        base = offsets[first - 1] + len(raw) - len(raw.lstrip())
        start, end = _in_block(mark)
        if text[base + start:base + end] == mark["citation"]["quote"]:
            spans.append((base + start, base + end, mark))

    fragments = []
    cuts = sorted({0, len(text), *(pos for start, end, _ in spans for pos in (start, end))})
    for start, end in zip(cuts, cuts[1:]):
        content = escape(text[start:end])
        overlapping = [mark for left, right, mark in spans if left <= start < right]
        if overlapping:
            kind = "important" if any(mark["kind"] == "important" for mark in overlapping) else "gap"
            note = escape("\n".join(_message(mark) for mark in overlapping), quote=True)
            content = f'<mark class="{kind}" title="{note}">{content}</mark>'
        fragments.append(content)
    title = escape(filename)
    data_label = "实验数据" if research else "关键数据"
    html = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>{title} · 标注副本</title>
<style>body{{max-width:70rem;margin:2rem auto;padding:0 1rem;font:1rem/1.65 system-ui}}pre{{white-space:pre-wrap;overflow-wrap:anywhere}}
mark.important{{background:#dceafa;color:#214f78}}
mark.gap{{background:#fbeabb;color:#644305;text-decoration:underline}}</style>
<h1>{title}</h1><p>蓝色标记{data_label}，黄色提示论据待核查。悬停可查看说明。</p><pre>{''.join(fragments)}</pre></html>'''
    return html.encode("utf-8"), len(spans)


def annotated_copy(
    data: bytes, filename: str, annotations: list[dict[str, Any]], *, research: bool = False,
) -> tuple[bytes, str, str, int]:
    path = Path(filename)
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        encoded, count = _pdf_copy(data, annotations)
        mime = "application/pdf"
    elif suffix == ".docx":
        encoded, count = _docx_copy(data, annotations, research=research)
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    else:
        encoded, count = _text_copy(data, path.name, annotations, research=research)
        mime, suffix = "text/html", ".html"
    return encoded, f"{path.stem}-标注{suffix}", mime, count
