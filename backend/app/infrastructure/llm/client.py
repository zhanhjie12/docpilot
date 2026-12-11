"""Bounded OpenAI-compatible JSON generation behind the application port."""

from __future__ import annotations

import json
from typing import Any

import httpx

from app.core.config import Settings
from app.infrastructure.providers import LLMProvider


EVIDENCE_INSTRUCTIONS = "仅使用提供的证据。只返回符合要求的 JSON；无证据时返回空列表。"


def _responses_text(payload: dict[str, Any]) -> str:
    """提取已完成的助手文本，跳过推理项、工具结果和拒答。"""
    if payload.get("status") not in (None, "completed") or payload.get("error") is not None:
        raise ValueError("Responses request did not complete")
    return "".join(
        part["text"]
        for item in payload["output"]
        if item["type"] == "message" and item["role"] == "assistant"
        for part in item["content"]
        if part["type"] == "output_text"
    )


class LLMProviderError(RuntimeError):
    """A sanitized error safe to record in a workflow event."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class MockLLMProvider:
    """Offline deterministic provider used in tests and local development."""

    provider_name = "mock"

    def generate(self, prompt: str, *, response_schema: dict) -> str:
        return json.dumps({"candidates": [], "spans": []}, ensure_ascii=False)


class OpenAICompatibleLLMProvider:
    """Call a configured relay without logging prompts, document text or keys."""

    provider_name = "openai_compatible"

    def __init__(self, settings: Settings, *, client: httpx.Client | None = None) -> None:
        self.model = settings.llm_model
        self.wire_api = settings.llm_wire_api
        self._api_key = settings.llm_api_key
        self._owns_client = client is None
        self.client = client or httpx.Client(
            base_url=settings.llm_base_url.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            timeout=httpx.Timeout(settings.llm_timeout_seconds),
        )

    def generate(self, prompt: str, *, response_schema: dict) -> str:
        """Return JSON text after checking transport and response envelope."""

        if self.wire_api == "responses":
            # 兼容只支持普通文本的中转站，仍由应用层验证输出 Schema。
            instructions = EVIDENCE_INSTRUCTIONS
            if response_schema:
                instructions += "\n输出结构：" + json.dumps(response_schema, ensure_ascii=False)
            path = "responses"
            request_body = {
                "model": self.model,
                "instructions": instructions,
                "input": prompt,
                "store": False,
                "stream": False,
            }
        else:
            path = "chat/completions"
            request_body = {
                "model": self.model,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": EVIDENCE_INSTRUCTIONS},
                    {"role": "user", "content": prompt},
                ],
            }
        try:
            response = self.client.post(
                path,
                headers={"Authorization": f"Bearer {self._api_key}"},
                json=request_body,
            )
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            raise LLMProviderError("LLM_TIMEOUT") from exc
        except httpx.HTTPStatusError as exc:
            code = "LLM_AUTH_FAILED" if exc.response.status_code in {401, 403} else (
                "LLM_RATE_LIMITED" if exc.response.status_code == 429 else "LLM_UPSTREAM_UNAVAILABLE"
            )
            raise LLMProviderError(code) from exc
        except httpx.HTTPError as exc:
            raise LLMProviderError("LLM_UPSTREAM_UNAVAILABLE") from exc
        try:
            payload: Any = response.json()
            if not isinstance(payload, dict):
                raise ValueError("invalid response envelope")
            content = (
                _responses_text(payload)
                if self.wire_api == "responses"
                else payload["choices"][0]["message"]["content"]
            )
            if not isinstance(content, str) or not content.strip():
                raise ValueError("empty response")
            return content
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            raise LLMProviderError("LLM_INVALID_RESPONSE") from exc

    def close(self) -> None:
        if self._owns_client:
            self.client.close()


def create_llm_provider(settings: Settings) -> LLMProvider:
    """Select an offline mock or the validated OpenAI-compatible adapter."""

    if settings.llm_provider == "mock":
        return MockLLMProvider()
    if settings.llm_provider == "openai_compatible":
        return OpenAICompatibleLLMProvider(settings)
    raise ValueError("Unsupported LLM_PROVIDER")
