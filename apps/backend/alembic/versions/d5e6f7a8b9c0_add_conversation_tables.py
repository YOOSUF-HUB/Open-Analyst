"""add_conversation_tables

Phase 3 M3.2.  Specification: docs/PHASE_03_M3_1_DESIGN.md §3 and §9.

Written by hand for PostgreSQL: autogenerate misses the new checks on
``analysis_records`` and would create the models' SQLite-only foreign key.

The downgrade is refused while conversations or assistant analysis records
exist.  It never deletes them; see §9.1 for the manual steps.

Revision ID: d5e6f7a8b9c0
Revises: c3d4e5f60781
Create Date: 2026-12-19 00:00:00.000000

"""

import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision: str = "d5e6f7a8b9c0"
down_revision: Union[str, None] = "c3d4e5f60781"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Below "alembic", so the configuration in alembic.ini applies.
logger = logging.getLogger("alembic.conversation_tables")

# Fail, and let the operator retry, rather than queue behind a long query and
# block every later query on the table.
SET_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
RESET_LOCK_TIMEOUT = "SET LOCAL lock_timeout TO DEFAULT"

# Runs in the downgrade's transaction.  The locks stop rows from being added
# between the check and the drop.  Plain SQL, so ``--sql`` scripts have it too.
DOWNGRADE_GUARD = """
DO $$
DECLARE
    conversation_count bigint;
    assistant_count bigint;
BEGIN
    LOCK TABLE conversations, analysis_records IN ACCESS EXCLUSIVE MODE;
    SELECT count(*) INTO conversation_count FROM conversations;
    SELECT count(*) INTO assistant_count FROM analysis_records WHERE origin = 'assistant';
    IF conversation_count > 0 OR assistant_count > 0 THEN
        RAISE EXCEPTION
            'Downgrade refused: % conversation(s) and % assistant analysis record(s) exist.',
            conversation_count, assistant_count
            USING HINT = 'Back up the database, then remove or convert this data; '
                'see docs/PHASE_03_M3_1_DESIGN.md section 9.1.';
    END IF;
END $$
"""


def _uuid(name: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.UUID(), nullable=nullable)


def _timestamp(name: str, *, nullable: bool = False, now: bool = False) -> sa.Column:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        server_default=sa.text("now()") if now else None,
        nullable=nullable,
    )


def _jsonb(name: str, *, nullable: bool = False, default: str | None = None) -> sa.Column:
    return sa.Column(
        name,
        postgresql.JSONB(astext_type=sa.Text()),
        server_default=sa.text(default) if default else None,
        nullable=nullable,
    )


def _counter(name: str, type_: sa.types.TypeEngine) -> sa.Column:
    return sa.Column(name, type_, server_default=sa.text("0"), nullable=False)


def _turn_fk(name: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["turn_id", "conversation_id"],
        ["conversation_turns.id", "conversation_turns.conversation_id"],
        name=name,
        ondelete="CASCADE",
    )


