"""Races between turns, cancellation, recovery, deletion and steps.

Tests that need one transaction to wait for another check in the database that
it really is waiting, instead of relying on timing.
"""

import random
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.models import AnalysisRecord, Conversation, ConversationTurn, Dataset, ToolInvocation
from app.schemas.analysis import AnalysisResult, DescribeRequest
from app.services.analysis import records
from app.services.conversation import plans, store, turns
from app.services.conversation.errors import (
    ConversationNotFoundError,
    ConversationServiceError,
    InvalidTransitionError,
    ProvenanceError,
    TurnInProgressError,
    TurnNotActiveError,
)
from app.services.storage.local import LocalStorage
from tests.conversation_helpers import (
    DESCRIBE,
    OWNER,
    SETTINGS,
    accept,
    cancel,
    expire_lease,
    finalise,
    new_conversation,
    open_work,
    provenance,
    recover,
    rows,
    save_plan,
    start,
    upload,
    user_input,
)

pytestmark = pytest.mark.postgres

RESULT = AnalysisResult(
    operation="describe",
    columns=["a"],
    rows=[[1]],
    row_count=1,
    truncated=False,
    result_limit=10,
    execution_ms=1.0,
)
MANY_SLOTS = Settings(_env_file=None, max_concurrent_analyses=100)


@pytest.fixture
def db(pg_sessionmaker: sessionmaker[Session]):
    with pg_sessionmaker() as session:
        yield session


@pytest.fixture
def dataset_id(pg_client) -> uuid.UUID:
    return upload(pg_client)


@pytest.fixture
def race(pg_sessionmaker: sessionmaker[Session]):
    """Run functions at the same moment, each with its own session; return their
    results or exceptions."""

    def run(*functions: Callable[[Session], object]) -> list:
        barrier = threading.Barrier(len(functions))

        def one(function):
            with pg_sessionmaker() as session:
                session.execute(text("SELECT 1"))  # connect before the start signal
                session.rollback()
                barrier.wait(10)
                try:
                    return function(session)
                except Exception as exc:
                    return exc

        with ThreadPoolExecutor(len(functions)) as pool:
            return list(pool.map(one, functions))

    return run


def wait_until_blocked(engine: Engine, count: int = 1) -> None:
    """Return once ``count`` sessions of this database wait for a lock."""
    deadline = time.monotonic() + 10
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            if conn.scalar(waiting) >= count:
                return
        time.sleep(0.01)
    raise AssertionError("nothing is waiting for a lock")


def is_deadlock(exc: BaseException | None) -> bool:
    while exc is not None:
        if type(getattr(exc, "orig", None)).__name__ == "DeadlockDetected":
            return True
        exc = exc.__cause__ or exc.__context__
    return False


# ---------------------------------------------------------------------------
# Accepting
# ---------------------------------------------------------------------------


def test_services_rely_on_read_committed(db) -> None:
    assert db.scalar(text("SHOW transaction_isolation")) == "read committed"


@pytest.mark.parametrize("same_id", [False, True])
def test_simultaneous_requests_start_one_turn(db, dataset_id, race, same_id) -> None:
    c = new_conversation(db, dataset_id)
    sent = user_input()
    results = race(*[lambda s: accept(s, c, sent if same_id else user_input())] * 20)
    started = [r for r in results if not isinstance(r, Exception)]
    refused = [r for r in results if isinstance(r, TurnInProgressError)]
    assert (len(started), len(refused)) == (1, 19)
    assert {r.turn_id for r in refused} == {started[0].turn.id}
    assert len(rows(db, ConversationTurn, c)) == 1


def test_simultaneous_repeats_of_a_finished_request_are_replays(db, dataset_id, race) -> None:
    c = new_conversation(db, dataset_id)
    sent = user_input()
    first = accept(db, c, sent).turn
    finalise(db, first.ref)
    results = race(*[lambda s: accept(s, c, sent)] * 10)
    assert all(r.replayed and r.turn.id == first.id for r in results)


def test_simultaneous_requests_recover_a_stale_turn_once(db, dataset_id, race) -> None:
    c = new_conversation(db, dataset_id)
    expire_lease(db, start(db, c))
    results = race(*[lambda s: accept(s, c)] * 10)
    assert sum(not isinstance(r, Exception) for r in results) == 1
    assert Counter(t.status for t in rows(db, ConversationTurn, c)) == {"failed": 1, "running": 1}


