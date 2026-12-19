"""
The stored LLM budget: the limit under concurrency, exact totals, and every
point where reserving or settling can fail.
"""

import random
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session, sessionmaker

from app.main import app
from app.models import LlmUsageDaily
from app.services.conversation import store
from app.services.conversation.llm_audit import LlmCallReport, record_llm_call
from app.services.llm import factory as llm_factory
from app.services.llm.base import LLMUsage
from app.services.llm.errors import LLMBudgetExceededError, LLMBudgetUnavailableError
from app.services.llm.ledger import PostgresUsageLedger
from app.services.llm.usage import DailyTokenBudget, DayUsage, InMemoryUsageLedger
from app.services.ownership import resolve_owner
from tests.conversation_helpers import (
    OWNER,
    cancel,
    finalise,
    new_conversation,
    start,
    upload,
)
from tests.unit.test_llm_provider import Harness, ok

pytestmark = pytest.mark.postgres

DAY = date(2026, 12, 19)
NOON = datetime(2026, 12, 19, 12, tzinfo=UTC)
USED = LLMUsage(prompt_tokens=11, completion_tokens=4)


class FlakySession(Session):
    """Fails at the next points listed in ``faults`` (class-wide, in order):

    - ``lost``: the connection dies before COMMIT reaches the server;
    - ``no_reply``: COMMIT is applied but its reply never arrives;
    - ``None``: no fault.
    """

    faults: deque[str | None] = deque()

    def commit(self) -> None:
        fault = self.faults.popleft() if self.faults else None
        if fault == "lost":
            pid = self.scalar(text("SELECT pg_backend_pid()"))
            with self.get_bind().connect() as other:
                other.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
        super().commit()
        if fault == "no_reply":
            raise OperationalError("COMMIT", {}, Exception("server closed the connection"))


@pytest.fixture
def faults():
    FlakySession.faults = deque()
    yield FlakySession.faults
    assert not FlakySession.faults, "a planned fault was not reached"


@pytest.fixture
def ledger(pg_engine: Engine, faults) -> PostgresUsageLedger:
    made = PostgresUsageLedger(lambda: sessionmaker(bind=pg_engine, class_=FlakySession))
    made._cleaned_on = DAY  # the clean-up has its own tests
    return made


def budget(ledger, limit: int = 0) -> DailyTokenBudget:
    return DailyTokenBudget(limit, ledger, now=lambda: NOON, owner=resolve_owner())


def stored(engine: Engine, day: date = DAY, scope: str = "global") -> DayUsage:
    columns = [getattr(LlmUsageDaily, name) for name in vars(DayUsage())]
    with engine.connect() as conn:
        row = conn.execute(
            select(*columns).where(LlmUsageDaily.usage_date == day, LlmUsageDaily.scope == scope)
        ).first()
    return DayUsage(*row) if row else DayUsage()


# ---------------------------------------------------------------------------
# Totals and the limit
# ---------------------------------------------------------------------------


def test_same_totals_as_the_in_memory_ledger(ledger, pg_engine) -> None:
    rng, memory = random.Random(3), InMemoryUsageLedger()
    pairs = []
    for n in range(60):
        tokens, first = rng.randint(1, 500), n % 3 == 0
        pairs.append([budget(x).reserve(tokens, first_request=first) for x in (ledger, memory)])
        if rng.random() < 0.8:
            closing = rng.choice(["settle", "release", "retain"])
            args = [USED] if closing == "settle" else []
            for x, reservation in zip((ledger, memory), pairs.pop(), strict=True):
                getattr(x, closing)(reservation, *args)
    assert stored(pg_engine) == memory.usage(DAY) == stored(pg_engine, scope="guest")
    assert stored(pg_engine).reserved_tokens > 0  # some are still open


def test_concurrent_reservations_never_exceed_the_limit(ledger, pg_engine) -> None:
    b = budget(ledger, 100_000)

    def one(_: int) -> bool:
        try:
            b.reserve(3_000, first_request=True)
        except LLMBudgetExceededError:
            return False
        return True

    with ThreadPoolExecutor(14) as pool:
        assert sum(pool.map(one, range(50))) == 33
    assert stored(pg_engine) == DayUsage(reserved_tokens=99_000, calls=33, http_requests=33)


