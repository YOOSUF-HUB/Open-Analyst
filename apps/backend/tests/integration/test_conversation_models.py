"""
Conversation tables on SQLite: creation, defaults, constraints and cascades.

SQLite accepts an invocation linked to another conversation's record or to a
manual one; PostgreSQL rejects it.  Those tests are in tests/postgres.
"""

import uuid

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.database import Base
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
from app.models.conversation import (
    ConversationStatus,
    InvocationStatus,
    MessageKind,
    MessageRole,
    PlanStatus,
    TurnInputKind,
    TurnStatus,
)
from app.models.llm_usage import LlmCallStatus, UsageScope
from tests import conversation_factories as make

OWNED = [
    ConversationTurn,
    ConversationMessage,
    AnalysisPlanRecord,
    ToolInvocation,
    LlmCall,
    AnalysisRecord,
]


def _count(db, model, conversation_id) -> int:
    return db.scalar(
        select(func.count()).select_from(model).where(model.conversation_id == conversation_id)
    )


@pytest.fixture
def threads(db_session):
    dataset_id = make.add_dataset(db_session)
    return make.add_thread(db_session, dataset_id), make.add_thread(db_session, dataset_id)


def test_all_tables_are_registered():
    assert {
        "conversations",
        "conversation_turns",
        "conversation_messages",
        "analysis_plans",
        "tool_invocations",
        "llm_calls",
        "llm_usage_daily",
    } <= set(Base.metadata.tables)


def test_models_declare_no_orm_relationships():
    # The database does the cascades.
    assert all(not m.relationships for m in (c.__mapper__ for c in [Conversation, *OWNED]))


def test_defaults(db_session, threads):
    a, _ = threads
    c = db_session.get(Conversation, a.conversation_id)
    assert (c.status, c.state, c.last_seq, c.last_turn_no) == ("idle", {}, 0, 0)
    assert (c.title, c.provider, c.model, c.owner_user_id, c.last_message_at) == (None,) * 5
    assert c.created_at.tzinfo is not None and c.updated_at.tzinfo is not None
    t = db_session.get(ConversationTurn, a.turn_id)
    assert (t.status, t.steps_total, t.steps_completed) == ("pending", 0, 0)
    assert t.lease_expires_at == make.NOW
    assert db_session.get(ToolInvocation, a.invocation_id).status == "pending"


def test_server_defaults_apply_to_plain_inserts(db_session):
    """The M3.3 ledger inserts a usage row with its key columns only."""
    db_session.execute(
        text(
            "INSERT INTO llm_usage_daily (usage_date, scope, scope_id) "
            "VALUES ('2026-12-19', 'guest', :id)"
        ),
        {"id": uuid.uuid4().hex},
    )
    row = db_session.scalars(select(LlmUsageDaily)).one()
    assert (row.input_tokens, row.output_tokens, row.retained_tokens) == (0, 0, 0)
    assert (row.reserved_tokens, row.calls, row.http_requests) == (0, 0, 0)
    assert row.created_at is not None


def test_existing_style_analysis_insert_is_manual(db_session):
    dataset_id = make.add_dataset(db_session)
    row = AnalysisRecord(
        dataset_id=dataset_id, operation="describe", parameters={}, status="running"
    )
    db_session.add(row)
    db_session.commit()
    assert (row.origin, row.conversation_id) == ("manual", None)


def test_optional_json_none_is_stored_as_sql_null(db_session, threads):
    a, _ = threads
    row = make.message(a.conversation_id, a.turn_id, seq=2, payload=None)
    db_session.add(row)
    db_session.commit()
    is_null = text("SELECT payload IS NULL FROM conversation_messages WHERE seq = 2")
    assert db_session.scalar(is_null) == 1


@pytest.mark.parametrize(("constraint", "build"), make.BAD_ROWS, ids=make.bad_row_ids())
def test_bad_row_is_rejected(db_session, threads, constraint, build):
    db_session.add(build(*threads))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_client_message_id_is_unique_per_conversation(db_session, threads):
    a, b = threads
    key = db_session.get(ConversationTurn, a.turn_id).client_message_id
    reused = {"turn_no": 2, "client_message_id": key, "status": "completed", **make.DONE}
    db_session.add(make.turn(b.conversation_id, **reused))
    db_session.commit()
    db_session.add(make.turn(a.conversation_id, **reused))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_finished_turn_allows_a_new_active_one(db_session, threads):
    a, _ = threads
    first = db_session.get(ConversationTurn, a.turn_id)
    first.status, first.started_at, first.finished_at = "completed", make.NOW, make.NOW
    db_session.commit()
    db_session.add(make.turn(a.conversation_id, turn_no=2))
    db_session.commit()


def _values(cls) -> list[str]:
    return [v for k, v in vars(cls).items() if k.isupper()]


@pytest.mark.parametrize(
    ("constants", "model", "column"),
    [
        (ConversationStatus, Conversation, "status"),
        (TurnStatus, ConversationTurn, "status"),
        (TurnInputKind, ConversationTurn, "input_kind"),
        (MessageRole, ConversationMessage, "role"),
        (MessageKind, ConversationMessage, "kind"),
        (PlanStatus, AnalysisPlanRecord, "status"),
        (InvocationStatus, ToolInvocation, "status"),
        (LlmCallStatus, LlmCall, "status"),
        (UsageScope, LlmUsageDaily, "scope"),
    ],
)
def test_constants_match_the_check(constants, model, column):
    expected = f"{column} IN ({', '.join(repr(v) for v in _values(constants))})"
    checks = [str(c.sqltext) for c in model.__table__.constraints if hasattr(c, "sqltext")]
    assert expected in checks


def test_delete_conversation_cascades(db_session, threads):
    a, b = threads
    manual = make.add_record(db_session, a.dataset_id)
    db_session.delete(db_session.get(Conversation, a.conversation_id))
    db_session.commit()
    assert [_count(db_session, m, a.conversation_id) for m in OWNED] == [0] * 6
    assert [_count(db_session, m, b.conversation_id) for m in OWNED] == [1] * 6
    assert db_session.get(AnalysisRecord, manual) is not None


def test_delete_dataset_cascades_but_keeps_usage(db_session, threads):
    a, b = threads
    db_session.add(make.usage(input_tokens=5))
    db_session.commit()
    db_session.delete(db_session.get(Dataset, a.dataset_id))
    db_session.commit()
    for model in [Conversation, *OWNED]:
        assert db_session.scalar(select(func.count()).select_from(model)) == 0
    assert db_session.scalars(select(LlmUsageDaily)).one().input_tokens == 5


def test_delete_record_keeps_the_invocation(db_session, threads):
    a, _ = threads
    db_session.delete(db_session.get(AnalysisRecord, a.record_id))
    db_session.commit()
    row = db_session.get(ToolInvocation, a.invocation_id)
    db_session.refresh(row)
    assert (row.analysis_record_id, row.conversation_id) == (None, a.conversation_id)
