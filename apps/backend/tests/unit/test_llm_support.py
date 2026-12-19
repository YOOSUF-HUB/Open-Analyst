"""Structured-output helpers, resilience, usage, credentials, factory and fake provider."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from typing import Literal

import pytest
from pydantic import BaseModel, Field, SecretStr, ValidationError

from app.config import Settings
from app.services.llm.base import LLMMessage, LLMUsage
from app.services.llm.credentials import EnvironmentCredentialResolver
from app.services.llm.errors import (
    LLMBudgetExceededError,
    LLMConfigurationError,
    LLMOutputValidationError,
    LLMTimeoutError,
)
from app.services.llm.factory import assistant_status, create_provider
from app.services.llm.fake import FakeProvider, FakeProviderExhaustedError
from app.services.llm.openai_compatible import OpenAICompatibleProvider
from app.services.llm.resilience import Deadline, backoff_delay, parse_retry_after, retry_delay
from app.services.llm.structured import (
    format_problems,
    repair_messages,
    response_format_for,
    schema_instruction,
    strict_json_schema,
)
from app.services.llm.usage import DailyTokenBudget, InMemoryUsageLedger, estimate_tokens


class Step(BaseModel):
    operation: Literal["aggregate", "describe"]
    columns: list[str] = Field(default_factory=list)


class Plan(BaseModel):
    title: str
    steps: list[Step]
    default: str | None = None  # a field literally named "default"
    limit: int = 5


LLM_ENV_PREFIXES = ("LLM_", "GROQ_", "OPENAI_", "OLLAMA_")


@pytest.fixture(autouse=True)
def _isolate_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings also read process env vars; a developer's real LLM config
    (e.g. exported by Docker Compose from .env) must not leak into tests."""
    for name in list(os.environ):
        if name.upper().startswith(LLM_ENV_PREFIXES):
            monkeypatch.delenv(name)


def settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


# -- structured ---------------------------------------------------------------


def test_strict_schema_requires_every_property_and_forbids_extras() -> None:
    schema = strict_json_schema(Plan)
    assert schema["required"] == ["title", "steps", "default", "limit"]
    assert schema["additionalProperties"] is False
    assert "default" in schema["properties"]  # the field survives
    assert "default" not in schema["properties"]["limit"]  # the keyword is removed
    step = schema["$defs"]["Step"]
    assert step["required"] == ["operation", "columns"]
    assert step["additionalProperties"] is False


def test_strict_schema_still_validates_null_for_optional_fields() -> None:
    plan = Plan.model_validate_json(
        '{"title": "t", "steps": [{"operation": "describe", "columns": []}],'
        ' "default": null, "limit": 3}'
    )
    assert plan.default is None and plan.limit == 3


def test_response_formats() -> None:
    assert response_format_for(Plan, "json_object") == {"type": "json_object"}
    fmt = response_format_for(Plan, "json_schema")
    assert fmt["json_schema"]["name"] == "Plan"
    assert fmt["json_schema"]["strict"] is True
    instruction = schema_instruction(Plan)
    assert instruction.role == "system" and '"Step"' in instruction.content


def test_problems_never_include_input_values() -> None:
    with pytest.raises(ValidationError) as info:
        Plan.model_validate({"title": "SECRET-VALUE", "steps": [{"operation": "SECRET-OP"}]})
    problems = format_problems(info.value)
    assert problems and all("SECRET" not in p for p in problems)
    assert problems[0].startswith("steps.0.operation")


def test_repair_messages() -> None:
    messages = repair_messages("x" * 10_000, ["a: bad"])
    assert [m.role for m in messages] == ["assistant", "user"]
    assert len(messages[0].content) == 8_000
    assert "- a: bad" in messages[1].content
    assert [m.role for m in repair_messages(None, [])] == ["user"]


# -- resilience ---------------------------------------------------------------


def test_parse_retry_after() -> None:
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after("1.5") == 1.5
    assert parse_retry_after("Thu, 01 Jan 2026 12:00:07 GMT", now=now) == 7.0
    assert parse_retry_after("Thu, 01 Jan 2026 11:00:00 GMT", now=now) == 0.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("soon") is None


def test_backoff_is_bounded() -> None:
    assert backoff_delay(0, lambda: 1.0) == 0.5
    assert backoff_delay(10, lambda: 1.0) == 8.0
    assert retry_delay(0, 30.0, lambda: 1.0) == 10.0


def test_deadline() -> None:
    now = [100.0]
    deadline = Deadline(5, clock=lambda: now[0])
    assert deadline.remaining() == 5
    now[0] = 106.0
    assert deadline.expired and deadline.remaining() == 0


# -- usage --------------------------------------------------------------------


