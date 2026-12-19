"""
Builders and bad-data cases for the conversation tables, shared by the SQLite
(tests/integration) and PostgreSQL (tests/postgres) suites.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy.orm import Session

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
from app.models.llm_usage import GLOBAL_SCOPE_ID

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


def dataset(**kw) -> Dataset:
    values = {
        "id": uuid.uuid4(),
        "original_filename": "f.csv",
        "storage_filename": f"{uuid.uuid4()}.csv",
        "file_type": "csv",
        "file_size": 1,
        "storage_path": "f.csv",
        "status": "PROFILED",
    }
    return Dataset(**values | kw)


def conversation(dataset_id: uuid.UUID, **kw) -> Conversation:
    values = {"id": uuid.uuid4(), "dataset_id": dataset_id, "owner_guest_id": uuid.uuid4()}
    return Conversation(**values | kw)


def turn(conversation_id: uuid.UUID, **kw) -> ConversationTurn:
    values = {
        "id": uuid.uuid4(),
        "conversation_id": conversation_id,
        "turn_no": 1,
        "input_kind": "message",
        "client_message_id": str(uuid.uuid4()),
        "request_fingerprint": "0" * 64,
        "lease_expires_at": NOW,
    }
    return ConversationTurn(**values | kw)


def message(conversation_id: uuid.UUID, turn_id: uuid.UUID, **kw) -> ConversationMessage:
    values = {
        "id": uuid.uuid4(),
        "conversation_id": conversation_id,
        "turn_id": turn_id,
        "seq": 1,
        "role": "user",
        "kind": "text",
        "content": "hello",
    }
    return ConversationMessage(**values | kw)


def plan(conversation_id: uuid.UUID, turn_id: uuid.UUID, **kw) -> AnalysisPlanRecord:
    values = {
        "id": uuid.uuid4(),
        "conversation_id": conversation_id,
        "turn_id": turn_id,
        "objective": "o",
        "plan": {"steps": []},
        "status": "validated",
        "prompt_version": "v1",
    }
    return AnalysisPlanRecord(**values | kw)


def record(dataset_id: uuid.UUID, conversation_id: uuid.UUID | None = None, **kw) -> AnalysisRecord:
    values = {
        "id": uuid.uuid4(),
        "dataset_id": dataset_id,
        "conversation_id": conversation_id,
        "origin": "assistant" if conversation_id else "manual",
        "operation": "describe",
        "parameters": {},
        "status": "completed",
    }
    return AnalysisRecord(**values | kw)


def invocation(conversation_id: uuid.UUID, plan_id: uuid.UUID, **kw) -> ToolInvocation:
    values = {
        "id": uuid.uuid4(),
        "conversation_id": conversation_id,
        "plan_id": plan_id,
        "step_no": 1,
        "step_id": "s1",
        "tool_name": "analysis.describe",
        "arguments": {},
    }
    return ToolInvocation(**values | kw)


def llm_call(conversation_id: uuid.UUID, turn_id: uuid.UUID, **kw) -> LlmCall:
    values = {
        "id": uuid.uuid4(),
        "conversation_id": conversation_id,
        "turn_id": turn_id,
        "purpose": "plan",
        "provider": "fake",
        "model": "m",
        "prompt_version": "v1",
        "input_tokens": 1,
        "output_tokens": 1,
        "usage_estimated": False,
        "attempts": 1,
        "requests": 1,
        "status": "completed",
    }
    return LlmCall(**values | kw)


def usage(**kw) -> LlmUsageDaily:
    values = {"usage_date": date(2026, 12, 19), "scope": "global", "scope_id": GLOBAL_SCOPE_ID}
    return LlmUsageDaily(**values | kw)


@dataclass(frozen=True)
class Thread:
    """Ids of a conversation with one row in every conversation table."""

    dataset_id: uuid.UUID
    conversation_id: uuid.UUID
    turn_id: uuid.UUID
    plan_id: uuid.UUID
    record_id: uuid.UUID
    invocation_id: uuid.UUID


def add_dataset(db: Session) -> uuid.UUID:
    row = dataset()
    dataset_id = row.id
    db.add(row)
    db.commit()
    return dataset_id


def add_record(db: Session, dataset_id: uuid.UUID, conversation_id=None) -> uuid.UUID:
    row = record(dataset_id, conversation_id)
    record_id = row.id
    db.add(row)
    db.commit()
    return record_id


def add_thread(db: Session, dataset_id: uuid.UUID) -> Thread:
    """Add a complete conversation, with its turn still ``pending``, and commit.

    Flushes in foreign-key order: the models have no relationships, so the
    unit of work orders inserts by table, not by row.
    """
    c = conversation(dataset_id)
    t = turn(c.id)
    p = plan(c.id, t.id)
    r = record(dataset_id, c.id)
    i = invocation(c.id, p.id, analysis_record_id=r.id)
    ids = Thread(dataset_id, c.id, t.id, p.id, r.id, i.id)
    for rows in ([c], [t], [message(c.id, t.id), p, r, llm_call(c.id, t.id)], [i]):
        db.add_all(rows)
        db.flush()
    db.commit()
    return ids


DONE = {"started_at": NOW, "finished_at": NOW}

# (constraint that must reject it, builder of the bad row).  ``a`` and ``b``
# are complete conversations on the same dataset.
BadRow = Callable[[Thread, Thread], object]
BAD_ROWS: list[tuple[str, BadRow]] = [
    ("ck_conversations_one_owner", lambda a, b: conversation(a.dataset_id, owner_guest_id=None)),
    (
        "ck_conversations_one_owner",
        lambda a, b: conversation(a.dataset_id, owner_user_id=uuid.uuid4()),
    ),
    ("ck_conversations_status", lambda a, b: conversation(a.dataset_id, status="x")),
    ("ck_conversations_counters", lambda a, b: conversation(a.dataset_id, last_seq=-1)),
    ("ck_conversations_counters", lambda a, b: conversation(a.dataset_id, last_turn_no=-1)),
    ("fk_conversations_dataset", lambda a, b: conversation(uuid.uuid4())),
    ("fk_turns_conversation", lambda a, b: turn(uuid.uuid4())),
    ("ck_turns_status", lambda a, b: turn(a.conversation_id, turn_no=2, status="x")),
    (
        "ck_turns_input_kind",
        lambda a, b: turn(
            a.conversation_id, turn_no=2, input_kind="x", status="cancelled", finished_at=NOW
        ),
    ),
    (
        "ck_turns_started",
        lambda a, b: turn(a.conversation_id, turn_no=2, status="completed", finished_at=NOW),
    ),
    (
        "ck_turns_finished",
        lambda a, b: turn(a.conversation_id, turn_no=2, status="completed", started_at=NOW),
    ),
    (
        "ck_turns_finished",
        lambda a, b: turn(a.conversation_id, turn_no=2, status="running", **DONE),
    ),
    (
        "ck_turns_failed_code",
        lambda a, b: turn(a.conversation_id, turn_no=2, status="failed", **DONE),
    ),
    (
        "ck_turns_steps",
        lambda a, b: turn(
            a.conversation_id,
            turn_no=2,
            status="completed",
            steps_total=1,
            steps_completed=2,
            **DONE,
        ),
    ),
    (
        "uq_turns_conversation_turn_no",
        lambda a, b: turn(a.conversation_id, turn_no=1, status="completed", **DONE),
    ),
    # A second active turn, in either active status.
    ("uq_turns_one_active", lambda a, b: turn(a.conversation_id, turn_no=2)),
    (
        "uq_turns_one_active",
        lambda a, b: turn(a.conversation_id, turn_no=2, status="running", started_at=NOW),
    ),
    ("uq_messages_conversation_seq", lambda a, b: message(a.conversation_id, a.turn_id)),
    ("ck_messages_role", lambda a, b: message(a.conversation_id, a.turn_id, seq=2, role="x")),
    ("ck_messages_kind", lambda a, b: message(a.conversation_id, a.turn_id, seq=2, kind="x")),
    ("ck_messages_seq", lambda a, b: message(a.conversation_id, a.turn_id, seq=0)),
    (
        "ck_messages_content_size",
        lambda a, b: message(a.conversation_id, a.turn_id, seq=2, content="é" * 20_001),
    ),
    ("fk_messages_turn", lambda a, b: message(a.conversation_id, b.turn_id, seq=2)),
    ("uq_plans_turn", lambda a, b: plan(a.conversation_id, a.turn_id)),
    ("fk_plans_turn", lambda a, b: plan(a.conversation_id, uuid.uuid4())),
    ("ck_invocations_status", lambda a, b: _step2(a, status="x")),
    ("ck_invocations_step_no", lambda a, b: _step2(a, step_no=0)),
    ("ck_invocations_finished", lambda a, b: _step2(a, status="completed")),
    ("ck_invocations_finished", lambda a, b: _step2(a, finished_at=NOW)),
    ("uq_invocations_plan_step_no", lambda a, b: _step2(a, step_no=1)),
    ("uq_invocations_plan_step_id", lambda a, b: _step2(a, step_id="s1")),
    ("uq_invocations_record", lambda a, b: _step2(a, analysis_record_id=a.record_id)),
    ("fk_invocations_plan", lambda a, b: _step2(a, plan_id=b.plan_id)),
    ("fk_llm_calls_turn", lambda a, b: llm_call(a.conversation_id, b.turn_id)),
    ("ck_llm_calls_status", lambda a, b: llm_call(a.conversation_id, a.turn_id, status="x")),
    ("ck_llm_calls_tokens", lambda a, b: llm_call(a.conversation_id, a.turn_id, input_tokens=-1)),
    ("ck_llm_usage_scope", lambda a, b: usage(scope="x", scope_id=uuid.uuid4())),
    ("ck_llm_usage_non_negative", lambda a, b: usage(reserved_tokens=-1)),
    ("ck_llm_usage_non_negative", lambda a, b: usage(http_requests=-1)),
    (
        "ck_analysis_records_origin",
        lambda a, b: record(a.dataset_id, origin="x"),
    ),
    ("ck_analysis_records_provenance", lambda a, b: record(a.dataset_id, origin="assistant")),
    (
        "ck_analysis_records_provenance",
        lambda a, b: record(a.dataset_id, a.conversation_id, origin="manual"),
    ),
]


def _step2(a: Thread, **kw) -> ToolInvocation:
    return invocation(
        a.conversation_id, **{"plan_id": a.plan_id, "step_no": 2, "step_id": "s2"} | kw
    )


def bad_row_ids() -> list[str]:
    return [f"{name}-{n}" for n, (name, _) in enumerate(BAD_ROWS)]
