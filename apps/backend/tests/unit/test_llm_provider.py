"""OpenAI-compatible adapter tests with mocked HTTP (no network)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator

import httpx2
import pytest
from pydantic import BaseModel, Field, SecretStr

from app.services.llm.base import LLMMessage
from app.services.llm.credentials import ProviderCredentials
from app.services.llm.errors import (
    LLMAuthenticationError,
    LLMBudgetExceededError,
    LLMConfigurationError,
    LLMContextLengthError,
    LLMError,
    LLMOutputValidationError,
    LLMRateLimitError,
    LLMRefusalError,
    LLMTimeoutError,
    LLMUnavailableError,
)
from app.services.llm.openai_compatible import (
    OpenAICompatibleProvider,
    known_structured_mode,
    reset_structured_mode_cache,
)
from app.services.llm.usage import DailyTokenBudget, InMemoryUsageLedger

API_KEY = "gsk_test_secret_value_123"
BASE_URL = "https://llm.test/openai/v1"
PROMPT = "PROMPT-CANARY what drives revenue?"


class Answer(BaseModel):
    label: str = Field(max_length=20)
    score: int = Field(ge=0, le=10)
    note: str | None = None


def chat_body(
    content: str | None,
    *,
    finish_reason: str = "stop",
    usage: dict[str, int] | None = None,
    refusal: str | None = None,
) -> dict[str, object]:
    body: dict[str, object] = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content, "refusal": refusal},
                "finish_reason": finish_reason,
            }
        ],
    }
    if usage is not None:
        body["usage"] = {**usage, "total_tokens": sum(usage.values())}
    return body


VALID = json.dumps({"label": "ok", "score": 7, "note": None})
USAGE = {"prompt_tokens": 11, "completion_tokens": 4}


Responder = Callable[[httpx2.Request], httpx2.Response]


class Recorder:
    def __init__(self, responses: list[httpx2.Response | Exception]) -> None:
        self._responses = list(responses)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def body(self, index: int) -> dict[str, object]:
        return json.loads(self.requests[index].content)


def ok(content: str | None = VALID, **kwargs: object) -> httpx2.Response:
    kwargs.setdefault("usage", USAGE)
    return httpx2.Response(200, json=chat_body(content, **kwargs))  # type: ignore[arg-type]


def error(status: int, message: str = "error", code: str | None = None, **extra: object):
    headers = extra.pop("headers", None)
    payload: dict[str, object] = {"message": message, "type": "invalid_request_error"}
    if code:
        payload["code"] = code
    payload.update(extra)
    return httpx2.Response(status, json={"error": payload}, headers=headers)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _reset_cache() -> Iterator[None]:
    reset_structured_mode_cache()
    yield
    reset_structured_mode_cache()


class Harness:
    def __init__(self, responses: list[httpx2.Response | Exception], **kwargs: object) -> None:
        self.recorder = Recorder(responses)
        self.sleeps: list[float] = []
        self.provider = OpenAICompatibleProvider(
            name="groq",
            model="test-model",
            base_url=BASE_URL,
            credentials=ProviderCredentials(api_key=SecretStr(API_KEY)),
            http_client=httpx2.Client(transport=httpx2.MockTransport(self.recorder)),
            sleep=self.sleeps.append,
            rng=lambda: 0.5,
            **kwargs,  # type: ignore[arg-type]
        )

    def run(self, timeout_s: float = 30.0):
        return self.provider.generate_structured(
            [LLMMessage(role="system", content="sys"), LLMMessage(role="user", content=PROMPT)],
            Answer,
            purpose="test",
            timeout_s=timeout_s,
        )


def test_success_sends_strict_json_schema_and_settings() -> None:
    h = Harness([ok()], temperature=0.0, max_output_tokens=321)
    result = h.run()

    assert result.value == Answer(label="ok", score=7)
    assert result.attempts == 1 and result.requests == 1
    assert result.structured_mode == "json_schema"
    assert result.usage.prompt_tokens == 11 and result.usage.completion_tokens == 4
    assert not result.usage.estimated

    request = h.recorder.requests[0]
    assert str(request.url) == f"{BASE_URL}/chat/completions"
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    body = h.recorder.body(0)
    assert body["model"] == "test-model"
    assert body["temperature"] == 0.0
    assert body["max_completion_tokens"] == 321
    fmt = body["response_format"]
    assert fmt["type"] == "json_schema"
    assert fmt["json_schema"]["strict"] is True
    schema = fmt["json_schema"]["schema"]
    assert schema["required"] == ["label", "score", "note"]
    assert schema["additionalProperties"] is False


def test_invalid_output_gets_one_repair_with_problems() -> None:
    bad = json.dumps({"label": "x" * 50, "score": 99})
    h = Harness([ok(bad), ok()])
    result = h.run()

    assert result.attempts == 2 and result.requests == 2
    assert result.usage.prompt_tokens == 22
    repair = h.recorder.body(1)["messages"]
    assert repair[-2] == {"role": "assistant", "content": bad}
    assert repair[-1]["role"] == "user"
    assert "label" in repair[-1]["content"] and "score" in repair[-1]["content"]


def test_second_invalid_output_raises_validation_error() -> None:
    h = Harness([ok("not json"), ok('{"label": 1}')])
    with pytest.raises(LLMOutputValidationError):
        h.run()
    assert len(h.recorder.requests) == 2


def test_provider_schema_validation_400_is_repaired() -> None:
    h = Harness(
        [
            error(
                400,
                "Generated JSON does not match the expected schema. Please adjust your prompt.",
                code="json_validate_failed",
                failed_generation='{"label": "x"}',
            ),
            ok(),
        ]
    )
    result = h.run()
    assert result.attempts == 2
    messages = h.recorder.body(1)["messages"]
    assert messages[-2] == {"role": "assistant", "content": '{"label": "x"}'}


def test_truncated_output_is_repaired() -> None:
    h = Harness([ok('{"label": "o', finish_reason="length"), ok()])
    assert h.run().attempts == 2


def test_rate_limit_retries_honouring_retry_after() -> None:
    h = Harness([error(429, headers={"retry-after": "2"}), ok()])
    result = h.run()
    assert h.sleeps == [2.0]
    assert result.requests == 2


def test_retry_after_is_capped() -> None:
    h = Harness([error(429, headers={"retry-after": "120"}), ok()])
    h.run()
    assert h.sleeps == [10.0]


def test_rate_limit_exhausted_raises_with_retry_after() -> None:
    h = Harness([error(429, headers={"retry-after": "1"})] * 3, max_retries=2)
    with pytest.raises(LLMRateLimitError) as info:
        h.run()
    assert info.value.retry_after == 1.0
    assert len(h.recorder.requests) == 3


@pytest.mark.parametrize("status", [498, 500, 502, 503, 504])
def test_server_errors_retry_with_backoff_then_fail(status: int) -> None:
    h = Harness([error(status)] * 3, max_retries=2)
    with pytest.raises(LLMUnavailableError):
        h.run()
    assert len(h.recorder.requests) == 3
    assert h.sleeps == [0.25, 0.5]  # full jitter with rng=0.5: 0.5*0.5, 1.0*0.5


def test_timeout_retries_then_raises_timeout() -> None:
    h = Harness([httpx2.ReadTimeout("slow")] * 2, max_retries=1)
    with pytest.raises(LLMTimeoutError):
        h.run()
    assert len(h.recorder.requests) == 2


def test_connection_error_raises_unavailable() -> None:
    h = Harness([httpx2.ConnectError("down")], max_retries=0)
    with pytest.raises(LLMUnavailableError):
        h.run()


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, LLMAuthenticationError), (403, LLMAuthenticationError), (404, LLMConfigurationError)],
)
def test_non_retryable_status_is_not_retried(status: int, expected: type[LLMError]) -> None:
    h = Harness([error(status)])
    with pytest.raises(expected):
        h.run()
    assert len(h.recorder.requests) == 1 and h.sleeps == []


@pytest.mark.parametrize(
    "response",
    [
        error(400, "Please reduce the length of the messages.", code="context_length_exceeded"),
        error(413, "Request Entity Too Large"),
    ],
)
def test_context_length_errors(response: httpx2.Response) -> None:
    h = Harness([response])
    with pytest.raises(LLMContextLengthError):
        h.run()


def test_other_bad_request_is_generic_error() -> None:
    h = Harness([error(400, "temperature must be <= 2")])
    with pytest.raises(LLMError) as info:
        h.run()
    assert type(info.value) is LLMError
    assert "temperature" not in str(info.value)


def test_auto_mode_falls_back_to_json_object_and_caches() -> None:
    unsupported = error(400, "response_format `json_schema` is not supported with this model")
    h = Harness([unsupported, ok()])
    result = h.run()

    assert result.structured_mode == "json_object"
    second = h.recorder.body(1)
    assert second["response_format"] == {"type": "json_object"}
    assert second["messages"][0]["role"] == "system"
    assert "JSON Schema" in second["messages"][0]["content"]
    assert known_structured_mode("groq", BASE_URL, "test-model") == "json_object"

    # A new provider instance (next turn) starts in json_object directly.
    h2 = Harness([ok()])
    assert h2.provider.capabilities.structured_output == "json_object"
    h2.run()
    assert h2.recorder.body(0)["response_format"] == {"type": "json_object"}


def test_explicit_json_schema_mode_does_not_fall_back() -> None:
    unsupported = error(400, "response_format json_schema is not supported for this model")
    h = Harness([unsupported], structured_mode="json_schema")
    with pytest.raises(LLMConfigurationError):
        h.run()
    assert known_structured_mode("groq", BASE_URL, "test-model") is None


def test_json_object_mode_setting() -> None:
    h = Harness([ok()], structured_mode="json_object")
    result = h.run()
    assert result.structured_mode == "json_object"
    assert h.recorder.body(0)["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize(
    "response",
    [ok(None, refusal="I can't help with that."), ok(VALID, finish_reason="content_filter")],
)
def test_refusals(response: httpx2.Response) -> None:
    h = Harness([response])
    with pytest.raises(LLMRefusalError):
        h.run()


def test_missing_usage_is_estimated() -> None:
    h = Harness([httpx2.Response(200, json=chat_body(VALID))])
    result = h.run()
    assert result.usage.estimated
    assert result.usage.prompt_tokens > 0 and result.usage.completion_tokens > 0


def test_expired_deadline_sends_nothing() -> None:
    h = Harness([ok()])
    with pytest.raises(LLMTimeoutError):
        h.run(timeout_s=0)
    assert h.recorder.requests == []


def test_retry_that_would_pass_the_deadline_is_not_attempted() -> None:
    h = Harness([error(503, headers={"retry-after": "5"}), ok()])
    with pytest.raises(LLMUnavailableError):
        h.run(timeout_s=3)
    assert h.sleeps == [] and len(h.recorder.requests) == 1


def test_budget_blocks_requests_and_records_usage() -> None:
    ledger = InMemoryUsageLedger()
    budget = DailyTokenBudget(limit=20, ledger=ledger)
    h = Harness([ok(), ok()], budget=budget)
    h.run()  # 15 tokens recorded, still under 20
    h.run()  # 30 tokens recorded
    with pytest.raises(LLMBudgetExceededError) as info:
        h.run()
    assert info.value.retry_after is not None and info.value.retry_after > 0
    assert len(h.recorder.requests) == 2


def test_logs_never_contain_prompt_output_or_key(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    leaked_message = f"bad key {API_KEY} for prompt {PROMPT}"
    h = Harness([ok('{"label": "OUTPUT-CANARY"}'), error(500, leaked_message), ok()])
    h.run()
    text = caplog.text
    assert "llm call ok" in text
    for secret in (API_KEY, "PROMPT-CANARY", "OUTPUT-CANARY"):
        assert secret not in text


def test_error_messages_are_user_safe() -> None:
    h = Harness([error(401, f"Invalid API Key {API_KEY}")])
    with pytest.raises(LLMAuthenticationError) as info:
        h.run()
    assert API_KEY not in str(info.value)
    assert info.value.__cause__ is None


def test_empty_model_is_rejected() -> None:
    with pytest.raises(LLMConfigurationError):
        OpenAICompatibleProvider(
            name="groq",
            model=" ",
            base_url=BASE_URL,
            credentials=ProviderCredentials(api_key=SecretStr(API_KEY)),
        )
