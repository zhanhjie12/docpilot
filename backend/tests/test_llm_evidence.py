"""Model transport errors and extractive answers remain bounded and replayable."""

from __future__ import annotations

import json

import httpx
import pytest

from app.core.config import Settings
from app.infrastructure.llm.client import LLMProviderError, OpenAICompatibleLLMProvider


def _settings(wire_api: str = "chat_completions") -> Settings:
    return Settings(
        _env_file=None, llm_wire_api=wire_api,
        llm_provider="openai_compatible", llm_api_key="test-only",
        llm_base_url="https://relay.example/v1", llm_model="test-model",
    )


def test_relay_adapter_reads_json_content_without_logging_secret():
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer test-only"
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"spans":[]}'}}]})

    client = httpx.Client(transport=httpx.MockTransport(handle), base_url="https://relay.example/v1/")
    provider = OpenAICompatibleLLMProvider(_settings(), client=client)
    assert provider.generate("问题", response_schema={}) == '{"spans":[]}'
    client.close()


def test_responses_adapter_extracts_assistant_output_without_request_storage():
    """验证 Responses 路径和消息结构，推理项不进入证据解析。"""
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/responses"
        assert request.headers["authorization"] == "Bearer test-only"
        body = json.loads(request.content)
        assert body["store"] is False and body["stream"] is False
        assert body["input"] == "问题" and "spans" in body["instructions"]
        return httpx.Response(200, json={"status": "completed", "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": '{"spans":[]}'},
            ]},
        ]})

    with httpx.Client(transport=httpx.MockTransport(handle), base_url="https://relay.example/v1/") as client:
        provider = OpenAICompatibleLLMProvider(_settings("responses"), client=client)
        assert provider.generate("问题", response_schema={"properties": {"spans": {}}}) == '{"spans":[]}'


def test_responses_adapter_rejects_incomplete_text_even_when_it_looks_valid():
    """上游返回 incomplete 时，不能将已有文本当成完成的模型建议。"""
    payload = {"status": "incomplete", "output": [
        {"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": '{"spans":[]}'},
        ]},
    ]}
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    with httpx.Client(transport=transport, base_url="https://relay.example/v1/") as client:
        provider = OpenAICompatibleLLMProvider(_settings("responses"), client=client)
        with pytest.raises(LLMProviderError, match="LLM_INVALID_RESPONSE"):
            provider.generate("问题", response_schema={})


def test_relay_adapter_sanitizes_bad_upstream_status():

    client = httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(401, text="secret-upstream")),
        base_url="https://relay.example/v1/",
    )
    provider = OpenAICompatibleLLMProvider(_settings(), client=client)
    try:
        provider.generate("问题", response_schema={})
        assert False, "expected sanitized upstream failure"
    except LLMProviderError as exc:
        assert str(exc) == "LLM_AUTH_FAILED"
        assert "secret-upstream" not in str(exc)
    finally:
        client.close()
