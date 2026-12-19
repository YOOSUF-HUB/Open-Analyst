"""
Who owns a conversation, and who may use it (decision Q19, M3.1-D8).

Phases 3-6 run privately with ONE fixed guest owner.  That gives no isolation
between callers, so Phase 7 must replace ``resolve_owner`` with verified guest
credentials and accounts before any public deployment.  Ownership is checked
on every request anyway, so only the resolver has to change.
"""

from __future__ import annotations

import uuid
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import ColumnElement

from app.models.conversation import Conversation

# Stored as ``owner_guest_id``: never change it.  Not the nil UUID, which
# ``llm_usage_daily`` reserves for the global budget.
LOCAL_GUEST_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")


class OwnerContext(BaseModel):
    """Exactly one guest or user."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["guest", "user"]
    guest_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _one_owner(self) -> Self:
        own, other = (
            (self.guest_id, self.user_id) if self.kind == "guest" else (self.user_id, self.guest_id)
        )
        if own is None or other is not None:
            raise ValueError("An owner has exactly one id, matching its kind.")
        if own.int == 0:
            raise ValueError("The nil UUID is not a valid owner id.")
        return self

    @property
    def id(self) -> uuid.UUID:
        owner_id = self.guest_id or self.user_id
        assert owner_id is not None  # guaranteed by the validator
        return owner_id


def resolve_owner() -> OwnerContext:
    """The owner of the current request: always the local guest until Phase 7."""
    return OwnerContext(kind="guest", guest_id=LOCAL_GUEST_ID)


def can_access_dataset(owner: OwnerContext, dataset_id: uuid.UUID) -> bool:
    """Allows everything until datasets have owners (Phase 7)."""
    return True


def can_access_conversation(owner: OwnerContext, conversation: Conversation) -> bool:
    return (conversation.owner_guest_id, conversation.owner_user_id) == (
        owner.guest_id,
        owner.user_id,
    )


def owned_by(owner: OwnerContext) -> ColumnElement[bool]:
    """SQL form of :func:`can_access_conversation`."""
    if owner.kind == "guest":
        return Conversation.owner_guest_id == owner.guest_id
    return Conversation.owner_user_id == owner.user_id
