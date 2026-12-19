"""
Typed errors raised by the LLM provider layer (Phase 3, decisions Q2/Q15).

``str(exc)`` is always a user-safe message: it never contains prompt text,
model output, provider error text or credentials.  The provider's own
exception may be chained via ``__cause__`` but must not be logged, because
provider messages can echo prompt content.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from app.services.llm.base import CallAccounting


class LLMError(Exception):
    """Base class for every LLM-layer failure."""

    # Stored in ``llm_calls.error_code``.
    code: ClassVar[str] = "llm_error"
    # What the failed call used, if it got as far as a provider.
    accounting: CallAccounting | None = None

    default_message = "The assistant could not complete the request."

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.default_message)


class LLMConfigurationError(LLMError):
    """The provider is disabled, unknown or missing required settings."""

    code = "llm_not_configured"
    default_message = "The assistant is not configured."


class LLMAuthenticationError(LLMError):
    """The provider rejected the credentials (401/403)."""

    code = "llm_auth_failed"
    default_message = "The assistant's provider rejected its credentials."


class LLMRateLimitError(LLMError):
    """The provider rate-limited us and retries were exhausted."""

    code = "llm_rate_limited"
    default_message = (
        "The assistant's provider is rate-limiting requests. Please try again shortly."
    )

    def __init__(self, message: str | None = None, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLMTimeoutError(LLMError):
    """A provider call, or the caller's overall deadline, timed out."""

    code = "llm_timeout"
    default_message = "The assistant's provider did not respond in time."


class LLMUnavailableError(LLMError):
    """Connection failure or a provider 5xx after retries."""

    code = "llm_unavailable"
    default_message = "The assistant's provider is temporarily unavailable."


class LLMContextLengthError(LLMError):
    """The request exceeded the model's context window or request size."""

    code = "llm_context_length"
    default_message = "The request was too large for the assistant's model."


class LLMOutputValidationError(LLMError):
    """The model's output failed validation after the single repair attempt."""

    code = "llm_invalid_output"
    default_message = "The assistant produced an invalid response."


class LLMRefusalError(LLMError):
    """The model refused, or the provider filtered the output."""

    code = "llm_refused"
    default_message = "The assistant declined to answer this request."


class LLMBudgetExceededError(LLMError):
    """The shared daily token budget is exhausted."""

    code = "llm_budget_exceeded"
    default_message = "The assistant's daily usage limit has been reached."

    def __init__(self, message: str | None = None, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLMBudgetUnavailableError(LLMError):
    """Usage cannot be recorded, so no request may be sent."""

    code = "llm_budget_unavailable"
    default_message = "The assistant is temporarily unavailable. Please try again shortly."
