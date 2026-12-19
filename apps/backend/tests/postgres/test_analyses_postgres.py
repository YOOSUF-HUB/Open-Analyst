"""
PostgreSQL 16 integration tests for the analysis API (Phase 2, M5).

Verifies what SQLite cannot: the Alembic schema (JSONB, FK ON DELETE
CASCADE, index), JSONB round-trips of real results, timestamptz ordering,
server-side cascade, and that no session sits "idle in transaction" while
DuckDB executes.
"""

from __future__ import annotations

import io
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.database import get_db
from app.main import app
from app.models.analysis import AnalysisRecord, AnalysisStatus
from app.models.dataset import Dataset
from app.schemas.analysis import AnalysisRecordResponse, AnalysisResult
from app.services.analysis import records
from app.services.storage.local import LocalStorage

pytestmark = pytest.mark.postgres

# The long ASCII ``detail`` column keeps the file above Phase 1's
# printable-ASCII ratio check (validate_csv_signature), which otherwise
# rejects small UTF-8 files as "binary" — a known Phase 1 limitation.
_PAD = "x" * 60
CSV = (
    "region,product,revenue,units,note,detail\n"
    f"North,A,10.5,1,café ☕,{_PAD}\n"
    f"South,B,20.0,2,naïve 日本,{_PAD}\n"
    f"North,B,30.0,3,,{_PAD}\n"
    f"East,A,40.25,4,emoji 🙂,{_PAD}\n"
)

BODIES = {
    "filter": {
        "operation": "filter",
        "conditions": [{"column": "revenue", "operator": "gte", "value": 20}],
    },
    "sort": {"operation": "sort", "columns": [{"column": "revenue", "direction": "desc"}]},
    "aggregate": {
        "operation": "aggregate",
        "group_by": ["region"],
        "aggregations": [{"function": "SUM", "column": "revenue", "alias": "total"}],
    },
    "describe": {"operation": "describe"},
    "correlate": {"operation": "correlate"},
}


def _upload(client: TestClient, content: str = CSV) -> uuid.UUID:
    response = client.post(
        "/api/v1/datasets/upload",
        files={"file": ("s.csv", io.BytesIO(content.encode()), "text/csv")},
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["dataset_id"])


def _submit(client: TestClient, dataset_id: uuid.UUID, body: dict):
    return client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=body)


# ---------------------------------------------------------------------------
# Schema produced by the Alembic migrations
# ---------------------------------------------------------------------------


def test_server_is_postgresql_16_or_newer(pg_engine: Engine) -> None:
    with pg_engine.connect() as conn:
        version = conn.execute(text("SHOW server_version_num")).scalar_one()
    assert int(version) >= 160000


def test_migrated_schema(pg_engine: Engine) -> None:
    with pg_engine.connect() as conn:
        types = dict(
            conn.execute(
                text(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_name = 'analysis_records'"
                )
            ).all()
        )
        assert types["parameters"] == "jsonb"
        assert types["result"] == "jsonb"
        assert types["created_at"] == "timestamp with time zone"
        on_delete = conn.execute(
            text(
                "SELECT confdeltype FROM pg_constraint "
                "WHERE conrelid = 'analysis_records'::regclass AND contype = 'f' "
                "AND confrelid = 'datasets'::regclass"
            )
        ).scalar_one()
        assert on_delete == "c"  # ON DELETE CASCADE
        indexes = conn.execute(
            text("SELECT indexname FROM pg_indexes WHERE tablename = 'analysis_records'")
        ).scalars()
        assert "ix_analysis_records_dataset_id" in set(indexes)
        head = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert head == "d5e6f7a8b9c0"


# ---------------------------------------------------------------------------
# End-to-end submission and JSONB persistence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("operation", list(BODIES))
def test_submit_persists_jsonb(
    pg_client: TestClient, pg_sessionmaker: sessionmaker[Session], operation: str
) -> None:
    dataset_id = _upload(pg_client)
    response = _submit(pg_client, dataset_id, BODIES[operation])
    assert response.status_code == 201, response.text
    body = AnalysisRecordResponse.model_validate(response.json())
    assert body.status == "completed"

    with pg_sessionmaker() as db:
        record = db.get(AnalysisRecord, body.record_id)
        assert record.status == AnalysisStatus.COMPLETED
        assert AnalysisResult.model_validate(record.result) == body.result
        assert record.parameters["operation"] == operation
        assert record.created_at.tzinfo is not None  # timestamptz
        assert record.completed_at is not None and record.completed_at >= record.created_at
        assert record.updated_at >= record.created_at


def test_unicode_values_round_trip(pg_client: TestClient) -> None:
    dataset_id = _upload(pg_client)
    created = _submit(
        pg_client, dataset_id, {"operation": "sort", "columns": [{"column": "units"}]}
    ).json()
    fetched = pg_client.get(f"/api/v1/analyses/{created['record_id']}").json()
    notes = [row[4] for row in fetched["result"]["rows"]]
    assert notes == ["café ☕", "naïve 日本", None, "emoji 🙂"]
    assert fetched["result"] == created["result"]


