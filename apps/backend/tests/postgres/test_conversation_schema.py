"""
Conversation constraints, provenance and cascades on PostgreSQL (the
authoritative database; SQLite cannot enforce every provenance rule).

Rows are committed before they are deleted or changed: PostgreSQL re-checks
foreign keys of rows created in the same transaction, which would not be
representative.
"""

import uuid

import pytest
from sqlalchemy import Engine, func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    AnalysisPlanRecord,
    AnalysisRecord,
    Conversation,
    ConversationMessage,
    ConversationTurn,
    Dataset,
    LlmCall,
    LlmUsageDaily,
    ToolInvocation,
)
from tests import conversation_factories as make

pytestmark = pytest.mark.postgres

OWNED = [
    ConversationTurn,
    ConversationMessage,
    AnalysisPlanRecord,
    ToolInvocation,
    LlmCall,
    AnalysisRecord,
]


@pytest.fixture
def db(pg_sessionmaker: sessionmaker[Session]):
    with pg_sessionmaker() as session:
        yield session


@pytest.fixture
def threads(db: Session):
    """Two conversations on one dataset and a third on another."""
    shared, other = make.add_dataset(db), make.add_dataset(db)
    return make.add_thread(db, shared), make.add_thread(db, shared), make.add_thread(db, other)


def _rejected(db: Session, constraint: str) -> None:
    with pytest.raises(IntegrityError) as caught:
        db.commit()
    assert caught.value.orig.diag.constraint_name == constraint
    db.rollback()


def _counts(db: Session, conversation_id: uuid.UUID) -> list[int]:
    return [
        db.scalar(select(func.count()).select_from(m).where(m.conversation_id == conversation_id))
        for m in OWNED
    ]


@pytest.mark.parametrize(("constraint", "build"), make.BAD_ROWS, ids=make.bad_row_ids())
def test_bad_row_is_rejected_by_the_named_constraint(db, threads, constraint, build) -> None:
    a, b, _ = threads
    db.add(build(a, b))
    _rejected(db, constraint)


def test_client_message_id_is_unique_per_conversation(db, threads) -> None:
    a, b, _ = threads
    key = db.get(ConversationTurn, a.turn_id).client_message_id
    reused = {"turn_no": 2, "client_message_id": key, "status": "completed", **make.DONE}
    db.add(make.turn(b.conversation_id, **reused))
    db.commit()
    db.add(make.turn(a.conversation_id, **reused))
    _rejected(db, "uq_turns_conversation_client_message")


def test_payload_size_limit(db, threads) -> None:
    a, *_ = threads
    # jsonb::text of {"t": "…"} is the string plus 9 characters.
    for seq, size in ((2, 262_144 - 9), (3, 262_144 - 8)):
        db.add(make.message(a.conversation_id, a.turn_id, seq=seq, payload={"t": "x" * size}))
        if seq == 2:
            db.commit()
    _rejected(db, "ck_messages_payload_size")


@pytest.mark.parametrize(
    ("scope", "scope_id"), [("global", uuid.uuid4()), ("guest", uuid.UUID(int=0))]
)
def test_usage_scope_id_matches_scope(db, scope, scope_id) -> None:
    db.add(make.usage(scope=scope, scope_id=scope_id))
    _rejected(db, "ck_llm_usage_scope_id")


def test_usage_upsert_keeps_one_row_per_key(db) -> None:
    upsert = text(
        "INSERT INTO llm_usage_daily (usage_date, scope, scope_id, calls) "
        "VALUES ('2026-12-19', :scope, :id, 1) "
        "ON CONFLICT (usage_date, scope, scope_id) "
        "DO UPDATE SET calls = llm_usage_daily.calls + 1"
    )
    guest = uuid.uuid4()
    for scope, scope_id in (("global", uuid.UUID(int=0)), ("guest", guest)) * 3:
        db.execute(upsert, {"scope": scope, "id": scope_id})
    db.commit()
    rows = db.execute(select(LlmUsageDaily.scope, LlmUsageDaily.calls)).all()
    assert sorted(rows) == [("global", 3), ("guest", 3)]


# ---------------------------------------------------------------------------
# Provenance (design §3.9)
# ---------------------------------------------------------------------------


def test_valid_links_and_steps_without_a_record_are_accepted(db, threads) -> None:
    a, *_ = threads  # add_thread already linked a plan and a record
    db.add(make.invocation(a.conversation_id, a.plan_id, step_no=2, step_id="s2"))
    db.commit()


