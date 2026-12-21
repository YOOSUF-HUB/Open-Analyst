"""Shared FastAPI dependencies for the v1 API."""

from __future__ import annotations

from app.services.ownership import OwnerContext, resolve_owner


def get_owner() -> OwnerContext:
    """The owner of the current request.

    Always the fixed local guest until Phase 7 (M3.1-D8).  Handlers take it
    through this dependency so that Phase 7 changes only the resolver, and tests
    can act as another owner with ``app.dependency_overrides``.
    """
    return resolve_owner()
