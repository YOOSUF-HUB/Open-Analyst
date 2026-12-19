"""
Conversation tables (Phase 3, M3.2).  Schema only: the services that use them
arrive in M3.3.  Full specification: docs/PHASE_03_M3_1_DESIGN.md §3.

There are deliberately no ORM relationships: deletion is done by the
database's foreign keys.  Rows that repeat ``conversation_id`` do so for
composite foreign keys, which keep a turn, its plan, its tool invocations and
their analysis records in one conversation and one dataset.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    Integer,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.types import JSON_DOCUMENT, UTCDateTime

# SQLite (test suite only) cannot set one column of a composite key to NULL, so
# there a simpler key replaces ``fk_invocations_record``.  Alembic ignores
# ``ddl_if``; alembic/env.py skips this key by name.
SQLITE_ONLY_RECORD_FK = "fk_invocations_record_sqlite"


class ConversationStatus:
    IDLE = "idle"
    AWAITING_CLARIFICATION = "awaiting_clarification"
    PROCESSING = "processing"


class TurnStatus:
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TurnInputKind:
    MESSAGE = "message"
    CLARIFICATION_ANSWER = "clarification_answer"


class TurnOutcome:
    ANSWER = "answer"
    CLARIFICATION = "clarification"
    DIRECT_REPLY = "direct_reply"
    FAILURE = "failure"
    CANCELLED = "cancelled"


class MessageRole:
    USER = "user"
    ASSISTANT = "assistant"


class MessageKind:
    TEXT = "text"
    CLARIFICATION_REQUEST = "clarification_request"
    CLARIFICATION_ANSWER = "clarification_answer"
    PLAN = "plan"
    FINDINGS = "findings"
    NOTICE = "notice"
    ERROR = "error"


class PlanStatus:
    VALIDATED = "validated"
    EXECUTING = "executing"
    COMPLETED = "completed"
    PARTIALLY_COMPLETED = "partially_completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class InvocationStatus:
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_conversations"),
        ForeignKeyConstraint(
            ["dataset_id"], ["datasets.id"], name="fk_conversations_dataset", ondelete="CASCADE"
        ),
        UniqueConstraint("id", "dataset_id", name="uq_conversations_id_dataset"),
        CheckConstraint(
            "(owner_guest_id IS NULL) <> (owner_user_id IS NULL)",
            name="ck_conversations_one_owner",
        ),
        CheckConstraint(
            "status IN ('idle', 'awaiting_clarification', 'processing')",
            name="ck_conversations_status",
        ),
        CheckConstraint("last_seq >= 0 AND last_turn_no >= 0", name="ck_conversations_counters"),
        Index("ix_conversations_dataset_created", "dataset_id", "created_at", "id"),
        Index(
            "ix_conversations_owner_guest",
            "owner_guest_id",
            postgresql_where=text("owner_guest_id IS NOT NULL"),
            sqlite_where=text("owner_guest_id IS NOT NULL"),
        ),
        Index(
            "ix_conversations_owner_user",
            "owner_user_id",
            postgresql_where=text("owner_user_id IS NOT NULL"),
            sqlite_where=text("owner_user_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), default=uuid.uuid4)
    dataset_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    # Exactly one owner.  No foreign keys until Phase 7.
    owner_guest_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))
    title: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(30), nullable=False, default=ConversationStatus.IDLE)
    state: Mapped[dict] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict, server_default=text("'{}'")
    )
    # Of the latest accepted turn; NULL until there is one.
    provider: Mapped[str | None] = mapped_column(String(30))
    model: Mapped[str | None] = mapped_column(String(100))
    last_seq: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    last_turn_no: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    last_message_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class ConversationTurn(Base):
    __tablename__ = "conversation_turns"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_conversation_turns"),
        ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name="fk_turns_conversation",
            ondelete="CASCADE",
        ),
        UniqueConstraint("id", "conversation_id", name="uq_turns_id_conversation"),
        UniqueConstraint("conversation_id", "turn_no", name="uq_turns_conversation_turn_no"),
        UniqueConstraint(
            "conversation_id", "client_message_id", name="uq_turns_conversation_client_message"
        ),
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_turns_status",
        ),
        CheckConstraint(
            "input_kind IN ('message', 'clarification_answer')", name="ck_turns_input_kind"
        ),
        CheckConstraint(
            "status NOT IN ('running', 'completed') OR started_at IS NOT NULL",
            name="ck_turns_started",
        ),
        CheckConstraint(
            "(status IN ('completed', 'failed', 'cancelled')) = (finished_at IS NOT NULL)",
            name="ck_turns_finished",
        ),
        CheckConstraint(
            "status <> 'failed' OR error_code IS NOT NULL", name="ck_turns_failed_code"
        ),
        CheckConstraint(
            "steps_completed >= 0 AND steps_completed <= steps_total", name="ck_turns_steps"
        ),
        # One active turn per conversation.
        Index(
            "uq_turns_one_active",
            "conversation_id",
            unique=True,
            postgresql_where=text("status IN ('pending', 'running')"),
            sqlite_where=text("status IN ('pending', 'running')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    turn_no: Mapped[int] = mapped_column(Integer, nullable=False)
    input_kind: Mapped[str] = mapped_column(String(30), nullable=False)
    client_message_id: Mapped[str] = mapped_column(String(64), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=TurnStatus.PENDING)
    outcome: Mapped[str | None] = mapped_column(String(30))
    current_node: Mapped[str | None] = mapped_column(String(40))
    steps_total: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default=text("0")
    )
    steps_completed: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default=text("0")
    )
    lease_expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    error_code: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class ConversationMessage(Base):
    __tablename__ = "conversation_messages"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_conversation_messages"),
        ForeignKeyConstraint(
            ["turn_id", "conversation_id"],
            ["conversation_turns.id", "conversation_turns.conversation_id"],
            name="fk_messages_turn",
            ondelete="CASCADE",
        ),
        UniqueConstraint("conversation_id", "seq", name="uq_messages_conversation_seq"),
        CheckConstraint("role IN ('user', 'assistant')", name="ck_messages_role"),
        CheckConstraint(
            "kind IN ('text', 'clarification_request', 'clarification_answer', 'plan', "
            "'findings', 'notice', 'error')",
            name="ck_messages_kind",
        ),
        CheckConstraint("seq > 0", name="ck_messages_seq"),
        CheckConstraint("length(content) <= 20000", name="ck_messages_content_size"),
        CheckConstraint(
            "octet_length(payload::text) <= 262144", name="ck_messages_payload_size"
        ).ddl_if(dialect="postgresql"),
        Index("ix_messages_turn", "turn_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    turn_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict | None] = mapped_column(JSON_DOCUMENT)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, server_default=func.now()
    )


class AnalysisPlanRecord(Base):
    """The validated plan of a turn (the plan itself is a JSON document)."""

    __tablename__ = "analysis_plans"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_analysis_plans"),
        ForeignKeyConstraint(
            ["turn_id", "conversation_id"],
            ["conversation_turns.id", "conversation_turns.conversation_id"],
            name="fk_plans_turn",
            ondelete="CASCADE",
        ),
        UniqueConstraint("turn_id", name="uq_plans_turn"),
        # Target of tool_invocations' plan key.
        UniqueConstraint("id", "conversation_id", name="uq_plans_id_conversation"),
        CheckConstraint(
            "status IN ('validated', 'executing', 'completed', 'partially_completed', "
            "'failed', 'cancelled', 'rejected')",
            name="ck_plans_status",
        ),
        Index("ix_plans_conversation_created", "conversation_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    turn_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    objective: Mapped[str] = mapped_column(Text, nullable=False)
    plan: Mapped[dict] = mapped_column(JSON_DOCUMENT, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    validation_issues: Mapped[list | dict | None] = mapped_column(JSON_DOCUMENT)
    prompt_version: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ToolInvocation(Base):
    """One plan step.  Its result lives in the linked analysis record.

    A ``completed`` invocation may have no record: deleting the record clears
    the link, so do not add a check that requires one.
    """

    __tablename__ = "tool_invocations"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_tool_invocations"),
        ForeignKeyConstraint(
            ["plan_id", "conversation_id"],
            ["analysis_plans.id", "analysis_plans.conversation_id"],
            name="fk_invocations_plan",
            ondelete="CASCADE",
        ),
        # The column list keeps conversation_id when a record is deleted.
        ForeignKeyConstraint(
            ["analysis_record_id", "conversation_id"],
            ["analysis_records.id", "analysis_records.conversation_id"],
            name="fk_invocations_record",
            ondelete="SET NULL (analysis_record_id)",
        ).ddl_if(dialect="postgresql"),
        ForeignKeyConstraint(
            ["analysis_record_id"],
            ["analysis_records.id"],
            name=SQLITE_ONLY_RECORD_FK,
            ondelete="SET NULL",
        ).ddl_if(dialect="sqlite"),
        UniqueConstraint("plan_id", "step_no", name="uq_invocations_plan_step_no"),
        UniqueConstraint("plan_id", "step_id", name="uq_invocations_plan_step_id"),
        UniqueConstraint("analysis_record_id", name="uq_invocations_record"),
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_invocations_status",
        ),
        CheckConstraint("step_no > 0", name="ck_invocations_step_no"),
        CheckConstraint(
            "(status IN ('completed', 'failed', 'cancelled')) = (finished_at IS NOT NULL)",
            name="ck_invocations_finished",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    step_no: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    step_id: Mapped[str] = mapped_column(String(20), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(50), nullable=False)
    arguments: Mapped[dict] = mapped_column(JSON_DOCUMENT, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=InvocationStatus.PENDING
    )
    analysis_record_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))
    error_code: Mapped[str | None] = mapped_column(String(40))
    error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    duration_ms: Mapped[int | None] = mapped_column(Integer)
