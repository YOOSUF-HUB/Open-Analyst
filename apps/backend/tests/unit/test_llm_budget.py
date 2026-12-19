"""Reservation rules, with the in-memory ledger.  The stored ledger follows the
same rules: tests/postgres/test_usage_ledger.py."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.services.llm import factory
from app.services.llm.base import CallAccounting, LLMMessage, LLMUsage
from app.services.llm.errors import LLMBudgetExceededError, LLMError, LLMTimeoutError
from app.services.llm.fake import FakeProvider
from app.services.llm.ledger import PostgresUsageLedger
from app.services.llm.usage import (
    DailyTokenBudget,
    DayUsage,
    InMemoryUsageLedger,
    reservation_tokens,
)
from app.services.ownership import OwnerContext, resolve_owner

DAY = date(2026, 12, 19)
NOON = datetime(2026, 12, 19, 12, tzinfo=UTC)


def budget(limit: int, ledger: InMemoryUsageLedger, **kw) -> DailyTokenBudget:
    return DailyTokenBudget(limit, ledger, now=lambda: NOON, **kw)


@pytest.mark.parametrize("second", ["settle", "release", "retain"])
def test_a_reservation_closes_once(second: str) -> None:
    ledger = InMemoryUsageLedger()
    b = budget(0, ledger)
    r = b.reserve(100, first_request=True)
    b.retain(r)
    args = (r, LLMUsage(prompt_tokens=1)) if second == "settle" else (r,)
    with pytest.raises(RuntimeError, match="already closed"):
        getattr(b, second)(*args)
    assert ledger.usage(DAY) == DayUsage(retained_tokens=100, calls=1, http_requests=1)


def test_global_and_owner_rows_describe_the_same_tokens() -> None:
    ledger = InMemoryUsageLedger()
    user = OwnerContext(kind="user", user_id=uuid.uuid4())
    for owner in (resolve_owner(), user):
        b = budget(0, ledger, owner=owner)
        b.settle(b.reserve(50, first_request=True), LLMUsage(prompt_tokens=7, completion_tokens=3))
    assert ledger.usage(DAY) == DayUsage(14, 6, calls=2, http_requests=2)
    assert ledger.usage(DAY, user) == DayUsage(7, 3, calls=1, http_requests=1)


def test_refusal_says_how_long_to_wait() -> None:
    b = budget(100, InMemoryUsageLedger())
    open_request = b.reserve(90, first_request=True)
    with pytest.raises(LLMBudgetExceededError) as busy:
        b.reserve(20, first_request=True)
    assert busy.value.retry_after == 5.0  # frees up when the request ends
    b.retain(open_request)
    with pytest.raises(LLMBudgetExceededError) as exhausted:
        b.reserve(20, first_request=True)
    assert exhausted.value.retry_after == 12 * 3600


def test_reservation_closes_on_the_day_it_was_made() -> None:
    ledger = InMemoryUsageLedger()
    now = [datetime(2026, 12, 19, 23, 59, 59, tzinfo=UTC)]
    b = DailyTokenBudget(0, ledger, now=lambda: now[0])
    first = b.reserve(100, first_request=True)
    now[0] = datetime(2026, 12, 20, 0, 0, 5, tzinfo=UTC)
    b.retain(first)
    b.settle(b.reserve(100, first_request=False), LLMUsage(prompt_tokens=9))
    assert ledger.usage(DAY) == DayUsage(retained_tokens=100, calls=1, http_requests=1)
    assert ledger.usage(date(2026, 12, 20)) == DayUsage(input_tokens=9, http_requests=1)


def test_concurrent_reservations_stay_within_the_limit() -> None:
    ledger = InMemoryUsageLedger()
    b = budget(100_000, ledger)

    def one(_: int) -> bool:
        try:
            b.reserve(3_000, first_request=True)
        except LLMBudgetExceededError:
            return False
        return True

    with ThreadPoolExecutor(20) as pool:
        assert sum(pool.map(one, range(50))) == 33


def test_reservation_estimate_counts_bytes_schema_and_output() -> None:
    ascii_, wide = (
        reservation_tokens([LLMMessage(role="user", content=c * 300)], None, 0) for c in "aé"
    )
    assert ascii_ >= 100 and wide >= 200
    schema = {"type": "json_schema", "json_schema": {"x": "y" * 300}}
    with_schema = reservation_tokens([LLMMessage(role="user", content="a" * 300)], schema, 50)
    assert with_schema >= ascii_ + 150


def test_the_application_default_is_the_stored_ledger(monkeypatch) -> None:
    def no_database():
        raise AssertionError("building a provider must not connect")

    monkeypatch.setattr(factory, "_shared_ledger", PostgresUsageLedger(no_database))
    settings = Settings(
        _env_file=None, llm_provider="groq", groq_api_key="k", groq_model="some/model"
    )
    provider = factory.create_provider(settings, owner=resolve_owner())
    assert provider._budget._ledger is factory._shared_ledger
    assert provider._budget._owner == resolve_owner()
    mine = InMemoryUsageLedger()
    assert factory.create_provider(settings, ledger=mine)._budget._ledger is mine
    factory.settle_pending_usage()  # nothing pending: does not connect either


@pytest.mark.parametrize(
    "bad",
    [
        {"requests": 2},
        {"unknown_requests": 1, "requests": 2},  # unknown, but nothing retained
        {"retained_tokens": 5},
        {"reported_requests": 0, "requests": 0},  # tokens nobody reported
    ],
)
def test_accounting_must_add_up(bad: dict) -> None:
    good = {
        "attempts": 1,
        "requests": 1,
        "reported_requests": 1,
        "unknown_requests": 0,
        "input_tokens": 5,
        "output_tokens": 1,
        "retained_tokens": 0,
        "latency_ms": 1,
    }
    CallAccounting(**good)
    with pytest.raises(ValidationError):
        CallAccounting(**good | bad)


def test_every_error_class_has_its_own_code() -> None:
    codes = [c.code for c in (LLMError, *LLMError.__subclasses__())]
    assert len(set(codes)) == len(codes)


def test_fake_provider_reports_accounting() -> None:
    fake = FakeProvider([LLMMessage(role="user", content="x"), LLMTimeoutError()])
    result = fake.generate_structured([], LLMMessage, purpose="p", timeout_s=1)
    assert result.accounting.reported_requests == 1
    with pytest.raises(LLMTimeoutError) as failed:
        fake.generate_structured([], LLMMessage, purpose="p", timeout_s=1)
    assert failed.value.accounting.unknown_requests == 1
