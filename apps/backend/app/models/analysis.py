import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.types import UTCDateTime

# SQLite uses JSON; PostgreSQL uses JSONB. with_variant ensures Alembic
# autogenerate sees no spurious type diff when compare_type is active.
_JSON_JSONB = JSON().with_variant(JSONB(), "postgresql")


class AnalysisStatus:
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class AnalysisOrigin:
    MANUAL = "manual"
    ASSISTANT = "assistant"


class AnalysisRecord(Base):
    __tablename__ = "analysis_records"
    __table_args__ = (
        # Target of tool_invocations' provenance key.
        UniqueConstraint("id", "conversation_id", name="uq_analysis_records_id_conversation"),
        # An assistant analysis uses its conversation's dataset.  Manual rows
        # have no conversation, so the key does not apply to them.
        ForeignKeyConstraint(
            ["conversation_id", "dataset_id"],
            ["conversations.id", "conversations.dataset_id"],
            name="fk_analysis_records_conversation",
            ondelete="CASCADE",
        ),
        CheckConstraint("origin IN ('manual', 'assistant')", name="ck_analysis_records_origin"),
        CheckConstraint(
            "(origin = 'assistant') = (conversation_id IS NOT NULL)",
            name="ck_analysis_records_provenance",
        ),
        Index(
            "ix_analysis_records_conversation",
            "conversation_id",
            postgresql_where=text("conversation_id IS NOT NULL"),
            sqlite_where=text("conversation_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("datasets.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    origin: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=AnalysisOrigin.MANUAL,
        server_default=AnalysisOrigin.MANUAL,
    )
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    operation: Mapped[str] = mapped_column(String(30), nullable=False)
    parameters: Mapped[dict] = mapped_column(_JSON_JSONB, nullable=False)
    result: Mapped[dict | None] = mapped_column(_JSON_JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=AnalysisStatus.PENDING)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
