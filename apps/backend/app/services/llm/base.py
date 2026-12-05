"""
Provider-neutral types for the LLM layer (Phase 3, decision Q2).

Agent code depends only on :class:`LLMProvider`; the only operation is
"return a validated Pydantic object".  There is deliberately no free-text
generation path.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Generic, Literal, Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field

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


class StructuredResult(BaseModel, Generic[T]):
    value: T
    usage: LLMUsage
    model: str
    structured_mode: StructuredMode
    latency_ms: int = Field(ge=0)
    # Generation attempts: 1, or 2 when the single repair attempt was used.
    attempts: int = Field(ge=1)
    # HTTP requests sent, including transient-error retries.
    requests: int = Field(ge=1)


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
