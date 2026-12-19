"""
Provider-neutral types for the LLM layer (Phase 3, decision Q2).

Agent code depends only on :class:`LLMProvider`; the only operation is
"return a validated Pydantic object".  There is deliberately no free-text
generation path.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Generic, Literal, Protocol, Self, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

T = TypeVar("T", bound=BaseModel)

StructuredMode = Literal["json_schema", "json_object"]


class LLMMessage(BaseModel):
    model_config = ConfigDict(frozen=True)

    role: Literal["system", "user", "assistant"]
    content: str


class LLMCapabilities(BaseModel):
    structured_output: StructuredMode
    tool_calling: bool = False  # recorded, not relied on
    streaming: bool = False  # recorded, unused in Phase 3
    context_window_tokens: int | None = None


class LLMUsage(BaseModel):
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    # True when the provider omitted usage and the counts were estimated.
    estimated: bool = False

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def __add__(self, other: LLMUsage) -> LLMUsage:
        return LLMUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            estimated=self.estimated or other.estimated,
        )


class CallAccounting(BaseModel):
    """What one ``generate_structured`` call used, successful or not.

    Token counts are only what the provider reported.  Requests whose usage is
    not known are counted separately and never estimated.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Generation attempts: the first try, and the single repair.
    attempts: int = Field(ge=0)
    # HTTP requests sent, or possibly sent.  Excludes those that certainly were not.
    requests: int = Field(ge=0)
    reported_requests: int = Field(ge=0)
    unknown_requests: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    # Reserved tokens of the unknown requests, which keep counting in the budget.
    retained_tokens: int = Field(ge=0)
    structured_mode: StructuredMode | None = None
    latency_ms: int = Field(ge=0)

    @model_validator(mode="after")
    def _adds_up(self) -> Self:
        if self.reported_requests + self.unknown_requests != self.requests:
            raise ValueError("Every request has either reported or unknown usage.")
        if not self.reported_requests and (self.input_tokens or self.output_tokens):
            raise ValueError("Tokens need a request that reported them.")
        if bool(self.retained_tokens) != bool(self.unknown_requests):
            raise ValueError("Exactly the unknown requests retain tokens.")
        return self


class StructuredResult(BaseModel, Generic[T]):
    value: T
    usage: LLMUsage
    model: str
    structured_mode: StructuredMode
    latency_ms: int = Field(ge=0)
    # Generation attempts: 1, or 2 when the single repair attempt was used.
    attempts: int = Field(ge=1)
    # HTTP requests tried, including transient-error retries.
    requests: int = Field(ge=1)
    accounting: CallAccounting | None = None


class LLMProvider(Protocol):
    name: str
    model: str
    capabilities: LLMCapabilities

    def generate_structured(
        self,
        messages: Sequence[LLMMessage],
        schema: type[T],
        *,
        purpose: str,
        timeout_s: float,
        max_output_tokens: int | None = None,
    ) -> StructuredResult[T]: ...