def upgrade() -> None:
    op.execute(SET_LOCK_TIMEOUT)

    op.create_table(
        "conversations",
        _uuid("id"),
        _uuid("dataset_id"),
        _uuid("owner_guest_id", nullable=True),
        _uuid("owner_user_id", nullable=True),
        sa.Column("title", sa.String(length=200), nullable=True),
        sa.Column("status", sa.String(length=30), nullable=False),
        _jsonb("state", default="'{}'"),
        sa.Column("provider", sa.String(length=30), nullable=True),
        sa.Column("model", sa.String(length=100), nullable=True),
        _counter("last_seq", sa.Integer()),
        _counter("last_turn_no", sa.Integer()),
        _timestamp("created_at", now=True),
        _timestamp("updated_at", now=True),
        _timestamp("last_message_at", nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_conversations"),
        sa.ForeignKeyConstraint(
            ["dataset_id"], ["datasets.id"], name="fk_conversations_dataset", ondelete="CASCADE"
        ),
        sa.UniqueConstraint("id", "dataset_id", name="uq_conversations_id_dataset"),
        sa.CheckConstraint(
            "(owner_guest_id IS NULL) <> (owner_user_id IS NULL)",
            name="ck_conversations_one_owner",
        ),
        sa.CheckConstraint(
            "status IN ('idle', 'awaiting_clarification', 'processing')",
            name="ck_conversations_status",
        ),
        sa.CheckConstraint("last_seq >= 0 AND last_turn_no >= 0", name="ck_conversations_counters"),
    )
    op.create_index(
        "ix_conversations_dataset_created", "conversations", ["dataset_id", "created_at", "id"]
    )
    op.create_index(
        "ix_conversations_owner_guest",
        "conversations",
        ["owner_guest_id"],
        postgresql_where=sa.text("owner_guest_id IS NOT NULL"),
    )
    op.create_index(
        "ix_conversations_owner_user",
        "conversations",
        ["owner_user_id"],
        postgresql_where=sa.text("owner_user_id IS NOT NULL"),
    )

    op.create_table(
        "conversation_turns",
        _uuid("id"),
        _uuid("conversation_id"),
        sa.Column("turn_no", sa.Integer(), nullable=False),
        sa.Column("input_kind", sa.String(length=30), nullable=False),
        sa.Column("client_message_id", sa.String(length=64), nullable=False),
        sa.Column("request_fingerprint", sa.CHAR(length=64), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("outcome", sa.String(length=30), nullable=True),
        sa.Column("current_node", sa.String(length=40), nullable=True),
        _counter("steps_total", sa.SmallInteger()),
        _counter("steps_completed", sa.SmallInteger()),
        _timestamp("lease_expires_at"),
        _timestamp("cancel_requested_at", nullable=True),
        sa.Column("error_code", sa.String(length=40), nullable=True),
        _timestamp("created_at", now=True),
        _timestamp("started_at", nullable=True),
        _timestamp("finished_at", nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_conversation_turns"),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name="fk_turns_conversation",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("id", "conversation_id", name="uq_turns_id_conversation"),
        sa.UniqueConstraint("conversation_id", "turn_no", name="uq_turns_conversation_turn_no"),
        sa.UniqueConstraint(
            "conversation_id", "client_message_id", name="uq_turns_conversation_client_message"
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_turns_status",
        ),
        sa.CheckConstraint(
            "input_kind IN ('message', 'clarification_answer')", name="ck_turns_input_kind"
        ),
        sa.CheckConstraint(
            "status NOT IN ('running', 'completed') OR started_at IS NOT NULL",
            name="ck_turns_started",
        ),
        sa.CheckConstraint(
            "(status IN ('completed', 'failed', 'cancelled')) = (finished_at IS NOT NULL)",
            name="ck_turns_finished",
        ),
        sa.CheckConstraint(
            "status <> 'failed' OR error_code IS NOT NULL", name="ck_turns_failed_code"
        ),
        sa.CheckConstraint(
            "steps_completed >= 0 AND steps_completed <= steps_total", name="ck_turns_steps"
        ),
    )
    op.create_index(
        "uq_turns_one_active",
        "conversation_turns",
        ["conversation_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'running')"),
    )

    op.create_table(
        "conversation_messages",
        _uuid("id"),
        _uuid("conversation_id"),
        _uuid("turn_id"),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(length=20), nullable=False),
        sa.Column("kind", sa.String(length=30), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        _jsonb("payload", nullable=True),
        _timestamp("created_at", now=True),
        sa.PrimaryKeyConstraint("id", name="pk_conversation_messages"),
        _turn_fk("fk_messages_turn"),
        sa.UniqueConstraint("conversation_id", "seq", name="uq_messages_conversation_seq"),
        sa.CheckConstraint("role IN ('user', 'assistant')", name="ck_messages_role"),
        sa.CheckConstraint(
            "kind IN ('text', 'clarification_request', 'clarification_answer', 'plan', "
            "'findings', 'notice', 'error')",
            name="ck_messages_kind",
        ),
        sa.CheckConstraint("seq > 0", name="ck_messages_seq"),
        sa.CheckConstraint("length(content) <= 20000", name="ck_messages_content_size"),
        sa.CheckConstraint(
            "octet_length(payload::text) <= 262144", name="ck_messages_payload_size"
        ),
    )
    op.create_index("ix_messages_turn", "conversation_messages", ["turn_id"])

    op.create_table(
        "analysis_plans",
        _uuid("id"),
        _uuid("conversation_id"),
        _uuid("turn_id"),
        sa.Column("objective", sa.Text(), nullable=False),
        _jsonb("plan"),
        sa.Column("status", sa.String(length=30), nullable=False),
        _jsonb("validation_issues", nullable=True),
        sa.Column("prompt_version", sa.String(length=20), nullable=False),
        _timestamp("created_at", now=True),
        _timestamp("updated_at", now=True),
        sa.PrimaryKeyConstraint("id", name="pk_analysis_plans"),
        _turn_fk("fk_plans_turn"),
        sa.UniqueConstraint("turn_id", name="uq_plans_turn"),
        sa.UniqueConstraint("id", "conversation_id", name="uq_plans_id_conversation"),
        sa.CheckConstraint(
            "status IN ('validated', 'executing', 'completed', 'partially_completed', "
            "'failed', 'cancelled', 'rejected')",
            name="ck_plans_status",
        ),
    )
    op.create_index(
        "ix_plans_conversation_created", "analysis_plans", ["conversation_id", "created_at"]
    )

    # Existing rows become 'manual' through the server default (no rewrite).
    op.add_column(
        "analysis_records",
        sa.Column(
            "origin", sa.String(length=20), server_default=sa.text("'manual'"), nullable=False
        ),
    )
    op.add_column("analysis_records", _uuid("conversation_id", nullable=True))
    op.create_unique_constraint(
        "uq_analysis_records_id_conversation", "analysis_records", ["id", "conversation_id"]
    )
    op.create_foreign_key(
        "fk_analysis_records_conversation",
        "analysis_records",
        "conversations",
        ["conversation_id", "dataset_id"],
        ["id", "dataset_id"],
        ondelete="CASCADE",
    )
    op.create_check_constraint(
        "ck_analysis_records_origin", "analysis_records", "origin IN ('manual', 'assistant')"
    )
    op.create_check_constraint(
        "ck_analysis_records_provenance",
        "analysis_records",
        "(origin = 'assistant') = (conversation_id IS NOT NULL)",
    )
    op.create_index(
        "ix_analysis_records_conversation",
        "analysis_records",
        ["conversation_id"],
        postgresql_where=sa.text("conversation_id IS NOT NULL"),
    )

    op.create_table(
        "tool_invocations",
        _uuid("id"),
        _uuid("conversation_id"),
        _uuid("plan_id"),
        sa.Column("step_no", sa.SmallInteger(), nullable=False),
        sa.Column("step_id", sa.String(length=20), nullable=False),
        sa.Column("tool_name", sa.String(length=50), nullable=False),
        _jsonb("arguments"),
        sa.Column("status", sa.String(length=20), nullable=False),
        _uuid("analysis_record_id", nullable=True),
        sa.Column("error_code", sa.String(length=40), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        _timestamp("started_at", nullable=True),
        _timestamp("finished_at", nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_tool_invocations"),
        sa.ForeignKeyConstraint(
            ["plan_id", "conversation_id"],
            ["analysis_plans.id", "analysis_plans.conversation_id"],
            name="fk_invocations_plan",
            ondelete="CASCADE",
        ),
        # The column list keeps conversation_id when a record is deleted.
        sa.ForeignKeyConstraint(
            ["analysis_record_id", "conversation_id"],
            ["analysis_records.id", "analysis_records.conversation_id"],
            name="fk_invocations_record",
            ondelete="SET NULL (analysis_record_id)",
        ),
        sa.UniqueConstraint("plan_id", "step_no", name="uq_invocations_plan_step_no"),
        sa.UniqueConstraint("plan_id", "step_id", name="uq_invocations_plan_step_id"),
        sa.UniqueConstraint("analysis_record_id", name="uq_invocations_record"),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_invocations_status",
        ),
        sa.CheckConstraint("step_no > 0", name="ck_invocations_step_no"),
        sa.CheckConstraint(
            "(status IN ('completed', 'failed', 'cancelled')) = (finished_at IS NOT NULL)",
            name="ck_invocations_finished",
        ),
    )

    op.create_table(
        "llm_calls",
        _uuid("id"),
        _uuid("conversation_id"),
        _uuid("turn_id"),
        sa.Column("purpose", sa.String(length=40), nullable=False),
        sa.Column("provider", sa.String(length=30), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("prompt_version", sa.String(length=20), nullable=False),
        sa.Column("structured_mode", sa.String(length=20), nullable=True),
        _jsonb("context_manifest", nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("usage_estimated", sa.Boolean(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("attempts", sa.SmallInteger(), nullable=False),
        sa.Column("requests", sa.SmallInteger(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("error_code", sa.String(length=40), nullable=True),
        _timestamp("created_at", now=True),
        sa.PrimaryKeyConstraint("id", name="pk_llm_calls"),
        _turn_fk("fk_llm_calls_turn"),
        sa.CheckConstraint("status IN ('completed', 'failed')", name="ck_llm_calls_status"),
        sa.CheckConstraint("input_tokens >= 0 AND output_tokens >= 0", name="ck_llm_calls_tokens"),
    )
    op.create_index("ix_llm_calls_turn", "llm_calls", ["turn_id"])

    # No foreign keys: deletions must not change recorded usage.
    op.create_table(
        "llm_usage_daily",
        sa.Column("usage_date", sa.Date(), nullable=False),
        sa.Column("scope", sa.String(length=20), nullable=False),
        _uuid("scope_id"),
        _counter("input_tokens", sa.BigInteger()),
        _counter("output_tokens", sa.BigInteger()),
        _counter("retained_tokens", sa.BigInteger()),
        _counter("reserved_tokens", sa.BigInteger()),
        _counter("calls", sa.Integer()),
        _counter("http_requests", sa.Integer()),
        _timestamp("created_at", now=True),
        _timestamp("updated_at", now=True),
        sa.PrimaryKeyConstraint("usage_date", "scope", "scope_id", name="pk_llm_usage_daily"),
        sa.CheckConstraint("scope IN ('global', 'guest', 'user')", name="ck_llm_usage_scope"),
        sa.CheckConstraint(
            "(scope = 'global') = (scope_id = '00000000-0000-0000-0000-000000000000')",
            name="ck_llm_usage_scope_id",
        ),
        sa.CheckConstraint(
            "input_tokens >= 0 AND output_tokens >= 0 AND retained_tokens >= 0 "
            "AND reserved_tokens >= 0 AND calls >= 0 AND http_requests >= 0",
            name="ck_llm_usage_non_negative",
        ),
    )

    op.execute(RESET_LOCK_TIMEOUT)


def downgrade() -> None:
    op.execute(SET_LOCK_TIMEOUT)
    op.execute(DOWNGRADE_GUARD)

    if not context.is_offline_mode():
        usage_rows = op.get_bind().scalar(sa.text("SELECT count(*) FROM llm_usage_daily"))
        if usage_rows:
            logger.warning(
                "Dropping llm_usage_daily with %s row(s): the recorded LLM usage is lost, "
                "and the daily budget restarts from zero after a later upgrade.",
                usage_rows,
            )

    op.drop_table("llm_usage_daily")
    op.drop_table("llm_calls")
    op.drop_table("tool_invocations")

    op.drop_index("ix_analysis_records_conversation", table_name="analysis_records")
    op.drop_constraint("ck_analysis_records_provenance", "analysis_records", type_="check")
    op.drop_constraint("ck_analysis_records_origin", "analysis_records", type_="check")
    op.drop_constraint("fk_analysis_records_conversation", "analysis_records", type_="foreignkey")
    op.drop_constraint("uq_analysis_records_id_conversation", "analysis_records", type_="unique")
    op.drop_column("analysis_records", "conversation_id")
    op.drop_column("analysis_records", "origin")

    op.drop_table("analysis_plans")
    op.drop_table("conversation_messages")
    op.drop_table("conversation_turns")
    op.drop_table("conversations")

    op.execute(RESET_LOCK_TIMEOUT)
