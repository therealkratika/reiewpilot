from types import SimpleNamespace

import pytest
from openai import (
    APIConnectionError,
    APITimeoutError,
    AuthenticationError,
    InternalServerError,
    RateLimitError,
)

from app import reviewer
from app.reviewer import OpenAIQuotaError, OpenAIRequestError, analyze_diff
from app.schemas import ReviewAnalysis, gemini_response_schema


DIFF = "diff --git a/a.js b/a.js\n+++ b/a.js\n+const value = 1;\n"
FINDING = {
    "category": "bug",
    "severity": "high",
    "title": "Handle an absent value",
    "description": "The new access can fail when the value is absent.",
    "evidence": "The added line reads the value without a guard.",
    "suggested_fix": "Check the value before reading its property.",
    "file_path": "a.js",
    "line_start": 1,
    "line_end": 1,
    "confidence": 0.9,
}


def _mock_openai(monkeypatch, responses):
    captured = {"calls": []}

    class FakeResponses:
        def parse(self, **kwargs):
            captured["calls"].append(kwargs)
            response = responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return SimpleNamespace(output_parsed=response)

    class FakeOpenAI:
        def __init__(self, **kwargs):
            captured["client_options"] = kwargs
            self.responses = FakeResponses()

    monkeypatch.setattr(reviewer, "OpenAI", FakeOpenAI)
    return captured


def _api_error(error_type, status, *, body=None, headers=None):
    error = BaseException.__new__(error_type)
    Exception.__init__(error, "safe test provider error")
    error.response = SimpleNamespace(headers=headers or {})
    error.status_code = status
    error.body = body
    error.code = body.get("code") if isinstance(body, dict) else None
    error.type = body.get("type") if isinstance(body, dict) else None
    return error


def _connection_error(error_type):
    error = BaseException.__new__(error_type)
    Exception.__init__(error, "safe test connection error")
    return error


def test_gemini_response_schema_removes_nested_unsupported_fields():
    schema = gemini_response_schema(ReviewAnalysis)

    assert "additionalProperties" not in schema
    assert "additional_properties" not in schema
    assert schema["properties"]["findings"]["items"]["$ref"] == "#/$defs/Finding"


def test_openai_review_uses_structured_existing_schema_and_default_model(monkeypatch, caplog):
    captured = _mock_openai(
        monkeypatch,
        [{"summary": "One concrete issue.", "findings": [FINDING]}],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    caplog.set_level("INFO", logger="reviewpilot.reviewer")

    result = analyze_diff(DIFF)

    assert isinstance(result, ReviewAnalysis)
    assert result.summary == "One concrete issue."
    assert result.findings[0].model_dump() == FINDING
    assert captured["client_options"] == {
        "api_key": "test-openai-key",
        "timeout": reviewer.REQUEST_TIMEOUT_SECONDS,
        "max_retries": 0,
    }
    request = captured["calls"][0]
    assert request["model"] == "gpt-4.1-mini"
    assert request["text_format"] is ReviewAnalysis
    assert request["input"][0]["role"] == "system"
    assert DIFF in request["input"][1]["content"]
    assert "Starting OpenAI review request." in caplog.text
    assert "OpenAI review request completed." in caplog.text
    assert "test-openai-key" not in caplog.text
    assert DIFF not in caplog.text


def test_openai_review_uses_configured_model(monkeypatch):
    captured = _mock_openai(monkeypatch, [{"summary": "No findings.", "findings": []}])
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_MODEL", "custom-review-model")

    analyze_diff(DIFF)

    assert captured["calls"][0]["model"] == "custom-review-model"


def test_openai_review_requires_api_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(RuntimeError, match="OPENAI_API_KEY is not configured"):
        analyze_diff(DIFF)


def test_invalid_openai_api_key_is_not_retried(monkeypatch):
    captured = _mock_openai(
        monkeypatch,
        [_api_error(AuthenticationError, 401, body={"code": "invalid_api_key"})],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "invalid-test-key")
    delays = []
    monkeypatch.setattr(reviewer.time, "sleep", delays.append)

    with pytest.raises(OpenAIRequestError) as error:
        analyze_diff(DIFF)

    assert error.value.status_code == 401
    assert not error.value.retryable
    assert len(captured["calls"]) == 1
    assert delays == []


@pytest.mark.parametrize(("retry_after", "expected_delay"), [("4", 4.0), ("3600", 30.0)])
def test_rate_limit_respects_retry_after_with_a_bounded_delay(
    monkeypatch, retry_after, expected_delay
):
    captured = _mock_openai(
        monkeypatch,
        [
            _api_error(
                RateLimitError,
                429,
                body={"code": "rate_limit_exceeded", "type": "requests"},
                headers={"retry-after": retry_after},
            ),
            {"summary": "Recovered.", "findings": []},
        ],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    delays = []
    monkeypatch.setattr(reviewer.time, "sleep", delays.append)

    result = analyze_diff(DIFF)

    assert result.summary == "Recovered."
    assert len(captured["calls"]) == 2
    assert delays == [expected_delay]


def test_quota_exhaustion_is_not_retried(monkeypatch):
    captured = _mock_openai(
        monkeypatch,
        [
            _api_error(
                RateLimitError,
                429,
                body={"code": "insufficient_quota", "type": "insufficient_quota"},
            )
        ],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    delays = []
    monkeypatch.setattr(reviewer.time, "sleep", delays.append)

    with pytest.raises(OpenAIQuotaError, match="account quota is exhausted"):
        analyze_diff(DIFF)

    assert len(captured["calls"]) == 1
    assert delays == []


def test_temporary_server_error_is_retried(monkeypatch):
    captured = _mock_openai(
        monkeypatch,
        [
            _api_error(InternalServerError, 503),
            {"summary": "Recovered.", "findings": []},
        ],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    delays = []
    monkeypatch.setattr(reviewer.time, "sleep", delays.append)

    result = analyze_diff(DIFF)

    assert result.summary == "Recovered."
    assert len(captured["calls"]) == 2
    assert delays == [reviewer.BASE_BACKOFF_SECONDS]


@pytest.mark.parametrize("error_type", [APITimeoutError, APIConnectionError])
def test_timeout_and_network_errors_are_retried(monkeypatch, error_type):
    error = _connection_error(error_type)
    captured = _mock_openai(
        monkeypatch,
        [error, {"summary": "Recovered.", "findings": []}],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    delays = []
    monkeypatch.setattr(reviewer.time, "sleep", delays.append)

    result = analyze_diff(DIFF)

    assert result.summary == "Recovered."
    assert len(captured["calls"]) == 2
    assert delays == [reviewer.BASE_BACKOFF_SECONDS]


def test_invalid_structured_response_fails_without_fake_result(monkeypatch):
    _mock_openai(
        monkeypatch,
        [{"summary": "Invalid.", "findings": [{"title": "missing required fields"}]}],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    with pytest.raises(RuntimeError, match="invalid structured review"):
        analyze_diff(DIFF)


def test_missing_structured_response_fails(monkeypatch):
    _mock_openai(monkeypatch, [None])
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    with pytest.raises(RuntimeError, match="did not return a structured review"):
        analyze_diff(DIFF)