def test_lease_starts_after_the_lock_wait(db, dataset_id, pg_engine, pg_sessionmaker) -> None:
    """``now()`` would be the start of the transaction, before the wait."""
    c = new_conversation(db, dataset_id)

    def waiting_accept():
        with pg_sessionmaker() as session:
            return accept(session, c).turn

    with ThreadPoolExecutor(1) as pool:
        with pg_engine.begin() as holder:
            holder.execute(
                text("SELECT 1 FROM conversations WHERE id = :c FOR NO KEY UPDATE"), {"c": c}
            )
            future = pool.submit(waiting_accept)
            wait_until_blocked(pg_engine)
            released_at = holder.scalar(text("SELECT clock_timestamp()"))
        turn = future.result(10)
    assert turn.started_at >= released_at


# ---------------------------------------------------------------------------
# Cancelling, finalising, recovering, deleting
# ---------------------------------------------------------------------------


def test_cancel_against_finalise(db, dataset_id, race) -> None:
    """An accepted cancel never ends as completed."""
    c = new_conversation(db, dataset_id)
    seen = Counter()
    for _ in range(40):
        turn = start(db, c)
        cancelled, finished = race(partial(cancel, turn=turn), partial(finalise, turn=turn))
        final = turns.get_turn(db, OWNER, c, turn.turn_id, settings=SETTINGS)
        accepted = cancelled.status == "running"
        assert final.status == finished.status == ("cancelled" if accepted else "completed")
        seen[final.status] += 1
    assert sum(seen.values()) == 40


def test_finalise_against_recovery(db, dataset_id, race) -> None:
    c = new_conversation(db, dataset_id)
    for _ in range(30):
        turn = start(db, c)
        plan = save_plan(db, turn)
        expire_lease(db, turn)
        finished, recovered = race(
            partial(finalise, turn=turn), partial(recover, conversation_id=c)
        )
        final = turns.get_turn(db, OWNER, c, turn.turn_id, settings=SETTINGS)
        if recovered is True:
            assert isinstance(finished, TurnNotActiveError) and final.status == "failed"
        else:
            assert recovered is False and final.status == "completed"
        assert open_work(db, c) == 0
        assert plans.get_plan(db, OWNER, plan.id).status == "failed"


def test_delete_against_accept(db, dataset_id, race) -> None:
    for _ in range(20):
        c = new_conversation(db, dataset_id)
        deleted, accepted = race(
            partial(store.delete_conversation, owner=OWNER, conversation_id=c),
            partial(accept, conversation_id=c),
        )
        if deleted is None:
            assert isinstance(accepted, ConversationNotFoundError)
            assert rows(db, ConversationTurn, c) == []
        else:
            assert isinstance(deleted, TurnInProgressError) and accepted.turn.is_active


def test_deleting_the_dataset_stops_the_runner(pg_client, db, dataset_id, upload_dir, monkeypatch):
    turn = start(db, new_conversation(db, dataset_id))
    plan = save_plan(db, turn)

    def meanwhile(*_args, **_kw):
        assert pg_client.delete(f"/api/v1/datasets/{dataset_id}").status_code == 200
        return RESULT

    monkeypatch.setattr(records, "execute_analysis", meanwhile)
    with pytest.raises(records.AnalysisRecordGoneError):
        run_step(db, dataset_id, provenance(turn, plan), upload_dir)
    with pytest.raises(ConversationNotFoundError):
        finalise(db, turn)
    for model in (Conversation, AnalysisRecord, ToolInvocation):
        assert db.scalars(select(model)).all() == []


# ---------------------------------------------------------------------------
# Deadlocks
# ---------------------------------------------------------------------------


def run_step(session: Session, dataset_id, step, upload_dir):
    return records.submit_analysis(
        session,
        dataset_id,
        DescribeRequest(),
        storage=LocalStorage(upload_dir),
        settings=MANY_SLOTS,
        provenance=step,
    )


def _pause(monkeypatch, module, name: str) -> tuple[threading.Event, threading.Event]:
    """Make ``module.name`` stop, inside its caller's transaction, until told."""
    reached, resume = threading.Event(), threading.Event()
    real = getattr(module, name)

    def paused(*args, **kw):
        reached.set()
        assert resume.wait(10)
        return real(*args, **kw)

    monkeypatch.setattr(module, name, paused)
    return reached, resume


def _interleave(first, second, reached, resume, engine, factory) -> list:
    """Run ``second`` while ``first`` is paused, resuming when it is blocked."""

    def run(function):
        with factory() as session:
            try:
                return function(session)
            except Exception as exc:
                return exc

    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(run, first)
        assert reached.wait(10)
        b = pool.submit(run, second)
        try:
            wait_until_blocked(engine)
        finally:
            resume.set()
        return [a.result(15), b.result(15)]


