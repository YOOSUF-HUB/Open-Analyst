"""LLM provider layer (Phase 3, M2).  Agent code depends only on ``LLMProvider``."""

from app.services.llm.base import (
    CallAccounting,
    LLMCapabilities,
    LLMMessage,
    LLMProvider,
    LLMUsage,
    StructuredResult,
)
from app.services.llm.errors import (
    LLMAuthenticationError,
    LLMBudgetExceededError,
    LLMBudgetUnavailableError,
    LLMConfigurationError,
    LLMContextLengthError,
    LLMError,
    LLMOutputValidationError,
    LLMRateLimitError,
    LLMRefusalError,
    LLMTimeoutError,
    LLMUnavailableError,
)

__all__ = [
    "CallAccounting",
    "LLMAuthenticationError",
    "LLMBudgetExceededError",
    "LLMBudgetUnavailableError",
    "LLMCapabilities",
    "LLMConfigurationError",
    "LLMContextLengthError",
    "LLMError",
    "LLMMessage",
    "LLMOutputValidationError",
    "LLMProvider",
    "LLMRateLimitError",
    "LLMRefusalError",
    "LLMTimeoutError",
    "LLMUnavailableError",
    "LLMUsage",
    "StructuredResult",
]
