"""
Token accounting and the shared daily token budget.

The budget is global in Phase 3 and per guest/user in Phase 7.  It is backed
by a :class:`UsageLedger`.  M2 ships :class:`InMemoryUsageLedger` (per
process, reset on restart); M3 adds a ledger backed by the
``llm_usage_daily`` table so the budget survives restarts and conversation
deletion (decision Q17).
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Protocol

from app.services.llm.base import LLMUsage
from app.services.llm.errors import LLMBudgetExceededError

CHARS_PER_TOKEN_ESTIMATE = 4


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN_ESTIMATE) if text else 0


def utc_now() -> datetime:
    return datetime.now(UTC)


class UsageLedger(Protocol):
    def tokens_used(self, day: date) -> int: ...

    def record(self, day: date, usage: LLMUsage) -> None: ...


class InMemoryUsageLedger:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tokens: dict[date, int] = {}

    def tokens_used(self, day: date) -> int:
        with self._lock:
            return self._tokens.get(day, 0)

    def record(self, day: date, usage: LLMUsage) -> None:
        with self._lock:
            self._tokens[day] = self._tokens.get(day, 0) + usage.total_tokens


class DailyTokenBudget:
    """Checks and records usage against ``limit`` tokens per UTC day (0 = unlimited)."""

    def __init__(
        self,
        limit: int,
        ledger: UsageLedger,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self.limit = limit
        self._ledger = ledger
        self._now = now

    def check(self) -> None:
        if self.limit <= 0:
            return
        current = self._now()
        if self._ledger.tokens_used(current.date()) >= self.limit:
            next_midnight = datetime.combine(
                current.date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC
            )
            raise LLMBudgetExceededError(
                retry_after=max((next_midnight - current).total_seconds(), 0.0)
            )

    def record(self, usage: LLMUsage) -> None:
        self._ledger.record(self._now().date(), usage)