def test_step_start_and_dataset_deletion_do_not_deadlock(
    db, dataset_id, pg_engine, pg_sessionmaker, monkeypatch
) -> None:
    turn = start(db, new_conversation(db, dataset_id))
    plan = save_plan(db, turn)
    events = _pause(monkeypatch, plans, "_lock_step")  # conversation locked, no record yet

    def begin(s):
        plans.begin_step(
            s,
            provenance(turn, plan),
            record_id=uuid.uuid4(),
            dataset_id=dataset_id,
            arguments=DESCRIBE,
            created_at=turns.db_now(s),
        )

    def delete(s):
        s.delete(s.get(Dataset, dataset_id))
        s.commit()

    assert _interleave(begin, delete, *events, pg_engine, pg_sessionmaker) == [None, None]
    assert rows(db, AnalysisRecord, turn.conversation_id) == []


def test_recovery_and_record_deletion_do_not_deadlock(
    db, dataset_id, upload_dir, pg_engine, pg_sessionmaker, monkeypatch
) -> None:
    turn = start(db, new_conversation(db, dataset_id))
    record_id = run_step(
        db, dataset_id, provenance(turn, save_plan(db, turn)), upload_dir
    ).record_id
    expire_lease(db, turn)
    events = _pause(monkeypatch, plans, "_lock_plan")  # records done, steps still to do
    results = _interleave(
        lambda s: recover(s, turn.conversation_id),
        lambda s: records.delete_analysis(s, record_id),
        *events,
        pg_engine,
        pg_sessionmaker,
    )
    assert results == [True, None]
    assert rows(db, AnalysisRecord, turn.conversation_id) == []


def _server_deadlocks(engine: Engine) -> int:
    """Deadlocks since the database was created (the counter never resets)."""
    engine.dispose()  # sessions report their statistics when they end
    time.sleep(0.2)
    with engine.connect() as conn:
        return conn.scalar(
            text("SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()")
        )


def test_mixed_operations_never_deadlock(
    pg_client, pg_engine, pg_sessionmaker, upload_dir, race, db, monkeypatch
) -> None:
    """All operations at once, in random combinations, on shared rows."""
    monkeypatch.setattr(records, "execute_analysis", lambda *_a, **_k: RESULT)
    deadlocks_before = _server_deadlocks(pg_engine)
    rng = random.Random(7)
    outcomes: Counter[str] = Counter()
    expected = (
        ConversationServiceError,
        records.AnalysisServiceError,
        InvalidTransitionError,  # a step that another thread already ran
        ProvenanceError,
    )

    def delete_dataset(dataset_id):
        def run(s):
            row = s.get(Dataset, dataset_id)
            if row is not None:
                s.delete(row)
                s.commit()

        return run

    def delete_records(conversation_id):
        def run(s):
            for row in rows(s, AnalysisRecord, conversation_id):
                records.delete_analysis(s, row.id)

        return run

    for _ in range(60):
        dataset_id = upload(pg_client)
        work = []
        for stale in (False, True):
            c = new_conversation(db, dataset_id)
            turn = start(db, c)
            plan = save_plan(db, turn, DESCRIBE, DESCRIBE)
            run_step(db, dataset_id, provenance(turn, plan, 1), upload_dir)
            if stale:
                expire_lease(db, turn)
            work += [
                partial(
                    run_step,
                    dataset_id=dataset_id,
                    step=provenance(turn, plan, 2),
                    upload_dir=upload_dir,
                ),
                lambda s, t=turn: finalise(s, t),
                lambda s, c=c: recover(s, c),
                lambda s, c=c: accept(s, c),
                lambda s, t=turn: cancel(s, t),
                lambda s, t=turn: turns.update_progress(s, t, node="n"),
                lambda s, c=c: store.delete_conversation(s, OWNER, c),
                delete_records(c),
            ]
        work.append(lambda s, d=dataset_id: store.create_conversation(s, OWNER, d))
        if rng.random() < 0.5:
            work.append(delete_dataset(dataset_id))
        rng.shuffle(work)
        for result in race(*work):
            assert not (isinstance(result, BaseException) and is_deadlock(result))
            if isinstance(result, Exception):
                assert isinstance(result, expected), repr(result)
                outcomes["refused"] += 1
            else:
                outcomes["done"] += 1
    assert outcomes["done"] > 300 and outcomes["refused"] > 100

    # Some failures are handled inside the services, so ask the server as well.
    assert _server_deadlocks(pg_engine) == deadlocks_before
    with pg_engine.connect() as conn:
        orphans = conn.scalar(
            text(
                "SELECT count(*) FROM tool_invocations i JOIN analysis_records r "
                "ON r.id = i.analysis_record_id WHERE r.conversation_id <> i.conversation_id"
            )
        )
    assert orphans == 0
