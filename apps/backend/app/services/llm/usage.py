"""
Token accounting and the shared daily token budget (decisions M3.1-D3, D4).

Every HTTP request reserves its worst case before it is sent, and the
reservation is then closed exactly once:

- **settle** - the provider reported usage: count that instead;
- **release** - the request certainly never reached the provider;
- **retain** - anything else: keep counting the reservation, because the
  provider may have charged for it.

The limit is global in Phase 3; the owner's row only records.  The application
uses :class:`~app.services.llm.ledger.PostgresUsageLedger`.
:class:`InMemoryUsageLedger` follows the same rules without a database, for
tests and standalone provider checks.  It is only used when passed explicitly.
"""

from __future__ import annotations

import json
import math
import threading
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Protocol

from app.models.llm_usage import GLOBAL_SCOPE_ID, UsageScope
from app.services.llm.base import LLMMessage, LLMUsage
from app.services.llm.errors import LLMBudgetExceededError
from app.services.ownership import OwnerContext

CHARS_PER_TOKEN_ESTIMATE = 4
# More cautious than the figure above, because it protects the budget.
BYTES_PER_TOKEN_RESERVED = 3
# Retry-After when only requests in flight are in the way.
BUSY_RETRY_AFTER_SECONDS = 5.0


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN_ESTIMATE) if text else 0


def reservation_tokens(
    messages: Sequence[LLMMessage], response_format: object, max_output_tokens: int
) -> int:
    """The most one request should use: its estimated input plus all its output."""
    sent = json.dumps([[m.model_dump() for m in messages], response_format], ensure_ascii=False)
    size = len(sent.encode(errors="replace"))
    return math.ceil(size / BYTES_PER_TOKEN_RESERVED) + max_output_tokens


def utc_now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Reservations
# ---------------------------------------------------------------------------


class ReservationRefusedError(Exception):
    """The limit leaves no room.  ``exhausted``: not even once requests in
    flight are finished."""

    def __init__(self, *, exhausted: bool) -> None:
        super().__init__("token budget")
        self.exhausted = exhausted


@dataclass(frozen=True)
class Closing:
    """Changes that close a reservation.  ``reserved_tokens`` always falls by the
    reserved amount, so a token is never in two columns."""

    input_tokens: int = 0
    output_tokens: int = 0
    retained_tokens: int = 0
    http_requests: int = 0


@dataclass
class Reservation:
    """One HTTP request's claim on the budget of the day it was made."""

    day: date
    tokens: int
    owner: OwnerContext | None
    _closed: bool = field(default=False, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def mark_closed(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("The reservation is already closed.")
            self._closed = True


def budget_scopes(owner: OwnerContext | None) -> list[tuple[str, uuid.UUID]]:
    """The rows one reservation changes, always in this order.  They describe the
    same tokens: never add them together."""
    scopes = [(UsageScope.GLOBAL, GLOBAL_SCOPE_ID)]
    if owner is not None:
        scopes.append((UsageScope.GUEST if owner.kind == "guest" else UsageScope.USER, owner.id))
    return scopes


class UsageLedger(Protocol):
    def reserve(
        self,
        day: date,
        tokens: int,
        *,
        owner: OwnerContext | None,
        limit: int,
        first_request: bool,
    ) -> Reservation:
        """Reserve, or raise ``ReservationRefusedError`` (``limit`` 0: unlimited)."""
        ...

    # Closing never fails: the LLM has answered, so its result must not be lost.
    def settle(self, reservation: Reservation, usage: LLMUsage) -> None: ...

    def release(self, reservation: Reservation) -> None: ...

    def retain(self, reservation: Reservation) -> None: ...


class BaseUsageLedger(ABC):
    """The closing rules, shared by both ledgers."""

    def settle(self, reservation: Reservation, usage: LLMUsage) -> None:
        self._close_once(
            reservation,
            Closing(input_tokens=usage.prompt_tokens, output_tokens=usage.completion_tokens),
        )

    def release(self, reservation: Reservation) -> None:
        self._close_once(reservation, Closing(http_requests=-1))

    def retain(self, reservation: Reservation) -> None:
        self._close_once(reservation, Closing(retained_tokens=reservation.tokens))

    def _close_once(self, reservation: Reservation, closing: Closing) -> None:
        reservation.mark_closed()
        self._close(reservation, closing)

    @abstractmethod
    def _close(self, reservation: Reservation, closing: Closing) -> None: ...


@dataclass
class DayUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    retained_tokens: int = 0
    reserved_tokens: int = 0
    calls: int = 0
    http_requests: int = 0

    @property
    def counted_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.retained_tokens + self.reserved_tokens


class InMemoryUsageLedger(BaseUsageLedger):
    """Per process and lost on exit: never a substitute for the stored budget."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._days: dict[tuple[date, str, uuid.UUID], DayUsage] = {}

    def usage(self, day: date, owner: OwnerContext | None = None) -> DayUsage:
        """A copy of the global row, or of ``owner``'s row."""
        with self._lock:
            row = self._days.get((day, *budget_scopes(owner)[-1]), DayUsage())
            return DayUsage(**vars(row))

    def tokens_used(self, day: date) -> int:
        return self.usage(day).counted_tokens

    def reserve(
        self,
        day: date,
        tokens: int,
        *,
        owner: OwnerContext | None,
        limit: int,
        first_request: bool,
    ) -> Reservation:
        with self._lock:
            rows = [self._days.setdefault((day, *s), DayUsage()) for s in budget_scopes(owner)]
            used = rows[0]
            if limit > 0 and used.counted_tokens + tokens > limit:
                without_open = used.counted_tokens - used.reserved_tokens
                raise ReservationRefusedError(exhausted=without_open + tokens > limit)
            for row in rows:
                row.reserved_tokens += tokens
                row.http_requests += 1
                row.calls += first_request
        return Reservation(day, tokens, owner)

    def _close(self, reservation: Reservation, closing: Closing) -> None:
        with self._lock:
            for scope in budget_scopes(reservation.owner):
                row = self._days[(reservation.day, *scope)]
                row.reserved_tokens -= reservation.tokens
                for name, change in vars(closing).items():
                    setattr(row, name, getattr(row, name) + change)


class DailyTokenBudget:
    """``limit`` tokens per UTC day (0 = unlimited, but still recorded)."""

    def __init__(
        self,
        limit: int,
        ledger: UsageLedger,
        now: Callable[[], datetime] = utc_now,
        owner: OwnerContext | None = None,
    ) -> None:
        self.limit = limit
        self._ledger = ledger
        self._now = now
        self._owner = owner

    def reserve(self, tokens: int, *, first_request: bool) -> Reservation:
        """Raises ``LLMBudgetExceededError``, or ``LLMBudgetUnavailableError`` if usage
        cannot be recorded.  In both cases the request must not be sent."""
        current = self._now()
        try:
            return self._ledger.reserve(
                current.date(),
                tokens,
                owner=self._owner,
                limit=self.limit,
                first_request=first_request,
            )
        except ReservationRefusedError as refused:
            retry_after = BUSY_RETRY_AFTER_SECONDS
            if refused.exhausted:
                midnight = datetime.combine(
                    current.date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC
                )
                retry_after = max((midnight - current).total_seconds(), 0.0)
            raise LLMBudgetExceededError(retry_after=retry_after) from None

    def settle(self, reservation: Reservation, usage: LLMUsage) -> None:
        self._ledger.settle(reservation, usage)

    def release(self, reservation: Reservation) -> None:
        self._ledger.release(reservation)

    def retain(self, reservation: Reservation) -> None:
        self._ledger.retain(reservation)
