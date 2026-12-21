"""
UTC normalisation for timestamps exposed by the API.

Every timestamp in a response model is serialised in UTC (Pydantic writes it
with a ``Z`` suffix), whatever time zone the database session reported it in.
Converting with ``astimezone`` keeps the instant: ``10:00+05:30`` becomes
``04:30+00:00``.

Naive datetimes are rejected rather than assumed to be UTC.  On PostgreSQL
(``timestamptz``) the driver always returns aware values, so a naive value
reaching an API response means a bug.  The one place where naive values are
expected — SQLite, which cannot store offsets — is handled explicitly by
``app.models.types.UTCDateTime``.
"""

from __future__ import annotations

from datetime import UTC, datetime


class NaiveDatetimeError(ValueError):
    """A naive datetime reached code that requires an explicit time zone."""


def to_utc(value: datetime | None) -> datetime | None:
    """Return ``value`` as the same instant in UTC; ``None`` passes through.

    Raises ``NaiveDatetimeError`` if ``value`` has no time zone.
    """
    if value is None:
        return None
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise NaiveDatetimeError(
            f"Naive datetime {value.isoformat()} has no time zone; refusing to assume UTC."
        )
    return value.astimezone(UTC)
