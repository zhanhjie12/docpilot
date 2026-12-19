"""Adapt the evidence graph to version-pinned assistant runs and DAG search steps."""
from dataclasses import replace

from app.agents.qa import run_question


class _Meter:
    def __init__(self, provider):
        self.provider = provider
        self.provider_name = provider.provider_name
        self.rounds = self.tokens = 0

    def generate(self, prompt, *, response_schema):
        self.rounds += 1
        if hasattr(self.provider, "generate_with_usage"):
            text, tokens = self.provider.generate_with_usage(prompt, response_schema=response_schema)
            self.tokens += tokens
            return text
        return self.provider.generate(prompt, response_schema=response_schema)


def evidence_run(ctx, question, numbers, *, lexical=False):
    """Resolve one-based UI positions server-side. Never publish candidate-only citations."""
    if not numbers or not set(numbers) <= set(range(1, len(ctx.sources)+1)):
        raise ValueError("文档范围无效")
    allowed = {ctx.sources[n-1]["version_id"]: n-1 for n in numbers}
    base = ctx.scopes[numbers[0]-1]
    meter = _Meter(ctx.model)
    scope = replace(base, documents=(), versions=tuple(allowed), model=meter,
                    embedding=None if lexical else base.embedding, session_id=None)
    result = run_question(scope, question)
    answered = bool(result.get("answer") and result["status"] == "answered")
    refs = []
    for c in result["citations"]:
        index = allowed.get(c["version_id"])
        if index is None:
            raise ValueError("引文超出文档范围")
        source = ctx.sources[index]
        left, right = c["char_start"], c["char_end"]
        if (source["document_id"] != c["document_id"]
                or not 0 <= left < right <= len(source["extracted_text"])
                or source["extracted_text"][left:right] != c["quote"]):
            raise ValueError("引文无法回放")
        refs.append({"document": index, "label": "原文回答" if answered else "候选原文（待核对）",
                     "citation": c})
    supported = answered and bool(refs)
    return {"supported": supported, "evidence": refs if supported else [],
            "candidates": [] if supported else refs, "reason": result.get("reason") or "",
            "model_status": result.get("model_status"), "trace": result["agent_trace"],
            "rounds": meter.rounds, "tokens": meter.tokens,
            "conflict": result.get("reason_code") == "ambiguous_terms"}
