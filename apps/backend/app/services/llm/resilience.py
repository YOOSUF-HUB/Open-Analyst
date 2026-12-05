"""
Timeouts, retry classification and backoff for provider calls.

Policy (PHASE_03 §5.1): retry only timeouts, connection errors and HTTP
429/498/500/502/503/504; exponential backoff with full jitter; honour
``Retry-After`` up to :data:`MAX_RETRY_AFTER_SECONDS`; never sleep past the
caller's deadline.  The SDK's own retries are disabled.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

CONNECT_TIMEOUT_SECONDS = 5.0
MAX_RETRY_AFTER_SECONDS = 10.0
BACKOFF_BASE_SECONDS = 0.5
BACKOFF_CAP_SECONDS = 8.0

# 498 is Groq's "flex tier capacity exceeded"; the others are standard.
RETRYABLE_STATUS_CODES = frozenset({429, 498, 500, 502, 503, 504})


class Deadline:
    """Wall-clock budget for one ``generate_structured`` call."""

    def __init__(self, timeout_s: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._expires_at = clock() + max(timeout_s, 0.0)

    def remaining(self) -> float:
        return max(self._expires_at - self._clock(), 0.0)

    @property
    def expired(self) -> bool:
        return self.remaining() <= 0.0


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """Seconds from a ``Retry-After`` header (delta-seconds or HTTP date)."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - (now or datetime.now(UTC))).total_seconds()
    return max(seconds, 0.0)


def backoff_delay(retry_index: int, rng: Callable[[], float]) -> float:
    """Full-jitter exponential backoff for the ``retry_index``-th retry (0-based)."""
    ceiling = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * (2**retry_index))
    return ceiling * rng()


def retry_delay(retry_index: int, retry_after: float | None, rng: Callable[[], float]) -> float:
    if retry_after is not None:
        return min(retry_after, MAX_RETRY_AFTER_SECONDS)
    return backoff_delay(retry_index, rng)
