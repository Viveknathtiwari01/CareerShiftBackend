import httpx
import openai
from anthropic import Timeout as AnthropicTimeout

from app.core.anthropic_client import (
    OpenAIAsyncAdapter,
    OpenAISyncAdapter,
    _normalize_timeout,
    _translate_openai_error,
    long_request_timeout,
)


def test_normalize_timeout_returns_plain_float_for_anthropic_and_httpx_timeouts():
    assert _normalize_timeout(None) is None
    assert _normalize_timeout(45) == 45.0
    assert _normalize_timeout(long_request_timeout()) == 300.0
    assert _normalize_timeout(AnthropicTimeout(120.0, connect=10.0)) == 120.0
    assert _normalize_timeout(httpx.Timeout(90.0, connect=5.0)) == 90.0
    assert _normalize_timeout(AnthropicTimeout(None, connect=10.0)) == 300.0


def test_openai_adapters_accept_long_request_timeout(monkeypatch):
    captured = []

    class FakeOpenAI:
        def __init__(self, **kwargs):
            captured.append(kwargs)

    monkeypatch.setattr("app.core.anthropic_client.OpenAI", FakeOpenAI)
    monkeypatch.setattr("app.core.anthropic_client.AsyncOpenAI", FakeOpenAI)

    OpenAISyncAdapter(api_key="sk-test", timeout=long_request_timeout(), max_retries=2)
    OpenAIAsyncAdapter(api_key="sk-test", timeout=long_request_timeout(), max_retries=2)

    assert len(captured) == 2
    for kwargs in captured:
        assert type(kwargs["timeout"]) is float
        assert kwargs["timeout"] == 300.0
        assert kwargs["max_retries"] == 2


def test_translate_openai_rate_limit_distinguishes_quota_from_rpm():
    req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    resp = httpx.Response(429, request=req)

    rpm_err = openai.RateLimitError(
        "Rate limit reached for gpt-4o-mini",
        response=resp,
        body={"error": {"message": "Rate limit reached", "code": "rate_limit_exceeded"}},
    )
    translated_rpm = _translate_openai_error(rpm_err)
    assert "credit balance" not in str(translated_rpm).lower()

    quota_err = openai.RateLimitError(
        "You exceeded your current quota, please check your plan and billing details.",
        response=resp,
        body={"error": {"message": "You exceeded your current quota", "code": "insufficient_quota"}},
    )
    translated_quota = _translate_openai_error(quota_err)
    assert "credit balance" in str(translated_quota).lower()

