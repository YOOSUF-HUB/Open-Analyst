"""
Credential resolution boundary (decision Q13).

Providers never read keys themselves; they ask a :class:`CredentialResolver`.
Phase 3 ships :class:`EnvironmentCredentialResolver` (server environment).
A bring-your-own-key resolver (Phase 7) plugs in behind the same protocol
without changing provider code.

Keys are ``SecretStr`` and must never be logged, returned by an endpoint,
stored in the database or exposed to frontend code.
"""

from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel, ConfigDict, SecretStr

from app.config import Settings
from app.services.llm.errors import LLMConfigurationError


class ProviderCredentials(BaseModel):
    model_config = ConfigDict(frozen=True)

    api_key: SecretStr


class CredentialResolver(Protocol):
    def resolve(self, provider: str, owner: object | None = None) -> ProviderCredentials:
        """Return credentials for ``provider``.

        ``owner`` will be the M3 ``OwnerContext``; the environment resolver
        ignores it, a Phase 7 BYOK resolver will use it.
        """
        ...


class EnvironmentCredentialResolver:
    """Resolves provider keys from server-side settings only."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def resolve(self, provider: str, owner: object | None = None) -> ProviderCredentials:
        if provider == "groq":
            key = self._settings.groq_api_key
            if key is None or not key.get_secret_value().strip():
                raise LLMConfigurationError("GROQ_API_KEY is not set.")
            return ProviderCredentials(api_key=key)
        raise LLMConfigurationError(f"No credentials are configured for provider '{provider}'.")
