"""UTC normalisation of API timestamps (utility, column type, response schemas)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic_core import PydanticSerializationError
from sqlalchemy.dialects import postgresql, sqlite

from app.models.types import UTCDateTime
from app.schemas.analysis import AnalysisRecordResponse, AnalysisRecordSummary
from app.utils.timestamps import NaiveDatetimeError, to_utc

COLOMBO = timezone(timedelta(hours=5, minutes=30))
PACIFIC = timezone(timedelta(hours=-8))
INSTANT = datetime(2026, 1, 15, 4, 30, 0, 123456, tzinfo=UTC)

# ---------------------------------------------------------------------------
# to_utc
# ---------------------------------------------------------------------------


def test_utc_input_unchanged() -> None:
    result = to_utc(INSTANT)
    assert result == INSTANT
    assert result.utcoffset() == timedelta(0)
    assert result.isoformat() == "2026-01-15T04:30:00.123456+00:00"


def test_positive_offset_converted_preserving_instant() -> None:
    local = INSTANT.astimezone(COLOMBO)
    assert local.isoformat() == "2026-01-15T10:00:00.123456+05:30"
    result = to_utc(local)
    assert result == local == INSTANT  # same instant
    assert result.isoformat() == "2026-01-15T04:30:00.123456+00:00"


def test_negative_offset_converted_across_date_boundary() -> None:
    local = datetime(2026, 1, 14, 20, 30, tzinfo=PACIFIC)
    result = to_utc(local)
    assert result.isoformat() == "2026-01-15T04:30:00+00:00"
    assert result == local


def test_none_passes_through() -> None:
    assert to_utc(None) is None


def test_naive_datetime_rejected() -> None:
    with pytest.raises(NaiveDatetimeError, match="refusing to assume UTC"):
        to_utc(datetime(2026, 1, 15, 4, 30))


# ---------------------------------------------------------------------------
# UTCDateTime column type
# ---------------------------------------------------------------------------

PG = postgresql.psycopg2.dialect()
SQLITE = sqlite.pysqlite.dialect()


def test_column_type_ddl_is_unchanged_timestamptz() -> None:
    assert UTCDateTime().compile(dialect=PG) == "TIMESTAMP WITH TIME ZONE"


def test_postgres_result_in_session_zone_converted_to_utc() -> None:
    from_session = INSTANT.astimezone(COLOMBO)
    result = UTCDateTime().process_result_value(from_session, PG)
    assert result == INSTANT and result.utcoffset() == timedelta(0)


def test_postgres_naive_result_rejected() -> None:
    with pytest.raises(NaiveDatetimeError):
        UTCDateTime().process_result_value(datetime(2026, 1, 15), PG)


def test_sqlite_naive_result_is_utc_by_construction() -> None:
    result = UTCDateTime().process_result_value(datetime(2026, 1, 15, 4, 30), SQLITE)
    assert result == datetime(2026, 1, 15, 4, 30, tzinfo=UTC)


def test_bind_converts_aware_values_to_utc() -> None:
    bound = UTCDateTime().process_bind_param(INSTANT.astimezone(PACIFIC), SQLITE)
    assert bound == INSTANT and bound.utcoffset() == timedelta(0)


def test_bind_rejects_naive_values() -> None:
    with pytest.raises(NaiveDatetimeError):
        UTCDateTime().process_bind_param(datetime(2026, 1, 15), PG)


def test_none_round_trips_through_column_type() -> None:
    assert UTCDateTime().process_bind_param(None, PG) is None
    assert UTCDateTime().process_result_value(None, PG) is None


# ---------------------------------------------------------------------------
# Response schema serialisation (JSON, as sent over HTTP)
# ---------------------------------------------------------------------------


def _response(**overrides) -> AnalysisRecordResponse:
    fields = {
        "record_id": uuid.uuid4(),
        "dataset_id": uuid.uuid4(),
        "origin": "manual",
        "conversation_id": None,
        "operation": "describe",
        "parameters": {"operation": "describe"},
        "status": "completed",
        "created_at": INSTANT.astimezone(COLOMBO),
        "updated_at": (INSTANT + timedelta(seconds=2)).astimezone(PACIFIC),
        "completed_at": (INSTANT + timedelta(seconds=1)).astimezone(COLOMBO),
    }
    fields.update(overrides)
    return AnalysisRecordResponse(**fields)


def test_record_response_json_timestamps_are_utc() -> None:
    body = json.loads(_response().model_dump_json())
    assert body["created_at"] == "2026-01-15T04:30:00.123456Z"
    assert body["completed_at"] == "2026-01-15T04:30:01.123456Z"
    assert body["updated_at"] == "2026-01-15T04:30:02.123456Z"


def test_record_response_python_dump_is_utc_and_same_instant() -> None:
    response = _response()
    dumped = response.model_dump()
    for field in ("created_at", "updated_at", "completed_at"):
        assert dumped[field].utcoffset() == timedelta(0)
        assert dumped[field] == getattr(response, field)  # instant preserved


def test_record_response_none_completed_at() -> None:
    body = json.loads(_response(status="running", completed_at=None).model_dump_json())
    assert body["completed_at"] is None
    assert body["created_at"].endswith("Z")


def test_summary_json_timestamps_are_utc() -> None:
    summary = AnalysisRecordSummary(
        record_id=uuid.uuid4(),
        origin="manual",
        conversation_id=None,
        operation="sort",
        status="completed",
        created_at=datetime(2026, 1, 14, 20, 30, tzinfo=PACIFIC),
        completed_at=None,
    )
    body = json.loads(summary.model_dump_json())
    assert body["created_at"] == "2026-01-15T04:30:00Z"
    assert body["completed_at"] is None


def test_naive_timestamp_cannot_be_serialised() -> None:
    response = _response(created_at=datetime(2026, 1, 15, 4, 30))
    with pytest.raises(PydanticSerializationError, match="refusing to assume UTC"):
        response.model_dump_json()
