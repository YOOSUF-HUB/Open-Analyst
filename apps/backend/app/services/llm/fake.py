"""
Scripted provider for tests and CI (decision Q12).  No network access.

Each ``generate_structured`` call consumes the next scripted step:

- a Pydantic instance (returned if it is an instance of the requested
  schema, otherwise re-validated against it);
- a ``dict`` or JSON ``str`` (validated against the requested schema; a
  validation failure raises ``LLMOutputValidationError``, as the real
  adapter does once its repair attempt is used up);
- an exception instance (raised);
- a callable ``(messages, schema) -> step`` (resolved, then handled as above).

Every call is recorded in :attr:`calls` so tests can assert on exactly what
would have been sent to a provider (e.g. that no raw dataset values leak).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from app.services.llm.base import (
    CallAccounting,
    LLMCapabilities,
    LLMMessage,
    LLMUsage,
    StructuredMode,
    StructuredResult,
)
from app.services.llm.errors import LLMError, LLMOutputValidationError

T = TypeVar("T", bound=BaseModel)

ScriptValue = BaseModel | dict[str, object] | str | BaseException
ScriptStep = ScriptValue | Callable[[Sequence[LLMMessage], type[BaseModel]], ScriptValue]


class FakeProviderExhaustedError(AssertionError):
    """The test made more LLM calls than it scripted."""


@dataclass(frozen=True)
class FakeCall:
    messages: tuple[LLMMessage, ...]
    schema: type[BaseModel]
    purpose: str
    timeout_s: float
    max_output_tokens: int | None


class FakeProvider:
    def __init__(
        self,
        script: Iterable[ScriptStep] = (),
        *,
        name: str = "fake",
        model: str = "fake-model",
        structured_mode: StructuredMode = "json_schema",
        usage: LLMUsage | None = None,
    ) -> None:
        self.name = name
        self.model = model
        self.capabilities = LLMCapabilities(structured_output=structured_mode)
        self._script: list[ScriptStep] = list(script)
        self._usage = usage or LLMUsage(prompt_tokens=10, completion_tokens=5)
        self.calls: list[FakeCall] = []

    def add(self, *steps: ScriptStep) -> None:
        self._script.extend(steps)

    @property
    def remaining(self) -> int:
        return len(self._script)

    def generate_structured(
        self,
        messages: Sequence[LLMMessage],
        schema: type[T],
        *,
        purpose: str,
        timeout_s: float,
        max_output_tokens: int | None = None,
    ) -> StructuredResult[T]:
        self.calls.append(FakeCall(tuple(messages), schema, purpose, timeout_s, max_output_tokens))
        if not self._script:
            raise FakeProviderExhaustedError(f"No scripted response left for purpose={purpose!r}")
        step = self._script.pop(0)
        if callable(step) and not isinstance(step, (BaseModel, BaseException, type)):
            step = step(messages, schema)
        if isinstance(step, LLMError) and step.accounting is None:
            step.accounting = self._accounting(reported=False)
        if isinstance(step, BaseException):
            raise step
        value = self._coerce(step, schema)
        return StructuredResult[schema](  # type: ignore[valid-type]
            value=value,
            usage=self._usage,
            model=self.model,
            structured_mode=self.capabilities.structured_output,
            latency_ms=0,
            attempts=1,
            requests=1,
            accounting=self._accounting(reported=True),
        )

    def _accounting(self, *, reported: bool) -> CallAccounting:
        """One request; a scripted error leaves its usage unknown."""
        return CallAccounting(
            attempts=1,
            requests=1,
            reported_requests=int(reported),
            unknown_requests=int(not reported),
            input_tokens=self._usage.prompt_tokens if reported else 0,
            output_tokens=self._usage.completion_tokens if reported else 0,
            retained_tokens=0 if reported else max(self._usage.total_tokens, 1),
            structured_mode=self.capabilities.structured_output,
            latency_ms=0,
        )

    @staticmethod
    def _coerce(step: ScriptValue, schema: type[T]) -> T:
        try:
            if isinstance(step, schema):
                return step
            if isinstance(step, BaseModel):
                return schema.model_validate(step.model_dump())
            if isinstance(step, str):
                return schema.model_validate_json(step)
            return schema.model_validate(step)
        except ValidationError:
            raise LLMOutputValidationError() from None
