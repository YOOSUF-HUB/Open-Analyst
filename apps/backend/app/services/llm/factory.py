"""
Settings → provider, and the assistant status report.

``assistant_status`` never contacts the provider and never includes secrets.
``create_provider`` is called per turn (M5) so a Phase 7 BYOK resolver can
supply per-owner credentials.  The HTTP connection pool and the stored budget
ledger are shared per process.  There is no fallback to in-memory accounting:
a caller without a database must pass ``InMemoryUsageLedger`` itself.
"""

from __future__ import annotations

import threading
from typing import Literal

import httpx2
from pydantic import BaseModel

from app.config import Settings
from app.services.llm.base import LLMProvider
from app.services.llm.credentials import CredentialResolver, EnvironmentCredentialResolver
from app.services.llm.errors import LLMConfigurationError
from app.services.llm.ledger import PostgresUsageLedger
from app.services.llm.openai_compatible import OpenAICompatibleProvider, known_structured_mode
from app.services.llm.usage import DailyTokenBudget, UsageLedger
from app.services.ownership import OwnerContext

SUPPORTED_PROVIDERS = frozenset({"groq"})
# Planned behind the same adapter; rejected until each passes the
# compatibility check (PHASE_03 §5.1).
FUTURE_PROVIDERS = frozenset({"openai", "ollama"})

AssistantState = Literal["disabled", "ready", "misconfigured"]


class AssistantStatus(BaseModel):
    enabled: bool
    status: AssistantState
    provider: str | None
    model: str | None
    structured_mode: str | None
    # User-safe explanation when misconfigured (names settings, never values).
    detail: str | None = None


_shared_lock = threading.Lock()
_shared_http_client: httpx2.Client | None = None
# Does not connect until the first LLM request.
_shared_ledger = PostgresUsageLedger()


def _http_client() -> httpx2.Client:
    global _shared_http_client
    with _shared_lock:
        if _shared_http_client is None:
            _shared_http_client = httpx2.Client()
        return _shared_http_client


def close_shared_http_client() -> None:
    global _shared_http_client
    with _shared_lock:
        if _shared_http_client is not None:
            _shared_http_client.close()
            _shared_http_client = None


def settle_pending_usage() -> None:
    """Last attempt, at shutdown, to store usage whose settlement failed."""
    _shared_ledger.resolve_pending()


def _provider_name(settings: Settings) -> str:
    return settings.llm_provider.strip().lower()


def configuration_problem(
    settings: Settings, resolver: CredentialResolver | None = None
) -> str | None:
    """A user-safe reason the configured provider cannot be used, or ``None``."""
    provider = _provider_name(settings)
    if provider in FUTURE_PROVIDERS:
        return f"LLM_PROVIDER '{provider}' is planned but not supported yet."
    if provider not in SUPPORTED_PROVIDERS:
        return "LLM_PROVIDER must be 'disabled' or 'groq'."
    problems: list[str] = []
    try:
        (resolver or EnvironmentCredentialResolver(settings)).resolve(provider)
    except LLMConfigurationError as exc:
        problems.append(str(exc))
    if not settings.groq_model.strip():
        problems.append("GROQ_MODEL is not set.")
    if not settings.groq_base_url.strip():
        problems.append("GROQ_BASE_URL is empty.")
    return " ".join(problems) or None


def assistant_status(settings: Settings) -> AssistantStatus:
    provider = _provider_name(settings)
    if provider == "disabled":
        return AssistantStatus(
            enabled=False, status="disabled", provider=None, model=None, structured_mode=None
        )
    problem = configuration_problem(settings)
    model = (settings.groq_model.strip() or None) if provider == "groq" else None
    mode: str = settings.llm_structured_output_mode
    if model and mode == "auto":
        mode = known_structured_mode(provider, settings.groq_base_url, model) or "auto"
    return AssistantStatus(
        enabled=problem is None,
        status="misconfigured" if problem else "ready",
        provider=provider,
        model=model,
        structured_mode=mode,
        detail=problem,
    )


def create_provider(
    settings: Settings,
    *,
    resolver: CredentialResolver | None = None,
    owner: OwnerContext | None = None,
    http_client: httpx2.Client | None = None,
    ledger: UsageLedger | None = None,
) -> LLMProvider:
    """Build the configured provider; raises ``LLMConfigurationError`` if unusable.

    Usage is recorded for ``owner`` as well as globally.
    """
    provider = _provider_name(settings)
    if provider == "disabled":
        raise LLMConfigurationError("The assistant is disabled (LLM_PROVIDER=disabled).")
    resolver = resolver or EnvironmentCredentialResolver(settings)
    problem = configuration_problem(settings, resolver)
    if problem:
        raise LLMConfigurationError(problem)
    credentials = resolver.resolve(provider, owner)
    return OpenAICompatibleProvider(
        name=provider,
        model=settings.groq_model.strip(),
        base_url=settings.groq_base_url.strip(),
        credentials=credentials,
        structured_mode=settings.llm_structured_output_mode,
        temperature=settings.llm_temperature,
        max_output_tokens=settings.llm_max_output_tokens,
        request_timeout_s=settings.llm_request_timeout_seconds,
        max_retries=settings.llm_max_retries,
        budget=DailyTokenBudget(
            settings.llm_daily_token_budget,
            _shared_ledger if ledger is None else ledger,
            owner=owner,
        ),
        http_client=http_client or _http_client(),
    )