@pytest.mark.parametrize("via", ["insert", "update"])
@pytest.mark.parametrize("target", ["other_conversation", "other_dataset", "manual"])
def test_record_from_elsewhere_is_rejected(db, threads, target, via) -> None:
    a, b, other = threads
    record_id = {
        # Unlinked records, so the UNIQUE on analysis_record_id cannot interfere.
        "other_conversation": lambda: make.add_record(db, b.dataset_id, b.conversation_id),
        "other_dataset": lambda: make.add_record(db, other.dataset_id, other.conversation_id),
        "manual": lambda: make.add_record(db, a.dataset_id),
    }[target]()
    if via == "insert":
        db.add(
            make.invocation(
                a.conversation_id,
                a.plan_id,
                step_no=2,
                step_id="s2",
                analysis_record_id=record_id,
            )
        )
    else:
        db.get(ToolInvocation, a.invocation_id).analysis_record_id = record_id
    _rejected(db, "fk_invocations_record")


def test_record_must_use_its_conversations_dataset(db, threads) -> None:
    a, _, other = threads
    db.add(make.record(other.dataset_id, a.conversation_id))
    _rejected(db, "fk_analysis_records_conversation")


def test_invocation_cannot_move_to_another_conversation(db, threads) -> None:
    a, b, _ = threads
    db.get(ToolInvocation, a.invocation_id).conversation_id = b.conversation_id
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_invocation_foreign_keys_are_exactly_the_designed_ones(pg_engine: Engine) -> None:
    """Also covers the one case `alembic check` cannot see: the models'
    SQLite-only key existing in PostgreSQL."""
    with pg_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = 'tool_invocations'::regclass AND contype = 'f'"
            )
        ).all()
    assert dict(rows) == {
        "fk_invocations_plan": (
            "FOREIGN KEY (plan_id, conversation_id) "
            "REFERENCES analysis_plans(id, conversation_id) ON DELETE CASCADE"
        ),
        "fk_invocations_record": (
            "FOREIGN KEY (analysis_record_id, conversation_id) "
            "REFERENCES analysis_records(id, conversation_id) "
            "ON DELETE SET NULL (analysis_record_id)"
        ),
    }


def test_usage_table_has_no_foreign_keys(pg_engine: Engine) -> None:
    assert inspect(pg_engine).get_foreign_keys("llm_usage_daily") == []


# ---------------------------------------------------------------------------
# Deletion
# ---------------------------------------------------------------------------


def test_delete_record_clears_only_the_link(db, threads) -> None:
    a, *_ = threads
    row = text("SELECT to_jsonb(t) FROM tool_invocations t WHERE id = :id")
    before = db.scalar(row, {"id": a.invocation_id})
    db.delete(db.get(AnalysisRecord, a.record_id))
    db.commit()
    assert db.scalar(row, {"id": a.invocation_id}) == before | {"analysis_record_id": None}


def test_delete_completed_steps_record(db, threads) -> None:
    """A completed invocation may lose its record."""
    a, *_ = threads
    step = db.get(ToolInvocation, a.invocation_id)
    step.status, step.finished_at = "completed", make.NOW
    db.commit()
    db.delete(db.get(AnalysisRecord, a.record_id))
    db.commit()
    db.refresh(step)
    assert (step.status, step.analysis_record_id) == ("completed", None)


def test_delete_conversation_cascades(db, threads) -> None:
    a, b, other = threads
    manual = make.add_record(db, a.dataset_id)
    db.delete(db.get(Conversation, a.conversation_id))
    db.commit()
    assert _counts(db, a.conversation_id) == [0] * 6
    assert _counts(db, b.conversation_id) == [1] * 6
    assert _counts(db, other.conversation_id) == [1] * 6
    assert db.get(AnalysisRecord, manual) is not None


def test_delete_dataset_cascades_but_keeps_usage(db, threads) -> None:
    a, b, other = threads
    manual = make.add_record(db, a.dataset_id)
    db.add(make.usage(input_tokens=7))
    db.commit()
    db.delete(db.get(Dataset, a.dataset_id))
    db.commit()
    assert _counts(db, a.conversation_id) == _counts(db, b.conversation_id) == [0] * 6
    assert _counts(db, other.conversation_id) == [1] * 6
    assert db.scalar(select(AnalysisRecord.id).where(AnalysisRecord.id == manual)) is None
    assert db.scalars(select(LlmUsageDaily)).one().input_tokens == 7
