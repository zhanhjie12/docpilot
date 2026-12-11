"""Shared validation for outputs that select verbatim evidence."""

from __future__ import annotations

import re
from typing import TypeVar

from pydantic import BaseModel, ConfigDict, Field


class ModelSpan(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    citation_id: str = Field(min_length=1, max_length=200)
    quote: str = Field(min_length=1, max_length=2800)


ModelResult = TypeVar("ModelResult", bound=BaseModel)


def parse_model_result(output: str, schema: type[ModelResult]) -> ModelResult:
    text = output.strip()
    fence = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", text, flags=re.I | re.S)
    return schema.model_validate_json(fence[1] if fence else text)


def cite_verbatim(source: dict, quote: str) -> dict | None:
    """Find an unambiguous substring and derive its offsets from the supplied source."""
    text = source["quote"]
    at = text.find(quote)
    if not quote or at < 0 or text.find(quote, at + 1) >= 0:
        return None
    if text == quote:
        return source
    start = source["char_start"]
    if start is None or source["char_end"] != start + len(text):
        return None
    left, right = start + at, start + at + len(quote)
    return {**source, "quote": quote, "char_start": left, "char_end": right,
            "citation_id": f"cite_source_{source['version_id']}_{left}_{right}"}
