"""
LLM audit and budget tables (Phase 3, M3.2).  Schema only: the budget ledger
arrives in M3.3.  See docs/PHASE_03_M3_1_DESIGN.md §3.6, §3.7 and §7.
"""

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKeyConstraint,
    Index,
    Integer,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.types import JSON_DOCUMENT, UTCDateTime

# ``scope_id`` of the global budget row.  Never NULL: PostgreSQL treats NULLs
# as distinct, so every upsert would add a row instead of matching it.
GLOBAL_SCOPE_ID = uuid.UUID(int=0)


class LlmCallStatus:
    COMPLETED = "completed"
    FAILED = "failed"


class UsageScope:
    GLOBAL = "global"
    GUEST = "guest"
    USER = "user"


class LlmCall(Base):
    """Metadata of one logical LLM call.  Never prompt or response content."""

    __tablename__ = "llm_calls"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_llm_calls"),
        ForeignKeyConstraint(
            ["turn_id", "conversation_id"],
            ["conversation_turns.id", "conversation_turns.conversation_id"],
            name="fk_llm_calls_turn",
            ondelete="CASCADE",
        ),
        CheckConstraint("status IN ('completed', 'failed')", name="ck_llm_calls_status"),
        CheckConstraint("input_tokens >= 0 AND output_tokens >= 0", name="ck_llm_calls_tokens"),
        Index("ix_llm_calls_turn", "turn_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    turn_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    purpose: Mapped[str] = mapped_column(String(40), nullable=False)
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(20), nullable=False)
    structured_mode: Mapped[str | None] = mapped_column(String(20))
    # References and reason codes only, never values.
    context_manifest: Mapped[dict | None] = mapped_column(JSON_DOCUMENT)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    usage_estimated: Mapped[bool] = mapped_column(Boolean, nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    requests: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, server_default=func.now()
    )


class LlmUsageDaily(Base):
    """Token budget per UTC day and scope.

    No foreign keys on purpose: deleting a conversation or dataset must not
    change recorded usage.
    """

    __tablename__ = "llm_usage_daily"
    __table_args__ = (
        PrimaryKeyConstraint("usage_date", "scope", "scope_id", name="pk_llm_usage_daily"),
        CheckConstraint("scope IN ('global', 'guest', 'user')", name="ck_llm_usage_scope"),
        # PostgreSQL only: SQLite stores UUIDs without dashes.
        CheckConstraint(
            f"(scope = 'global') = (scope_id = '{GLOBAL_SCOPE_ID}')", name="ck_llm_usage_scope_id"
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "input_tokens >= 0 AND output_tokens >= 0 AND retained_tokens >= 0 "
            "AND reserved_tokens >= 0 AND calls >= 0 AND http_requests >= 0",
            name="ck_llm_usage_non_negative",
        ),
    )

    usage_date: Mapped[date] = mapped_column(Date)
    scope: Mapped[str] = mapped_column(String(20))
    scope_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True))
    input_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    output_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    retained_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    reserved_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    http_requests: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, server_default=func.now(), onupdate=func.now()
    )