def test_concurrent_mixed_outcomes_add_up(ledger, pg_engine) -> None:
    b = budget(ledger)

    def one(n: int) -> None:
        r = b.reserve(100, first_request=True)
        [lambda: b.settle(r, USED), lambda: b.release(r), lambda: b.retain(r), lambda: None][
            n % 4
        ]()

    with ThreadPoolExecutor(14) as pool:
        list(pool.map(one, range(200)))
    expected = DayUsage(
        input_tokens=550,
        output_tokens=200,
        retained_tokens=5_000,
        reserved_tokens=5_000,
        calls=200,
        http_requests=150,
    )
    assert stored(pg_engine) == stored(pg_engine, scope="guest") == expected


def test_refusal_changes_nothing_and_says_how_long_to_wait(ledger, pg_engine) -> None:
    b = budget(ledger, 100)
    r = b.reserve(90, first_request=True)
    with pytest.raises(LLMBudgetExceededError) as busy:
        b.reserve(20, first_request=True)
    b.retain(r)
    with pytest.raises(LLMBudgetExceededError) as exhausted:
        b.reserve(20, first_request=True)
    assert (busy.value.retry_after, exhausted.value.retry_after) == (5.0, 12 * 3600)
    assert stored(pg_engine) == DayUsage(retained_tokens=90, calls=1, http_requests=1)


def test_limit_survives_a_restart_and_deletion(
    ledger, pg_engine, pg_client, pg_sessionmaker, pg_url
):
    b = budget(ledger, 100)
    b.settle(b.reserve(90, first_request=True), LLMUsage(prompt_tokens=90))
    with pg_sessionmaker() as db:
        dataset_id = upload(pg_client)
        c = new_conversation(db, dataset_id)
        finalise(db, start(db, c))
        store.delete_conversation(db, OWNER, c)
    assert pg_client.delete(f"/api/v1/datasets/{dataset_id}").status_code == 200
    engine = create_engine(pg_url)  # a new process
    restarted = PostgresUsageLedger(lambda: sessionmaker(bind=engine))
    with pytest.raises(LLMBudgetExceededError):
        budget(restarted, 100).reserve(20, first_request=True)
    engine.dispose()


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------

CLOSED = {
    "settle": DayUsage(input_tokens=11, output_tokens=4, calls=1, http_requests=1),
    "release": DayUsage(calls=1),
    "retain": DayUsage(retained_tokens=100, calls=1, http_requests=1),
}
OPEN = DayUsage(reserved_tokens=100, calls=1, http_requests=1)


@pytest.mark.parametrize("closing", list(CLOSED))
@pytest.mark.parametrize("fault", ["lost", "no_reply"])
def test_failed_closing_is_stored_exactly_once(ledger, pg_engine, faults, closing, fault) -> None:
    b = budget(ledger)
    # Another request in flight: without it, the check that enough is reserved
    # would hide a closing that is stored twice.
    other = b.reserve(500, first_request=False)
    r = b.reserve(100, first_request=True)
    faults.append(fault)
    args = [USED] if closing == "settle" else []
    getattr(b, closing)(r, *args)  # does not raise: the LLM's answer is kept
    expected = replace(
        CLOSED[closing], reserved_tokens=500, http_requests=CLOSED[closing].http_requests + 1
    )
    if fault == "no_reply":
        assert stored(pg_engine) == expected
    else:
        assert stored(pg_engine) == DayUsage(reserved_tokens=600, calls=1, http_requests=2)
    for _ in range(3):  # repeating the recovery is harmless
        ledger.resolve_pending()
        assert stored(pg_engine) == stored(pg_engine, scope="guest") == expected
    assert not ledger._unresolved
    b.release(other)
    assert stored(pg_engine) == CLOSED[closing]


def test_closing_can_fail_more_than_once(ledger, pg_engine, faults) -> None:
    b = budget(ledger)
    r = b.reserve(100, first_request=True)
    faults.extend(["lost", "lost"])
    b.settle(r, USED)
    ledger.resolve_pending()
    assert stored(pg_engine) == OPEN
    b.reserve(7, first_request=True)  # resolves it first
    assert stored(pg_engine) == DayUsage(11, 4, reserved_tokens=7, calls=2, http_requests=2)


@pytest.mark.parametrize("fault", ["lost", "no_reply"])
def test_unclear_reservation_sends_nothing_and_is_released(ledger, pg_engine, faults, fault):
    faults.append(fault)
    with pytest.raises(LLMBudgetUnavailableError):
        budget(ledger).reserve(100, first_request=True)
    ledger.resolve_pending()
    row = stored(pg_engine)
    assert (row.counted_tokens, row.http_requests) == (0, 0)
    assert not ledger._unresolved


