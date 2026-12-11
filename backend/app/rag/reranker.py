"""对已召回的候选片段重排，保留原有元数据和召回分数。"""

from collections.abc import Sequence
from math import isfinite

from app.infrastructure.providers import Reranker
from app.rag.retriever import RetrievedChunk


def rerank(
    candidates: Sequence[RetrievedChunk],
    question: str,
    provider: Reranker,
    *,
    top_k: int,
    candidate_limit: int = 20,
) -> list[RetrievedChunk]:
    """重排候选列表的前段，同分保留原顺序，未打分候选顺序不变。"""
    shortlist = candidates[:candidate_limit]
    if len(shortlist) < 2:
        return list(candidates[:top_k])

    scores = provider.rank(question, [item.chunk.text for item in shortlist])
    if len(scores) != len(shortlist) or not all(isfinite(score) for score in scores):
        raise ValueError("Reranker returned invalid scores")
    positions = sorted(range(len(shortlist)), key=scores.__getitem__, reverse=True)
    ranked = [shortlist[index] for index in positions[:top_k]]
    if top_k > len(shortlist):
        ranked.extend(candidates[len(shortlist):top_k])
    return ranked
