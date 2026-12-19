"""
The stored token budget: ``llm_usage_daily`` (M3.1 design §7).

Reserving and closing are short transactions of their own, separate from
conversation transactions and never open while a request is in flight.  The
``global`` row is always locked before the owner's row.

Failures
--------
Reserving: nothing may be sent (``LLMBudgetUnavailableError``).

Closing: the LLM's answer is kept, the amount stays in ``reserved_tokens`` and
so keeps counting, and the same closing is tried again before the next
reservation and at shutdown.  It is repeated only if the first attempt
certainly changed nothing.  If the connection was lost during COMMIT, the
transaction id tells what happened (``pg_xact_status``); if even that is
unknown, it is never repeated.

After a crash the open reservations of that day cannot be told apart from
others, and simply keep counting.  On days that are safely over, the remaining
``reserved_tokens`` are moved to ``retained_tokens``.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TypeVar

from sqlalchemy import Table, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DataError, IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.database import get_session_factory
from app.models.llm_usage import LlmUsageDaily
from app.services.llm.errors import LLMBudgetUnavailableError
from app.services.llm.usage import (
    BaseUsageLedger,
    Closing,
    Reservation,
    ReservationRefusedError,
    budget_scopes,
)
from app.services.ownership import OwnerContext

logger = logging.getLogger(__name__)

T = TypeVar("T")

_usage: Table = LlmUsageDaily.__table__  # type: ignore[assignment]
_RELEASE = Closing(http_requests=-1)
# A day is "safely over" when no request made on it can still be in flight.
_CLEANUP_AFTER_DAYS = 2


class _CommitUnclearError(Exception):
    """The connection failed during COMMIT: it may or may not have happened."""

    def __init__(self, transaction_id: str) -> None:
        super().__init__("commit result unknown")
        self.transaction_id = transaction_id


@dataclass
class _Unresolved:
    """A closing that still has to be stored."""

    reservation: Reservation
    closing: Closing
    # Set while the result of a COMMIT is unknown.
    transaction_id: str | None = None
    # The unclear COMMIT made the reservation, rather than closing it.
    while_reserving: bool = False


class PostgresUsageLedger(BaseUsageLedger):
    def __init__(
        self, session_factory: Callable[[], sessionmaker[Session]] = get_session_factory
    ) -> None:
        # Called on first use, so creating a ledger does not touch the database.
        self._session_factory = session_factory
        self._lock = threading.Lock()
        self._unresolved: deque[_Unresolved] = deque()
        self._cleaned_on: date | None = None

    # -- reserving ---------------------------------------------------------

    def reserve(
        self,
        day: date,
        tokens: int,
        *,
        owner: OwnerContext | None,
        limit: int,
        first_request: bool,
    ) -> Reservation:
        self.resolve_pending()
        self._clean_up_past_days(day)
        reservation = Reservation(day, tokens, owner)
        try:
            self._commit(lambda db: _reserve(db, reservation, limit, first_request))
        except _CommitUnclearError as exc:
            # Nothing is sent.  If the reservation exists after all, release it.
            reservation.mark_closed()
            self._keep(_Unresolved(reservation, _RELEASE, exc.transaction_id, True))
            raise LLMBudgetUnavailableError() from None
        except SQLAlchemyError as exc:
            logger.error("LLM usage could not be reserved: %s", type(exc).__name__)
            raise LLMBudgetUnavailableError() from None
        return reservation

    # -- closing -----------------------------------------------------------

    def _close(self, reservation: Reservation, closing: Closing) -> None:
        item = _Unresolved(reservation, closing)
        if not self._try_close(item):
            logger.error(
                "LLM usage of a request is not settled yet: day=%s reserved=%d",
                reservation.day,
                reservation.tokens,
            )
            self._keep(item)

    def _try_close(self, item: _Unresolved) -> bool:
        """``False``: still unresolved; ``item`` says what is known."""
        try:
            stored = self._commit(lambda db: _close(db, item.reservation, item.closing))
        except _CommitUnclearError as exc:
            item.transaction_id = exc.transaction_id
            return False
        except (IntegrityError, DataError) as exc:
            # Repeating cannot help.  The reservation keeps counting.
            logger.error("LLM usage was rejected by the database: %s", type(exc).__name__)
            return True
        except SQLAlchemyError as exc:
            logger.warning("LLM usage could not be stored: %s", type(exc).__name__)
            return False
        if not stored:
            # Its day was cleaned up meanwhile: the amount is already retained.
            logger.warning("LLM reservation of %s was already retained", item.reservation.day)
        return True

    # -- recovery ----------------------------------------------------------

    def _keep(self, item: _Unresolved) -> None:
        with self._lock:
            self._unresolved.append(item)

    def resolve_pending(self) -> None:
        """Store closings that failed earlier.  Never raises; what still cannot be
        stored is kept, and its reservation keeps counting."""
        with self._lock:
            items, self._unresolved = self._unresolved, deque()
        while items:
            if not self._resolve(items[0]):
                break  # the database is still unavailable: keep the rest too
            items.popleft()
        if items:
            with self._lock:
                self._unresolved.extend(items)

    def _resolve(self, item: _Unresolved) -> bool:
        if item.transaction_id is not None:
            try:
                status = self._transaction_status(item.transaction_id)
            except SQLAlchemyError:
                return False
            if status == "in progress":
                return False
            if status is None:
                logger.error(
                    "An LLM usage update cannot be verified and is not repeated: day=%s "
                    "reserved=%d",
                    item.reservation.day,
                    item.reservation.tokens,
                )
                return True
            # A reservation that was made must be released; a closing that was
            # not stored must be repeated.  Otherwise there is nothing to do.
            if (status == "committed") != item.while_reserving:
                return True
            item.transaction_id, item.while_reserving = None, False
        return self._try_close(item)

    def _transaction_status(self, transaction_id: str) -> str | None:
        with self._session_factory()() as db:
            try:
                return db.scalar(
                    text("SELECT pg_xact_status(CAST(:id AS xid8))"), {"id": transaction_id}
                )
            except DataError:  # an id this server does not know
                return None

    def _clean_up_past_days(self, today: date) -> None:
        if self._cleaned_on == today:
            return
        try:
            self._commit(lambda db: _retain_past_days(db, today))
            self._cleaned_on = today
        except (SQLAlchemyError, _CommitUnclearError) as exc:
            logger.warning("LLM usage clean-up failed: %s", type(exc).__name__)

    # -- transactions ------------------------------------------------------

    def _commit(self, work: Callable[[Session], T]) -> T:
        """Run ``work`` in one transaction.

        Raises ``_CommitUnclearError`` only if COMMIT itself failed.  Any other
        exception means that nothing was changed.
        """
        with self._session_factory()() as db:
            result = work(db)
            transaction_id = db.scalar(text("SELECT pg_current_xact_id()::text"))
            try:
                db.commit()
            except SQLAlchemyError as exc:
                raise _CommitUnclearError(transaction_id) from exc
            return result


def _row(day: date, scope: tuple[str, object]):
    return (
        (_usage.c.usage_date == day)
        & (_usage.c.scope == scope[0])
        & (_usage.c.scope_id == scope[1])
    )


def _reserve(db: Session, reservation: Reservation, limit: int, first_request: bool) -> None:
    c, tokens = _usage.c, reservation.tokens
    settled = c.input_tokens + c.output_tokens + c.retained_tokens
    for number, scope in enumerate(budget_scopes(reservation.owner)):
        row = _row(reservation.day, scope)
        db.execute(
            insert(_usage)
            .values(usage_date=reservation.day, scope=scope[0], scope_id=scope[1])
            .on_conflict_do_nothing()
        )
        change = (
            update(_usage)
            .where(row)
            .values(
                reserved_tokens=c.reserved_tokens + tokens,
                http_requests=c.http_requests + 1,
                calls=c.calls + int(first_request),
                updated_at=func.now(),
            )
        )
        if number == 0 and limit > 0:
            # One statement: PostgreSQL re-checks it after waiting for the row.
            change = change.where(settled + c.reserved_tokens + tokens <= limit)
        if db.execute(change).rowcount == 0:
            used = db.scalar(select(settled).where(row))
            raise ReservationRefusedError(exhausted=used + tokens > limit)


def _close(db: Session, reservation: Reservation, closing: Closing) -> bool:
    c, tokens = _usage.c, reservation.tokens
    for scope in budget_scopes(reservation.owner):
        changed = db.execute(
            update(_usage)
            .where(_row(reservation.day, scope), c.reserved_tokens >= tokens)
            .values(
                reserved_tokens=c.reserved_tokens - tokens,
                input_tokens=c.input_tokens + closing.input_tokens,
                output_tokens=c.output_tokens + closing.output_tokens,
                retained_tokens=c.retained_tokens + closing.retained_tokens,
                http_requests=c.http_requests + closing.http_requests,
                updated_at=func.now(),
            )
        ).rowcount
        if not changed:
            db.rollback()
            return False
    return True


def _retain_past_days(db: Session, today: date) -> None:
    c = _usage.c
    open_rows = (
        c.usage_date <= today - timedelta(days=_CLEANUP_AFTER_DAYS),
        c.reserved_tokens > 0,
    )
    # Lock in the usual order: "global" sorts before "guest" and "user".
    locked = db.execute(
        select(c.usage_date, c.reserved_tokens)
        .where(*open_rows)
        .order_by(c.usage_date, c.scope, c.scope_id)
        .with_for_update()
    ).all()
    if locked:
        logger.warning("Retaining unresolved LLM reservations of %d past row(s)", len(locked))
        db.execute(
            update(_usage)
            .where(*open_rows)
            .values(
                retained_tokens=c.retained_tokens + c.reserved_tokens,
                reserved_tokens=0,
                updated_at=func.now(),
            )
        )
