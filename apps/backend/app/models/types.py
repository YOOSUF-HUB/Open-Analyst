"""
Column types shared by ORM models.

``UTCDateTime`` emits exactly the same DDL as ``DateTime(timezone=True)``
(``timestamptz`` on PostgreSQL), so it changes no schema.  It only makes the
values Python sees always timezone-aware UTC:

* Binding: aware values are converted to UTC; naive values are rejected —
  the application always writes ``datetime.now(UTC)`` or ``func.now()``.
* PostgreSQL results: psycopg2 returns aware values in the *session* time
  zone; they are converted to UTC (same instant).
* SQLite results: SQLite has no offset storage and returns naive values.
  They are UTC by construction — binds are converted to UTC above, and
  SQLite's ``CURRENT_TIMESTAMP`` (``func.now()``) is UTC — so UTC is attached.
  SQLite is used only by the test suite.
* Any other dialect returning a naive value raises ``NaiveDatetimeError``
  rather than guessing.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator

from app.utils.timestamps import NaiveDatetimeError, to_utc

# Dialects whose stored datetimes are naive but known to be UTC (see above).
_NAIVE_UTC_DIALECTS = frozenset({"sqlite"})


# JSONB on PostgreSQL, JSON on SQLite.  ``none_as_null`` stores Python ``None``
# as SQL NULL, not as the JSON value ``null``.
JSON_DOCUMENT = JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")


class UTCDateTime(TypeDecorator[datetime]):
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return to_utc(value)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            if dialect.name not in _NAIVE_UTC_DIALECTS:
                raise NaiveDatetimeError(
                    f"{dialect.name} returned a naive datetime for a timestamptz column."
                )
            return value.replace(tzinfo=UTC)
        return to_utc(value)