def test_large_result_round_trips(pg_client: TestClient, pg_sessionmaker) -> None:
    rows = "\n".join(f"{i},label-{i}-{'x' * 40}" for i in range(5_000))
    dataset_id = _upload(pg_client, "n,label\n" + rows + "\n")
    created = _submit(pg_client, dataset_id, {"operation": "sort", "columns": [{"column": "n"}]})
    assert created.status_code == 201
    result = created.json()["result"]
    assert result["row_count"] == 5_000 and result["truncated"] is False
    size = len(json.dumps(result, separators=(",", ":")).encode())
    assert size > 250_000
    with pg_sessionmaker() as db:
        stored = db.get(AnalysisRecord, uuid.UUID(created.json()["record_id"])).result
    assert stored == result


# ---------------------------------------------------------------------------
# Ordering, cascade, failure states
# ---------------------------------------------------------------------------


def test_list_newest_first_by_timestamptz(pg_client: TestClient) -> None:
    dataset_id = _upload(pg_client)
    ids = [_submit(pg_client, dataset_id, BODIES[op]).json()["record_id"] for op in BODIES]
    listing = pg_client.get(f"/api/v1/datasets/{dataset_id}/analyses?limit=3").json()
    assert listing["total"] == 5
    assert [r["record_id"] for r in listing["records"]] == list(reversed(ids))[:3]
    stamps = [datetime.fromisoformat(r["created_at"]) for r in listing["records"]]
    assert stamps == sorted(stamps, reverse=True)
    assert all(s.tzinfo is not None for s in stamps)


def test_dataset_delete_cascades_in_postgres(
    pg_client: TestClient, pg_sessionmaker: sessionmaker[Session]
) -> None:
    doomed = _upload(pg_client)
    survivor = _upload(pg_client)
    for op in ("describe", "sort"):
        _submit(pg_client, doomed, BODIES[op])
    kept = _submit(pg_client, survivor, BODIES["describe"]).json()["record_id"]

    assert pg_client.delete(f"/api/v1/datasets/{doomed}").status_code == 200

    with pg_sessionmaker() as db:
        remaining = list(db.scalars(select(AnalysisRecord.id)))
    assert [str(r) for r in remaining] == [kept]


def test_database_level_cascade_without_orm(pg_engine: Engine, pg_sessionmaker) -> None:
    """The FK itself cascades — no ORM relationship is involved."""
    dataset_id = uuid.uuid4()
    with pg_sessionmaker() as db:
        db.add(
            Dataset(
                id=dataset_id,
                original_filename="x.csv",
                storage_filename=f"{uuid.uuid4()}.csv",
                file_type="csv",
                file_size=1,
                storage_path="x.csv",
                status="PROFILED",
            )
        )
        db.flush()
        db.add(
            AnalysisRecord(
                dataset_id=dataset_id,
                operation="describe",
                parameters={"operation": "describe"},
                status=AnalysisStatus.COMPLETED,
            )
        )
        db.commit()
    with pg_engine.begin() as conn:
        conn.execute(text("DELETE FROM datasets WHERE id = :id"), {"id": dataset_id})
    with pg_sessionmaker() as db:
        assert db.scalar(select(func.count()).select_from(AnalysisRecord)) == 0


def test_failure_persists_failed_record(pg_client: TestClient, pg_sessionmaker, upload_dir) -> None:
    dataset_id = _upload(pg_client)
    with pg_sessionmaker() as db:
        storage_path = db.get(Dataset, dataset_id).storage_path
    (upload_dir / storage_path).unlink()

    response = _submit(pg_client, dataset_id, BODIES["describe"])
    assert response.status_code == 404
    record_id = uuid.UUID(response.headers["x-analysis-record-id"])
    with pg_sessionmaker() as db:
        record = db.get(AnalysisRecord, record_id)
        assert record.status == AnalysisStatus.FAILED
        assert record.result is None
        assert record.error_message == "The dataset's stored file could not be found."
        assert (
            db.scalar(
                select(func.count())
                .select_from(AnalysisRecord)
                .where(AnalysisRecord.status == AnalysisStatus.RUNNING)
            )
            == 0
        )


def test_validation_failure_creates_no_record(pg_client: TestClient, pg_sessionmaker) -> None:
    dataset_id = _upload(pg_client)
    response = _submit(
        pg_client,
        dataset_id,
        {"operation": "aggregate", "aggregations": [{"function": "SUM", "column": "region"}]},
    )
    assert response.status_code == 400
    with pg_sessionmaker() as db:
        assert db.scalar(select(func.count()).select_from(AnalysisRecord)) == 0


# ---------------------------------------------------------------------------
# Transactions: nothing "idle in transaction" while DuckDB runs
# ---------------------------------------------------------------------------