def test_estimate_tokens() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcde") == 2


def test_budget_unlimited_and_per_day() -> None:
    ledger = InMemoryUsageLedger()
    now = [datetime(2026, 3, 1, 23, 0, tzinfo=UTC)]
    budget = DailyTokenBudget(100, ledger, now=lambda: now[0])
    first = budget.reserve(100, first_request=True)
    budget.settle(first, LLMUsage(prompt_tokens=80, completion_tokens=20))
    with pytest.raises(LLMBudgetExceededError) as info:
        budget.reserve(1, first_request=True)
    assert info.value.retry_after == 3600.0
    now[0] = datetime(2026, 3, 2, 0, 0, 1, tzinfo=UTC)
    budget.reserve(1, first_request=True)  # new UTC day
    assert ledger.tokens_used(date(2026, 3, 1)) == 100

    DailyTokenBudget(0, ledger).reserve(10**9, first_request=True)  # 0 = unlimited


# -- credentials and factory --------------------------------------------------


def test_environment_resolver() -> None:
    creds = EnvironmentCredentialResolver(settings(groq_api_key="k1")).resolve("groq")
    assert creds.api_key.get_secret_value() == "k1"
    assert "k1" not in repr(creds)
    with pytest.raises(LLMConfigurationError, match="GROQ_API_KEY"):
        EnvironmentCredentialResolver(settings()).resolve("groq")
    with pytest.raises(LLMConfigurationError):
        EnvironmentCredentialResolver(settings(groq_api_key="k1")).resolve("openai")


def test_status_disabled_by_default() -> None:
    status = assistant_status(settings())
    assert status.model_dump() == {
        "enabled": False,
        "status": "disabled",
        "provider": None,
        "model": None,
        "structured_mode": None,
        "detail": None,
    }


def test_status_ready() -> None:
    status = assistant_status(
        settings(llm_provider="Groq", groq_api_key="secret-key", groq_model="some/model")
    )
    assert status.enabled and status.status == "ready"
    assert status.provider == "groq" and status.model == "some/model"
    assert status.structured_mode == "auto"
    assert "secret-key" not in status.model_dump_json()


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"llm_provider": "groq", "groq_model": "m"}, "GROQ_API_KEY"),
        ({"llm_provider": "groq", "groq_api_key": "k"}, "GROQ_MODEL"),
        ({"llm_provider": "groq", "groq_api_key": " ", "groq_model": "m"}, "GROQ_API_KEY"),
        ({"llm_provider": "openai"}, "not supported yet"),
        ({"llm_provider": "ollama"}, "not supported yet"),
        ({"llm_provider": "grok"}, "LLM_PROVIDER"),
    ],
)
def test_status_misconfigured(overrides: dict[str, object], fragment: str) -> None:
    status = assistant_status(settings(**overrides))
    assert not status.enabled and status.status == "misconfigured"
    assert status.detail is not None and fragment in status.detail
    with pytest.raises(LLMConfigurationError):
        create_provider(settings(**overrides))


def test_create_provider() -> None:
    with pytest.raises(LLMConfigurationError, match="disabled"):
        create_provider(settings())
    provider = create_provider(
        settings(
            llm_provider="groq",
            groq_api_key=SecretStr("k"),
            groq_model="some/model",
            llm_structured_output_mode="json_object",
        )
    )
    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider.name == "groq" and provider.model == "some/model"
    assert provider.capabilities.structured_output == "json_object"


def test_no_model_identifier_default() -> None:
    assert settings().groq_model == ""


# -- fake provider ------------------------------------------------------------


def test_fake_provider_scripts_and_records() -> None:
    fake = FakeProvider(
        [
            Plan(title="a", steps=[]),
            {"title": "b", "steps": []},
            '{"title": "c", "steps": []}',
            lambda messages, schema: {"title": messages[-1].content, "steps": []},
            LLMTimeoutError(),
            {"title": 1},
        ]
    )
    msgs = [LLMMessage(role="user", content="d")]
    titles = [
        fake.generate_structured(msgs, Plan, purpose=f"p{i}", timeout_s=5).value.title
        for i in range(4)
    ]
    assert titles == ["a", "b", "c", "d"]
    with pytest.raises(LLMTimeoutError):
        fake.generate_structured(msgs, Plan, purpose="p", timeout_s=5)
    with pytest.raises(LLMOutputValidationError):
        fake.generate_structured(msgs, Plan, purpose="p", timeout_s=5)
    with pytest.raises(FakeProviderExhaustedError):
        fake.generate_structured(msgs, Plan, purpose="p", timeout_s=5)
    assert [c.purpose for c in fake.calls][:2] == ["p0", "p1"]
    assert fake.calls[0].messages == tuple(msgs)
