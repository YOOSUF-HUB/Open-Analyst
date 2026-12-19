"""Immutable results of the conversation services (never ORM rows)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from app.models.conversation import (
    AnalysisPlanRecord,
    Conversation,
    ConversationMessage,
    ConversationTurn,
    ToolInvocation,
    TurnStatus,
)
from app.services.conversation.locking import TurnRef

ACTIVE_TURN_STATUSES = (TurnStatus.PENDING, TurnStatus.RUNNING)


@dataclass(frozen=True)
class TurnView:
    id: uuid.UUID
    conversation_id: uuid.UUID
    turn_no: int
    input_kind: str
    status: str
    outcome: str | None
    current_node: str | None
    steps_total: int
    steps_completed: int
    cancel_requested: bool
    error_code: str | None
    lease_expires_at: datetime
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    @property
    def ref(self) -> TurnRef:
        return TurnRef(self.conversation_id, self.id)

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_TURN_STATUSES

    @classmethod
    def of(cls, row: ConversationTurn) -> TurnView:
        return cls(
            id=row.id,
            conversation_id=row.conversation_id,
            turn_no=row.turn_no,
            input_kind=row.input_kind,
            status=row.status,
            outcome=row.outcome,
            current_node=row.current_node,
            steps_total=row.steps_total,
            steps_completed=row.steps_completed,
            cancel_requested=row.cancel_requested_at is not None,
            error_code=row.error_code,
            lease_expires_at=row.lease_expires_at,
            created_at=row.created_at,
            started_at=row.started_at,
            finished_at=row.finished_at,
        )


@dataclass(frozen=True)
class MessageView:
    id: uuid.UUID
    turn_id: uuid.UUID
    seq: int
    role: str
    kind: str
    content: str
    payload: dict | None
    created_at: datetime

    @classmethod
    def of(cls, row: ConversationMessage) -> MessageView:
        return cls(
            id=row.id,
            turn_id=row.turn_id,
            seq=row.seq,
            role=row.role,
            kind=row.kind,
            content=row.content,
            payload=row.payload,
            created_at=row.created_at,
        )


@dataclass(frozen=True)
class MessagePage:
    messages: list[MessageView]
    has_more: bool


@dataclass(frozen=True)
class ConversationSummary:
    id: uuid.UUID
    dataset_id: uuid.UUID
    title: str | None
    status: str
    created_at: datetime
    updated_at: datetime
    last_message_at: datetime | None


@dataclass(frozen=True)
class ConversationView(ConversationSummary):
    state: dict
    provider: str | None
    model: str | None
    last_seq: int
    last_turn_no: int
    active_turn: TurnView | None

    @classmethod
    def of(cls, row: Conversation, active_turn: ConversationTurn | None) -> ConversationView:
        return cls(
            id=row.id,
            dataset_id=row.dataset_id,
            title=row.title,
            status=row.status,
            created_at=row.created_at,
            updated_at=row.updated_at,
            last_message_at=row.last_message_at,
            state=row.state,
            provider=row.provider,
            model=row.model,
            last_seq=row.last_seq,
            last_turn_no=row.last_turn_no,
            active_turn=TurnView.of(active_turn) if active_turn else None,
        )


@dataclass(frozen=True)
class InvocationView:
    id: uuid.UUID
    step_no: int
    step_id: str
    tool_name: str
    arguments: dict
    status: str
    analysis_record_id: uuid.UUID | None
    error_code: str | None
    error_message: str | None
    duration_ms: int | None

    @classmethod
    def of(cls, row: ToolInvocation) -> InvocationView:
        return cls(
            id=row.id,
            step_no=row.step_no,
            step_id=row.step_id,
            tool_name=row.tool_name,
            arguments=row.arguments,
            status=row.status,
            analysis_record_id=row.analysis_record_id,
            error_code=row.error_code,
            error_message=row.error_message,
            duration_ms=row.duration_ms,
        )


@dataclass(frozen=True)
class PlanView:
    id: uuid.UUID
    conversation_id: uuid.UUID
    turn_id: uuid.UUID
    objective: str
    plan: dict
    status: str
    validation_issues: list | None
    prompt_version: str
    created_at: datetime
    steps: list[InvocationView]

    @classmethod
    def of(cls, row: AnalysisPlanRecord, steps: list[ToolInvocation]) -> PlanView:
        return cls(
            id=row.id,
            conversation_id=row.conversation_id,
            turn_id=row.turn_id,
            objective=row.objective,
            plan=row.plan,
            status=row.status,
            validation_issues=row.validation_issues,
            prompt_version=row.prompt_version,
            created_at=row.created_at,
            steps=[InvocationView.of(s) for s in steps],
        )