def test_no_idle_in_transaction_during_execution(
    pg_client: TestClient, pg_engine: Engine, monkeypatch
) -> None:
    dataset_id = _upload(pg_client)
    observed: dict[str, object] = {}
    real = records.execute_analysis

    def _spy(request, dataset, **kwargs):
        with pg_engine.connect() as probe:
            observed["idle_in_tx"] = probe.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                    "AND state LIKE 'idle in transaction%'"
                )
            ).scalar_one()
            observed["running_rows"] = probe.execute(
                text("SELECT count(*) FROM analysis_records WHERE status = 'running'")
            ).scalar_one()
        return real(request, dataset, **kwargs)

    monkeypatch.setattr(records, "execute_analysis", _spy)
    assert _submit(pg_client, dataset_id, BODIES["describe"]).status_code == 201
    assert observed["idle_in_tx"] == 0
    assert observed["running_rows"] == 1  # committed (visible to other sessions) before execution


def test_capacity_rejection_creates_no_record(
    pg_client: TestClient, pg_sessionmaker, monkeypatch
) -> None:
    from app.config import Settings

    settings = Settings(max_concurrent_analyses=1)
    monkeypatch.setattr("app.api.v1.routes.analyses.get_settings", lambda: settings)
    dataset_id = _upload(pg_client)
    with records.get_analysis_slots(settings).acquire():
        response = _submit(pg_client, dataset_id, BODIES["describe"])
    assert response.status_code == 503 and response.headers["retry-after"] == "5"
    with pg_sessionmaker() as db:
        assert db.scalar(select(func.count()).select_from(AnalysisRecord)) == 0
    assert _submit(pg_client, dataset_id, BODIES["describe"]).status_code == 201


# ---------------------------------------------------------------------------
# Timestamps: the API returns UTC whatever the session time zone
# ---------------------------------------------------------------------------


@contextmanager
def _client_in_session_timezone(pg_url: str, tz: str, upload_dir) -> Iterator[TestClient]:
    """App client whose database sessions run with ``SET TIME ZONE tz``."""
    engine = create_engine(pg_url, connect_args={"options": f"-c timezone={tz}"})
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    with engine.connect() as conn:
        assert conn.execute(text("SHOW TIME ZONE")).scalar_one() == tz

    def override_get_db() -> Iterator[Session]:
        db = factory()
        try:
            yield db
        finally:
            db.close()

    storage = LocalStorage(upload_dir)
    previous = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = override_get_db
    try:
        with (
            patch("app.api.v1.routes.datasets.get_storage", return_value=storage),
            patch("app.api.v1.routes.analyses.get_storage", return_value=storage),
            TestClient(app) as client,
        ):
            yield client
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous
        engine.dispose()


def test_timestamps_are_utc_regardless_of_session_timezone(
    pg_url: str, pg_engine: Engine, upload_dir
) -> None:
    with _client_in_session_timezone(pg_url, "Asia/Colombo", upload_dir) as colombo:
        dataset_id = _upload(colombo)
        submitted = _submit(colombo, dataset_id, BODIES["describe"])
        assert submitted.status_code == 201
        record_id = submitted.json()["record_id"]
        from_colombo = colombo.get(f"/api/v1/analyses/{record_id}").json()
        list_colombo = colombo.get(f"/api/v1/datasets/{dataset_id}/analyses").json()

        # Prove the session really reports +05:30, so the test is meaningful.
        with pg_engine.connect() as conn:
            conn.execute(text("SET TIME ZONE 'Asia/Colombo'"))
            raw = conn.execute(
                text("SELECT created_at FROM analysis_records WHERE id = :id"), {"id": record_id}
            ).scalar_one()
        assert raw.utcoffset() == timedelta(hours=5, minutes=30)

    with _client_in_session_timezone(pg_url, "UTC", upload_dir) as utc:
        from_utc = utc.get(f"/api/v1/analyses/{record_id}").json()
        list_utc = utc.get(f"/api/v1/datasets/{dataset_id}/analyses").json()

    fields = ("created_at", "updated_at", "completed_at")
    for body in (submitted.json(), from_colombo, from_utc):
        for field in fields:
            assert body[field].endswith("Z"), (field, body[field])
            assert datetime.fromisoformat(body[field]).utcoffset() == timedelta(0)
    # Identical JSON strings under both session time zones, and on submit.
    assert {f: from_colombo[f] for f in fields} == {f: from_utc[f] for f in fields}
    assert {f: submitted.json()[f] for f in fields} == {f: from_utc[f] for f in fields}
    # The instant is preserved: the API value equals the stored value.
    assert datetime.fromisoformat(from_utc["created_at"]) == raw

    summary_fields = ("created_at", "completed_at")
    (colombo_summary,) = list_colombo["records"]
    (utc_summary,) = list_utc["records"]
    for field in summary_fields:
        assert colombo_summary[field] == utc_summary[field] == from_utc[field]
