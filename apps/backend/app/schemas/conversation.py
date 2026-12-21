"""
Pydantic v2 response schemas for the conversation API (Phase 3, M3.4).

Built from the immutable views of ``app.services.conversation``.  They
deliberately leave out internal columns: the raw conversation ``state``, turn
leases, owner ids, request fingerprints and client message ids, and the
provider and model.  Fields that need the turn runner (the pending
clarification, the last plan) arrive with it in M5.

Timestamps are always serialised in UTC with a ``Z`` suffix.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, JsonValue, field_serializer

from app.services.conversation.views import (
    ConversationSummary,
    ConversationView,
    MessagePage,
    MessageView,
    TurnView,
)
from app.utils.timestamps import to_utc

ConversationStatusValue = Literal["idle", "awaiting_clarification", "processing"]
MessageRoleValue = Literal["user", "assistant"]
MessageKindValue = Literal[
    "text",
    "clarification_request",
    "clarification_answer",
    "plan",
    "findings",
    "notice",
    "error",
]


class ActiveTurnResponse(BaseModel):
    """The turn still being processed in a conversation."""

    turn_id: uuid.UUID
    turn_no: int = Field(ge=1)
    status: Literal["pending", "running"]
    cancel_requested: bool
    steps_total: int = Field(ge=0)
    steps_completed: int = Field(ge=0)
    created_at: datetime
    started_at: datetime | None = None

    @field_serializer("created_at", "started_at")
    def _serialize_utc(self, value: datetime | None) -> datetime | None:
        return to_utc(value)

    @classmethod
    def from_view(cls, view: TurnView) -> ActiveTurnResponse:
        return cls(
            turn_id=view.id,
            turn_no=view.turn_no,
            status=view.status,  # type: ignore[arg-type]
            cancel_requested=view.cancel_requested,
            steps_total=view.steps_total,
            steps_completed=view.steps_completed,
            created_at=view.created_at,
            started_at=view.started_at,
        )


class ConversationSummaryResponse(BaseModel):
    """List view of a conversation."""

    conversation_id: uuid.UUID
    dataset_id: uuid.UUID
    title: str | None = Field(
        default=None, description="The first user message, shortened; null until then."
    )
    status: ConversationStatusValue
    created_at: datetime
    updated_at: datetime
    last_message_at: datetime | None = None

    @field_serializer("created_at", "updated_at", "last_message_at")
    def _serialize_utc(self, value: datetime | None) -> datetime | None:
        return to_utc(value)

    @classmethod
    def from_summary(cls, view: ConversationSummary) -> ConversationSummaryResponse:
        return cls(
            conversation_id=view.id,
            dataset_id=view.dataset_id,
            title=view.title,
            status=view.status,  # type: ignore[arg-type]
            created_at=view.created_at,
            updated_at=view.updated_at,
            last_message_at=view.last_message_at,
        )


class ConversationResponse(ConversationSummaryResponse):
    """One conversation with its message count and the turn in progress, if any."""

    message_count: int = Field(
        ge=0, description="Number of messages; the highest `seq` in the conversation."
    )
    active_turn: ActiveTurnResponse | None = None

    @classmethod
    def from_view(cls, view: ConversationView) -> ConversationResponse:
        return cls(
            **ConversationSummaryResponse.from_summary(view).model_dump(),
            message_count=view.last_seq,
            active_turn=ActiveTurnResponse.from_view(view.active_turn)
            if view.active_turn
            else None,
        )


class ConversationListResponse(BaseModel):
    """One page of a dataset's conversations, newest first."""

    dataset_id: uuid.UUID
    conversations: list[ConversationSummaryResponse]
    total: int = Field(ge=0, description="Total conversations for the dataset (all pages).")
    limit: int
    offset: int


class ConversationDeleteResponse(BaseModel):
    message: str
    conversation_id: uuid.UUID


class MessageResponse(BaseModel):
    message_id: uuid.UUID
    turn_id: uuid.UUID
    seq: int = Field(ge=1, description="Position in the conversation: 1, 2, 3, … without gaps.")
    role: MessageRoleValue
    kind: MessageKindValue
    content: str
    payload: dict[str, JsonValue] | None = Field(
        default=None, description="Structured part of the message, for redrawing it."
    )
    created_at: datetime

    @field_serializer("created_at")
    def _serialize_utc(self, value: datetime) -> datetime | None:
        return to_utc(value)

    @classmethod
    def from_view(cls, view: MessageView) -> MessageResponse:
        return cls(
            message_id=view.id,
            turn_id=view.turn_id,
            seq=view.seq,
            role=view.role,  # type: ignore[arg-type]
            kind=view.kind,  # type: ignore[arg-type]
            content=view.content,
            payload=view.payload,
            created_at=view.created_at,
        )


class MessageListResponse(BaseModel):
    """Messages in ascending ``seq`` order, after ``after_seq``."""

    conversation_id: uuid.UUID
    messages: list[MessageResponse]
    has_more: bool = Field(description="True when more messages follow this page.")
    next_after_seq: int | None = Field(
        description="Pass as `after_seq` for the next page; null when the page is empty."
    )

    @classmethod
    def from_page(cls, conversation_id: uuid.UUID, page: MessagePage) -> MessageListResponse:
        messages = [MessageResponse.from_view(m) for m in page.messages]
        return cls(
            conversation_id=conversation_id,
            messages=messages,
            has_more=page.has_more,
            next_after_seq=messages[-1].seq if messages else None,
        )


class ErrorResponse(BaseModel):
    """The standard error body."""

    detail: str


class TurnConflictResponse(ErrorResponse):
    """409: a turn is still being processed in the conversation."""

    turn_id: uuid.UUID
