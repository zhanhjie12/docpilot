"""Citation construction and evidence coverage checks."""

from __future__ import annotations

import re

from app.domain.schemas import Citation
from app.infrastructure.database import SQLiteDatabase, json_loads
from app.rag.chunker import Chunk


def citation_from_chunk(chunk: Chunk, *, section: str | None = None) -> Citation:
    return Citation(citation_id=f"cite_{chunk.chunk_id}", document_id=chunk.document_id, version_id=chunk.version_id, page=chunk.page, section=section, quote=chunk.text, char_start=chunk.char_start, char_end=chunk.char_end)


def citation_from_page(
    source: dict, page_number: int, quote: str, *, complete_clause: bool = False,
) -> Citation | None:
    """在指定版本的单页中唯一定位摘录，并再次与全文坐标核对。"""

    pages = (json_loads(source.get("parsed_content"), {}) or {}).get("pages", [])
    cursor = 0
    for page in pages:
        page_text = page.get("text") or ""
        if page.get("page") == page_number:
            start = page_text.find(quote)
            if not quote or start < 0 or page_text.find(quote, start + 1) >= 0:
                return None
            if complete_clause:
                # 用摘录定位，由服务端补全前后条款，保留否定、条件和例外。
                boundaries = [0, *(match.end() for match in re.finditer(r"[。！？；;]|\n\n|\.(?=\s|$)", page_text)), len(page_text)]
                start_bound = max(offset for offset in boundaries if offset <= start)
                end_bound = min(offset for offset in boundaries if offset >= start + len(quote))
                clause = page_text[start_bound:end_bound]
                start = start_bound + len(clause) - len(clause.lstrip())
                if page.get("text_source") == "ocr" and clause.strip() != quote:
                    # OCR 文字只按人工确认过的完整条款放行。
                    return None
                quote = clause.strip()
                if not quote or len(quote) > 1800:
                    return None
            start += cursor
            end = start + len(quote)
            if (source.get("extracted_text") or "")[start:end] != quote:
                return None
            version_id = source["version_id"]
            return Citation(
                citation_id=f"cite_source_{version_id}_{start}_{end}",
                document_id=source["document_id"], version_id=version_id, page=page_number,
                section=page.get("section"), quote=quote, char_start=start, char_end=end,
            )
        cursor += len(page_text) + 2
    return None


def replay_chunk_citations(
    db: SQLiteDatabase,
    chunks: list[Chunk],
    owner_id: str | None,
    *,
    explicit_versions: tuple[str, ...] = (),
) -> list[dict]:
    """候选必须属于当前用户，并与同版本已解析原文的字符区间一致。"""
    versions = list(dict.fromkeys(chunk.version_id for chunk in chunks))
    if not versions:
        return []
    placeholders = ",".join("?" for _ in versions)
    rows = db.all(
        "SELECT v.version_id,v.document_id,v.extracted_text,v.parsed_content,d.latest_version_id "
        "FROM document_versions v JOIN documents d ON d.document_id=v.document_id "
        f"WHERE d.owner_id IS ? AND v.version_id IN ({placeholders})",
        (owner_id, *versions),
    )
    sources = {
        (row["document_id"], row["version_id"]): row["extracted_text"]
        for row in rows
        if row["version_id"] == row["latest_version_id"] or row["version_id"] in explicit_versions
    }
    ocr_pages = {
        (row["version_id"], page["page"])
        for row in rows
        for page in (json_loads(row["parsed_content"], {}) or {}).get("pages", [])
        if page.get("text_source") == "ocr"
    }
    citations = []
    for chunk in chunks:
        if (chunk.version_id, chunk.page) in ocr_pages:
            continue
        text = sources.get((chunk.document_id, chunk.version_id))
        start, end = chunk.char_start, chunk.char_end
        if text and 0 <= start < end <= len(text) and text[start:end] == chunk.text:
            citations.append(citation_from_chunk(chunk, section=chunk.section_path).model_dump())
    return citations


def evidence_covers(answer: str, citations: list[Citation]) -> bool:
    if not answer.strip() or not citations:
        return False
    corpus = " ".join(citation.quote for citation in citations).lower()
    return all(token.lower() in corpus for token in answer.split() if len(token) > 2)