@pytest.mark.parametrize("status", [None, "in progress"])
def test_unverifiable_closing_is_never_repeated(
    ledger, pg_engine, faults, monkeypatch, status
) -> None:
    b = budget(ledger)
    r = b.reserve(100, first_request=True)
    faults.append("lost")
    b.settle(r, USED)
    monkeypatch.setattr(ledger, "_transaction_status", lambda _id: status)
    ledger.resolve_pending()
    assert stored(pg_engine) == OPEN  # still counted in full
    assert len(ledger._unresolved) == (1 if status else 0)  # "in progress" is asked again


def test_server_answers_for_unknown_transactions(ledger) -> None:
    assert ledger._transaction_status("99999999999999") is None


def test_no_database_means_no_request(pg_engine) -> None:
    unreachable = create_engine("postgresql+psycopg2://u:secret-pw@127.0.0.1:1/none")
    down = PostgresUsageLedger(lambda: sessionmaker(bind=unreachable))
    h = Harness([ok()], budget=DailyTokenBudget(0, down))  # even without a limit
    with pytest.raises(LLMBudgetUnavailableError) as failed:
        h.run()
    assert h.recorder.requests == []
    assert "secret" not in str(failed.value)


def test_exhausted_pool_while_closing(ledger, pg_engine, monkeypatch) -> None:
    b = budget(ledger)
    r = b.reserve(100, first_request=True)
    real = ledger._session_factory

    def exhausted():
        raise PoolTimeoutError("QueuePool limit reached")

    monkeypatch.setattr(ledger, "_session_factory", exhausted)
    b.settle(r, USED)
    assert stored(pg_engine) == OPEN
    monkeypatch.setattr(ledger, "_session_factory", real)
    ledger.resolve_pending()
    assert stored(pg_engine) == CLOSED["settle"]


def test_shutdown_stores_what_is_pending(ledger, pg_engine, faults, monkeypatch) -> None:
    b = budget(ledger)
    r = b.reserve(100, first_request=True)
    faults.append("lost")
    b.settle(r, USED)
    monkeypatch.setattr(llm_factory, "_shared_ledger", ledger)
    with TestClient(app):
        assert stored(pg_engine) == OPEN
    assert stored(pg_engine) == CLOSED["settle"]


# ---------------------------------------------------------------------------
# Day boundary
# ---------------------------------------------------------------------------


def test_past_days_are_cleaned_up_and_late_closings_ignored(ledger, pg_engine) -> None:
    reservations = {}
    for age in (0, 1, 2, 5):
        day = DAY - timedelta(days=age)
        b = DailyTokenBudget(
            0, ledger, now=lambda age=age: NOON - timedelta(days=age), owner=resolve_owner()
        )
        ledger._cleaned_on = day
        reservations[age] = b.reserve(100, first_request=True)
    ledger._cleaned_on = None
    budget(ledger).reserve(1, first_request=True)  # the first request of the day cleans up

    assert stored(pg_engine, DAY - timedelta(days=1)) == OPEN  # could still be in flight
    for age in (2, 5):
        day = DAY - timedelta(days=age)
        assert stored(pg_engine, day) == stored(pg_engine, day, "guest") == CLOSED["retain"]

    ledger.settle(reservations[2], USED)  # far too late: already retained
    ledger.settle(reservations[1], USED)  # on time, and charged to its own day
    assert stored(pg_engine, DAY - timedelta(days=2)) == CLOSED["retain"]
    assert stored(pg_engine, DAY - timedelta(days=1)) == CLOSED["settle"]
    assert not ledger._unresolved


# ---------------------------------------------------------------------------
# With a turn
# ---------------------------------------------------------------------------


def test_cancel_during_an_llm_request(ledger, pg_engine, pg_client, pg_sessionmaker) -> None:
    """No transaction is open while the request is in flight; the cancelled
    answer is discarded but its tokens are counted."""
    seen = {}
    with pg_sessionmaker() as db:
        turn = start(db, new_conversation(db, upload(pg_client)))

        def respond(_request: httpx2.Request) -> httpx2.Response:
            with pg_engine.connect() as probe:
                seen["open"] = probe.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                        " AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'"
                    )
                )
            seen["reserved"] = stored(pg_engine).reserved_tokens
            with pg_sessionmaker() as other:
                assert cancel(other, turn).cancel_requested
            return ok()

        h = Harness([respond], budget=budget(ledger))
        result = h.run()
        report = LlmCallReport.of(h.provider, result, purpose="plan", prompt_version="v1")
        assert isinstance(record_llm_call(pg_sessionmaker, turn, report), uuid.UUID)
        assert finalise(db, turn).status == "cancelled"
    assert seen["open"] == 0 and seen["reserved"] > 2000
    assert stored(pg_engine) == CLOSED["settle"]
