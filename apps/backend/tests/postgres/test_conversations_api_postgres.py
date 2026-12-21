"""
The conversation API (M3.4) on PostgreSQL.

All tests of tests/integration/test_conversations_api.py run again here, with a
fresh session per request as in production.  The tests below add what SQLite
cannot show: the exact rows a deletion removes and keeps, recovery during a
running step, row locks, and races between requests.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    AnalysisPlanRecord,
    AnalysisRecord,
    Conversation,
    ConversationMessage,
    ConversationTurn,
    LlmCall,
    ToolInvocation,
)
from app.schemas.analysis import AnalysisRequest
from app.services.analysis import records
from app.services.conversation.errors import TurnNotActiveError
from app.services.conversation.locking import lock_conversation, transaction
from app.services.storage.local import LocalStorage
from tests.conversation_factories import llm_call, usage
from tests.conversation_helpers import (
    DESCRIBE,
    SETTINGS,
    assistant_record,
    expire_lease,
    new_conversation,
    open_work,
    provenance,
    rows,
    save_plan,
    start,
    upload,
)
from tests.integration.test_conversations_api import *  # noqa: F403

pytestmark = pytest.mark.postgres

API = "/api/v1"
CONVERSATION_TABLES = (
    ConversationTurn,
    ConversationMessage,
    AnalysisPlanRecord,
    ToolInvocation,
    LlmCall,
    AnalysisRecord,
)


# These replace the SQLite fixtures that the imported tests use.


@pytest.fixture
def db_engine(pg_engine: Engine) -> Engine:
    return pg_engine


@pytest.fixture
def db_session(pg_sessionmaker: sessionmaker[Session]) -> Iterator[Session]:
    with pg_sessionmaker() as session:
        yield session


@pytest.fixture
def tmp_upload_dir(upload_dir):
    return upload_dir


@pytest.fixture
def client(pg_client):
    return pg_client


def test_no_imported_test_hides_another() -> None:
    from tests.integration import test_conversations_api

    imported = {n for n in vars(test_conversations_api) if n.startswith("test_")}
    local = {
        "test_delete_removes_exactly_the_conversation_rows",
        "test_get_recovers_a_turn_whose_step_is_running",
        "test_reads_do_not_wait_for_a_runner_lock_but_delete_does",
        "test_concurrent_deletes_one_wins",
        "test_creates_racing_a_dataset_delete_never_deadlock",
        "test_no_imported_test_hides_another",
    }
    assert not imported & local and len(imported) > 25


def counts(engine: Engine, conversation_id: uuid.UUID) -> dict[str, int]:
    with Session(engine) as session:
        return {
            model.__tablename__: session.scalar(
                select(func.count())
                .select_from(model)
                .where(model.conversation_id == conversation_id)
            )
            for model in CONVERSATION_TABLES
        }


def usage_rows(engine: Engine) -> list[tuple]:
    with engine.connect() as conn:
        return [
            tuple(r)
            for r in conn.execute(
                text("SELECT * FROM llm_usage_daily ORDER BY usage_date, scope, scope_id")
            )
        ]


def server_deadlocks(engine: Engine) -> int:
    """Deadlocks since the database was created (the counter never resets)."""
    engine.dispose()  # sessions report their statistics when they end
    time.sleep(0.2)
    with engine.connect() as conn:
        return conn.scalar(
            text("SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()")
        )


def wait_until_blocked(engine: Engine) -> None:
    deadline = time.monotonic() + 10
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            if conn.scalar(waiting) >= 1:
                return
        time.sleep(0.02)
    raise AssertionError("No request waited for the lock.")


# ---------------------------------------------------------------------------
# Deletion: removed and kept rows
# ---------------------------------------------------------------------------


def test_delete_removes_exactly_the_conversation_rows(
    pg_client: TestClient, pg_engine: Engine, db: Session, upload_dir
) -> None:
    dataset_id = upload(pg_client)
    storage = LocalStorage(upload_dir)
    manual = pg_client.post(f"{API}/datasets/{dataset_id}/analyses", json=DESCRIBE).json()
    doomed = new_conversation(db, dataset_id)
    kept = new_conversation(db, dataset_id)
    doomed_record = assistant_record(db, dataset_id, doomed, storage)
    kept_record = assistant_record(db, dataset_id, kept, storage)
    db.rollback()
    turn_id = rows(db, ConversationTurn, doomed)[0].id
    db.add_all(
        [
            llm_call(doomed, turn_id),
            usage(input_tokens=120, output_tokens=40, calls=1, http_requests=1),
        ]
    )
    db.commit()

    before = counts(pg_engine, doomed)
    assert before == {
        "conversation_turns": 1,
        "conversation_messages": 2,
        "analysis_plans": 1,
        "tool_invocations": 1,
        "llm_calls": 1,
        "analysis_records": 1,
    }
    kept_before = counts(pg_engine, kept)
    usage_before = usage_rows(pg_engine)

    response = pg_client.delete(f"{API}/conversations/{doomed}")
    assert response.status_code == 200

    assert counts(pg_engine, doomed) == dict.fromkeys(before, 0)
    assert counts(pg_engine, kept) == kept_before  # the other conversation is untouched
    assert usage_rows(pg_engine) == usage_before  # token accounting survives
    assert pg_client.get(f"{API}/analyses/{doomed_record}").status_code == 404
    assert pg_client.get(f"{API}/analyses/{kept_record}").status_code == 200
    kept_manual = pg_client.get(f"{API}/analyses/{manual['record_id']}").json()
    assert (kept_manual["origin"], kept_manual["status"]) == ("manual", "completed")
    listed = pg_client.get(f"{API}/datasets/{dataset_id}/analyses").json()
    assert {r["record_id"] for r in listed["records"]} == {manual["record_id"], str(kept_record)}


# ---------------------------------------------------------------------------
# Recovery through GET while a step runs
# ---------------------------------------------------------------------------


def test_get_recovers_a_turn_whose_step_is_running(
    pg_client: TestClient, db: Session, upload_dir, monkeypatch
) -> None:
    dataset_id = upload(pg_client)
    conversation_id = new_conversation(db, dataset_id)
    turn = start(db, conversation_id)
    plan = save_plan(db, turn, DESCRIBE)
    real = records.execute_analysis
    seen: dict = {}

    def meanwhile(*args, **kw):
        # The runner's process "dies" here: its lease ends and a client reads.
        expire_lease(db, turn)
        seen["during"] = pg_client.get(f"{API}/conversations/{conversation_id}").json()
        db.rollback()
        return real(*args, **kw)

    monkeypatch.setattr(records, "execute_analysis", meanwhile)
    with pytest.raises(TurnNotActiveError):  # the late runner's result is dropped
        records.submit_analysis(
            db,
            dataset_id,
            TypeAdapter(AnalysisRequest).validate_python(DESCRIBE),
            storage=LocalStorage(upload_dir),
            settings=SETTINGS,
            provenance=provenance(turn, plan),
        )

    assert seen["during"]["active_turn"] is None and seen["during"]["status"] == "idle"
    (record,) = rows(db, AnalysisRecord, conversation_id)
    assert (record.status, record.result) == ("failed", None)
    assert open_work(db, conversation_id) == 0
    assert db.get(ConversationTurn, turn.turn_id).error_code == "interrupted"
    messages = pg_client.get(f"{API}/conversations/{conversation_id}/messages").json()
    assert [m["kind"] for m in messages["messages"]] == ["text", "notice"]
    # The conversation is usable again.
    assert pg_client.delete(f"{API}/conversations/{conversation_id}").status_code == 200


# ---------------------------------------------------------------------------
# Locks and races
# ---------------------------------------------------------------------------


def test_reads_do_not_wait_for_a_runner_lock_but_delete_does(
    pg_client: TestClient, pg_engine: Engine, pg_sessionmaker, db: Session
) -> None:
    dataset_id = upload(pg_client)
    conversation_id = new_conversation(db, dataset_id)
    locked, release = threading.Event(), threading.Event()

    def hold_lock() -> None:  # what a runner's write transaction holds
        with pg_sessionmaker() as session, transaction(session):
            lock_conversation(session, conversation_id)
            locked.set()
            release.wait(10)

    with ThreadPoolExecutor(2) as pool:
        holder = pool.submit(hold_lock)
        assert locked.wait(10)
        started = time.monotonic()
        assert pg_client.get(f"{API}/conversations/{conversation_id}").status_code == 200
        assert pg_client.get(f"{API}/conversations/{conversation_id}/messages").status_code == 200
        assert pg_client.get(f"{API}/datasets/{dataset_id}/conversations").status_code == 200
        assert pg_client.post(f"{API}/datasets/{dataset_id}/conversations").status_code == 201
        assert time.monotonic() - started < 2  # none of them waited

        deleting = pool.submit(pg_client.delete, f"{API}/conversations/{conversation_id}")
        wait_until_blocked(pg_engine)
        assert not deleting.done()
        release.set()
        holder.result(10)
        assert deleting.result(10).status_code == 200


def test_concurrent_deletes_one_wins(pg_client: TestClient, db: Session) -> None:
    dataset_id = upload(pg_client)
    for _ in range(5):
        conversation_id = new_conversation(db, dataset_id)
        barrier = threading.Barrier(3)

        def delete(c=conversation_id, b=barrier) -> int:
            b.wait(10)
            return pg_client.delete(f"{API}/conversations/{c}").status_code

        with ThreadPoolExecutor(3) as pool:
            statuses = sorted(pool.map(lambda _: delete(), range(3)))
        assert statuses == [200, 404, 404]


def test_creates_racing_a_dataset_delete_never_deadlock(
    pg_client: TestClient, pg_engine: Engine
) -> None:
    deadlocks_before = server_deadlocks(pg_engine)
    outcomes: list[int] = []
    for _ in range(8):
        dataset_id = upload(pg_client)
        barrier = threading.Barrier(7)

        def call(kind: str, d=dataset_id, b=barrier) -> tuple[str, int]:
            b.wait(10)
            if kind == "delete":
                return kind, pg_client.delete(f"{API}/datasets/{d}").status_code
            return kind, pg_client.post(f"{API}/datasets/{d}/conversations").status_code

        kinds = ["create"] * 6 + ["delete"]
        with ThreadPoolExecutor(len(kinds)) as pool:
            results = list(pool.map(call, kinds))
        assert ("delete", 200) in results
        creates = [status for kind, status in results if kind == "create"]
        assert set(creates) <= {201, 404}
        outcomes += creates
        # The dataset is gone, and so is every conversation created before it went.
        with Session(pg_engine) as session:
            remaining = session.scalar(
                select(func.count())
                .select_from(Conversation)
                .where(Conversation.dataset_id == dataset_id)
            )
        assert remaining == 0
    assert 201 in outcomes  # some creates won the race
    assert server_deadlocks(pg_engine) == deadlocks_before
