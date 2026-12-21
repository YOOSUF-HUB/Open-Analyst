"""
API contract tests for the Phase 2 / M5 analysis endpoints.

Run against the shared in-memory SQLite fixture (FK enforcement on) with a
temporary upload directory.  PostgreSQL-specific behaviour is covered by
tests/postgres/.
"""

from __future__ import annotations

import io
import json
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.models.analysis import AnalysisRecord, AnalysisStatus
from app.models.dataset import Dataset, DatasetStatus
from app.schemas.analysis import AnalysisRecordResponse, AnalysisResult
from app.services.analysis import engine, records
from app.services.analysis.exceptions import AnalysisExecutionError
from tests.integration.conftest import make_csv, make_xlsx

SALES_CSV = (
    "region,product,revenue,units,sku\n"
    "North,A,10.5,1,A-01\n"
    "South,B,20.0,2,B-02\n"
    "North,B,30.0,3,B-03\n"
    "East,A,40.25,4,A-04\n"
)

OPERATION_BODIES: dict[str, dict] = {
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
    "correlate": {"operation": "correlate", "columns": ["revenue", "units"]},
}

FORBIDDEN_IN_ERRORS = ("SELECT", "Traceback", "duckdb", "uploads", ".csv", "secret")


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _upload(client: TestClient, content: str = SALES_CSV) -> uuid.UUID:
    response = client.post(
        "/api/v1/datasets/upload",
        files={"file": ("sales.csv", io.BytesIO(make_csv(content)), "text/csv")},
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["dataset_id"])


def _upload_xlsx(client: TestClient, sheets: dict[str, list[list]]) -> uuid.UUID:
    response = client.post(
        "/api/v1/datasets/upload",
        files={
            "file": (
                "book.xlsx",
                io.BytesIO(make_xlsx(sheets)),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["dataset_id"])


def _submit(client: TestClient, dataset_id: uuid.UUID, body: dict):
    return client.post(f"/api/v1/datasets/{dataset_id}/analyses", json=body)


def _record_count(db_engine) -> int:
    with sessionmaker(bind=db_engine)() as fresh:
        return fresh.scalar(select(func.count()).select_from(AnalysisRecord)) or 0


def _fresh_record(db_engine, record_id: uuid.UUID | str) -> AnalysisRecord | None:
    """Read a record through a separate session, bypassing the app's identity map."""
    with sessionmaker(bind=db_engine, expire_on_commit=False)() as fresh:
        record = fresh.get(AnalysisRecord, uuid.UUID(str(record_id)))
        if record is not None:
            fresh.expunge(record)
        return record


def _assert_safe(detail: str) -> None:
    for token in FORBIDDEN_IN_ERRORS:
        assert token not in detail, f"{token!r} leaked into {detail!r}"


@pytest.fixture
def use_settings() -> Iterator[Callable[..., Settings]]:
    """Override the settings the analysis routes read."""
    active: list = []

    def _apply(**overrides: object) -> Settings:
        settings = Settings(**overrides)  # type: ignore[arg-type]
        p = patch("app.api.v1.routes.analyses.get_settings", return_value=settings)
        p.start()
        active.append(p)
        return settings

    yield _apply
    for p in reversed(active):
        p.stop()


@pytest.fixture
def dataset_id(client: TestClient) -> uuid.UUID:
    return _upload(client)


# ---------------------------------------------------------------------------
# Submit — success for every operation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("operation", list(OPERATION_BODIES))
def test_submit_each_operation_completes(
    client: TestClient, dataset_id: uuid.UUID, db_engine, operation: str
) -> None:
    response = _submit(client, dataset_id, OPERATION_BODIES[operation])
    assert response.status_code == 201, response.text
    body = response.json()
    AnalysisRecordResponse.model_validate(body)  # response schema
    assert body["status"] == "completed"
    assert body["operation"] == operation
    assert body["dataset_id"] == str(dataset_id)
    assert body["error_message"] is None
    assert body["completed_at"] is not None
    result = AnalysisResult.model_validate(body["result"])
    assert result.operation == operation
    assert response.headers["location"] == f"/api/v1/analyses/{body['record_id']}"
    assert _fresh_record(db_engine, body["record_id"]).status == AnalysisStatus.COMPLETED


def test_submit_results_are_correct(client: TestClient, dataset_id: uuid.UUID) -> None:
    agg = _submit(client, dataset_id, OPERATION_BODIES["aggregate"]).json()["result"]
    assert agg["columns"] == ["region", "total"]
    assert agg["rows"] == [["East", 40.25], ["North", 40.5], ["South", 20.0]]

    filt = _submit(client, dataset_id, OPERATION_BODIES["filter"]).json()["result"]
    assert filt["row_count"] == 3 and filt["truncated"] is False

    corr = _submit(client, dataset_id, OPERATION_BODIES["correlate"]).json()["result"]
    assert corr["columns"] == ["column", "revenue", "units"]
    expected = np.corrcoef([10.5, 20.0, 30.0, 40.25], [1, 2, 3, 4])[0, 1]
    assert corr["rows"][0][1] == 1.0 and corr["rows"][0][2] == pytest.approx(expected, rel=1e-12)


def test_submit_xlsx_dataset(client: TestClient) -> None:
    ds = _upload_xlsx(client, {"S": [["n", "label"], [3, "c"], [1, "a"], [2, "b"]]})
    sort = _submit(client, ds, {"operation": "sort", "columns": [{"column": "n"}]})
    assert sort.status_code == 201
    assert [r[1] for r in sort.json()["result"]["rows"]] == ["a", "b", "c"]
    agg = _submit(
        client,
        ds,
        {"operation": "aggregate", "aggregations": [{"function": "SUM", "column": "n"}]},
    )
    assert agg.status_code == 201 and agg.json()["result"]["rows"] == [[6]]


def test_submit_persists_parameters_and_result(
    client: TestClient, dataset_id: uuid.UUID, db_engine
) -> None:
    body = {"operation": "sort", "columns": [{"column": "units"}]}  # direction defaulted
    created = _submit(client, dataset_id, body).json()
    stored = _fresh_record(db_engine, created["record_id"])
    assert stored.parameters == {
        "operation": "sort",
        "columns": [{"column": "units", "direction": "asc"}],
    }
    assert stored.operation == "sort"
    assert AnalysisResult.model_validate(stored.result).model_dump(mode="json") == created["result"]
    assert stored.completed_at is not None


STORED_PARAMETERS: dict[str, dict] = {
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
    "describe": {"operation": "describe", "columns": None},
    "correlate": {"operation": "correlate", "columns": ["revenue", "units"], "method": "pearson"},
}


@pytest.mark.parametrize("operation", list(OPERATION_BODIES))
def test_stored_parameters_of_existing_requests_are_unchanged(
    client: TestClient, dataset_id: uuid.UUID, db_engine, operation: str
) -> None:
    created = _submit(client, dataset_id, OPERATION_BODIES[operation]).json()
    assert created["parameters"] == STORED_PARAMETERS[operation]
    assert (
        _fresh_record(db_engine, created["record_id"]).parameters == (STORED_PARAMETERS[operation])
    )


def test_get_returns_what_submit_returned(client: TestClient, dataset_id: uuid.UUID) -> None:
    created = _submit(client, dataset_id, OPERATION_BODIES["describe"]).json()
    fetched = client.get(f"/api/v1/analyses/{created['record_id']}")
    assert fetched.status_code == 200
    got = fetched.json()
    for key in ("record_id", "dataset_id", "operation", "parameters", "status", "result"):
        assert got[key] == created[key]


# ---------------------------------------------------------------------------
# Truncation is persisted and returned faithfully
# ---------------------------------------------------------------------------


def test_row_truncation_persisted(
    client: TestClient, dataset_id: uuid.UUID, use_settings, db_engine
) -> None:
    use_settings(max_analysis_result_rows=2)
    created = _submit(client, dataset_id, OPERATION_BODIES["sort"]).json()
    assert created["status"] == "completed"
    result = created["result"]
    assert result["truncated"] is True and result["truncation_reason"] == "row_limit"
    assert result["row_count"] == 2 and result["result_limit"] == 2
    assert _fresh_record(db_engine, created["record_id"]).result == result


def test_byte_truncation_persisted(
    client: TestClient, dataset_id: uuid.UUID, use_settings, db_engine
) -> None:
    full = _submit(client, dataset_id, OPERATION_BODIES["sort"]).json()["result"]
    full_size = len(json.dumps(full, separators=(",", ":")).encode())
    use_settings(max_analysis_result_bytes=full_size - 20)  # cannot fit all 4 rows
    created = _submit(client, dataset_id, OPERATION_BODIES["sort"]).json()
    result = created["result"]
    assert result["truncated"] is True and result["truncation_reason"] == "byte_limit"
    assert result["row_count"] < 4
    assert _fresh_record(db_engine, created["record_id"]).result == result


# ---------------------------------------------------------------------------
# Client errors — rejected before any record is created
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "status", "fragment"),
    [
        (
            {
                "operation": "filter",
                "conditions": [{"column": "nope", "operator": "eq", "value": 1}],
            },
            400,
            "does not exist",
        ),
        (
            {"operation": "aggregate", "aggregations": [{"function": "SUM", "column": "region"}]},
            400,
            "numeric",
        ),
        (
            {
                "operation": "filter",
                "conditions": [{"column": "revenue", "operator": "gt", "value": "thirty"}],
            },
            400,
            "",
        ),
        ({"operation": "correlate", "columns": ["revenue"]}, 400, ""),
        ({"operation": "explode"}, 422, ""),
        ({"operation": "sort", "columns": [{"column": "units"}] * 11}, 422, ""),
        (
            {
                "operation": "filter",
                "conditions": [{"column": "sku", "operator": "eq", "value": "x" * 1001}],
            },
            422,
            "",
        ),
        ({"operation": "describe", "columns": [f"c{i}" for i in range(201)]}, 422, ""),
        (
            {
                "operation": "aggregate",
                "aggregations": [{"function": "COUNT", "column": "units", "alias": "a" * 256}],
            },
            422,
            "",
        ),
    ],
    ids=[
        "unknown-column",
        "sum-on-categorical",
        "text-value-for-numeric",
        "too-few-correlation-columns",
        "unknown-operation",
        "too-many-sort-columns",
        "filter-string-too-long",
        "too-many-describe-columns",
        "alias-too-long",
    ],
)
def test_invalid_requests_create_no_record(
    client: TestClient, dataset_id: uuid.UUID, db_engine, body: dict, status: int, fragment: str
) -> None:
    response = _submit(client, dataset_id, body)
    assert response.status_code == status, response.text
    if status == 400:
        assert fragment in response.json()["detail"]
        _assert_safe(response.json()["detail"])
    assert "x-analysis-record-id" not in response.headers
    assert _record_count(db_engine) == 0


def test_settings_resource_limit_is_400(
    client: TestClient, dataset_id: uuid.UUID, use_settings, db_engine
) -> None:
    use_settings(max_filter_conditions=1)
    body = {
        "operation": "filter",
        "conditions": [
            {"column": "units", "operator": "gt", "value": 0},
            {"column": "units", "operator": "lt", "value": 9},
        ],
    }
    response = _submit(client, dataset_id, body)
    assert response.status_code == 400
    assert _record_count(db_engine) == 0


def test_unknown_dataset_is_404(client: TestClient, db_engine) -> None:
    missing = uuid.uuid4()
    response = _submit(client, missing, OPERATION_BODIES["describe"])
    assert response.status_code == 404
    assert response.json()["detail"] == f"Dataset {missing} not found."
    assert _record_count(db_engine) == 0


def test_malformed_dataset_id_is_422(client: TestClient) -> None:
    assert client.post("/api/v1/datasets/not-a-uuid/analyses", json={}).status_code == 422


def test_dataset_needing_sheet_selection_is_400(client: TestClient, db_engine) -> None:
    ds = _upload_xlsx(client, {"A": [["x"], [1]], "B": [["y"], [2]]})
    response = _submit(client, ds, OPERATION_BODIES["describe"])
    assert response.status_code == 400
    assert "not ready" in response.json()["detail"]
    assert _record_count(db_engine) == 0


@pytest.mark.parametrize("status", [DatasetStatus.UPLOADED, DatasetStatus.FAILED])
def test_unprofiled_dataset_is_400(
    client: TestClient, db_session: Session, db_engine, status: str
) -> None:
    dataset = Dataset(
        id=uuid.uuid4(),
        original_filename="x.csv",
        storage_filename=f"{uuid.uuid4()}.csv",
        file_type="csv",
        file_size=1,
        storage_path=f"{uuid.uuid4()}.csv",
        status=status,
    )
    db_session.add(dataset)
    db_session.commit()
    response = _submit(client, dataset.id, OPERATION_BODIES["describe"])
    assert response.status_code == 400
    assert _record_count(db_engine) == 0


def test_corrupt_stored_profile_is_422_without_record(
    client: TestClient, dataset_id: uuid.UUID, db_session: Session, db_engine
) -> None:
    dataset = db_session.get(Dataset, dataset_id)
    dataset.profile_summary = {"garbage": True}
    db_session.commit()
    response = _submit(client, dataset_id, OPERATION_BODIES["describe"])
    assert response.status_code == 422
    assert response.json()["detail"] == "The dataset's stored profile is invalid."
    assert _record_count(db_engine) == 0


# ---------------------------------------------------------------------------
# Execution failures — a failed record is persisted and identified
# ---------------------------------------------------------------------------


def _storage_path(db_session: Session, dataset_id: uuid.UUID, tmp_upload_dir):
    db_session.expire_all()
    return tmp_upload_dir / db_session.get(Dataset, dataset_id).storage_path


def _assert_failed_record(response, db_engine, status: int) -> AnalysisRecord:
    assert response.status_code == status, response.text
    record_id = response.headers["x-analysis-record-id"]
    _assert_safe(response.json()["detail"])
    record = _fresh_record(db_engine, record_id)
    assert record is not None
    assert record.status == AnalysisStatus.FAILED
    assert record.result is None and record.completed_at is None
    assert record.error_message
    _assert_safe(record.error_message)
    return record


def test_missing_stored_file_is_404_with_failed_record(
    client: TestClient, dataset_id: uuid.UUID, db_session: Session, db_engine, tmp_upload_dir
) -> None:
    _storage_path(db_session, dataset_id, tmp_upload_dir).unlink()
    response = _submit(client, dataset_id, OPERATION_BODIES["describe"])
    record = _assert_failed_record(response, db_engine, 404)
    assert response.json()["detail"] == "The dataset's stored file could not be found."
    assert record.error_message == response.json()["detail"]


def test_file_no_longer_matching_profile_is_422(
    client: TestClient, dataset_id: uuid.UUID, db_session: Session, db_engine, tmp_upload_dir
) -> None:
    _storage_path(db_session, dataset_id, tmp_upload_dir).write_bytes(b"other,cols\n1,2\n")
    response = _submit(client, dataset_id, OPERATION_BODIES["describe"])
    _assert_failed_record(response, db_engine, 422)
    assert "no longer matches its profile" in response.json()["detail"]


def test_infinite_values_are_422(client: TestClient, db_engine) -> None:
    ds = _upload(client, "v,w\n1,1\ninf,2\n3,3\n")
    response = _submit(client, ds, {"operation": "describe"})
    _assert_failed_record(response, db_engine, 422)
    assert "infinite" in response.json()["detail"]


def test_execution_error_is_500_with_safe_message(
    client: TestClient, dataset_id: uuid.UUID, db_engine, monkeypatch
) -> None:
    def _boom(*_a, **_k):
        raise AnalysisExecutionError("The analysis could not be executed against this dataset.")

    monkeypatch.setattr(records, "execute_analysis", _boom)
    response = _submit(client, dataset_id, OPERATION_BODIES["describe"])
    _assert_failed_record(response, db_engine, 500)
    assert response.json()["detail"] == "The analysis could not be executed against this dataset."


def test_real_duckdb_failure_is_500(
    client: TestClient, dataset_id: uuid.UUID, db_engine, monkeypatch
) -> None:
    def _bad_fetch(conn, query):
        return [], conn.execute("SELECT * FROM secret_missing_table").fetchall()

    monkeypatch.setattr(engine, "_fetch", _bad_fetch)
    response = _submit(client, dataset_id, OPERATION_BODIES["describe"])
    _assert_failed_record(response, db_engine, 500)


def test_query_timeout_is_504(
    client: TestClient, dataset_id: uuid.UUID, db_engine, monkeypatch, use_settings
) -> None:
    use_settings(analysis_query_timeout_seconds=0.3)

    def _slow_fetch(conn, query):
        return [], conn.execute(
            "SELECT COUNT(*) FROM range(1000000000) a, range(100000) b"
        ).fetchall()

    monkeypatch.setattr(engine, "_fetch", _slow_fetch)
    response = _submit(client, dataset_id, OPERATION_BODIES["describe"])
    record = _assert_failed_record(response, db_engine, 504)
    assert "time limit" in record.error_message


def test_unexpected_error_is_generic_500(
    client: TestClient, dataset_id: uuid.UUID, db_engine, monkeypatch
) -> None:
    def _boom(*_a, **_k):
        raise RuntimeError("secret /var/data/uploads/x.csv SELECT * FROM dataset")

    monkeypatch.setattr(records, "execute_analysis", _boom)
    response = _submit(client, dataset_id, OPERATION_BODIES["describe"])
    record = _assert_failed_record(response, db_engine, 500)
    assert response.json()["detail"] == "An unexpected error occurred. Please try again later."
    assert record.error_message == records.GENERIC_FAILURE_MESSAGE


# ---------------------------------------------------------------------------
# Concurrency limit
# ---------------------------------------------------------------------------


def test_capacity_exhausted_is_503_without_record(
    client: TestClient, dataset_id: uuid.UUID, db_engine, use_settings
) -> None:
    settings = use_settings(max_concurrent_analyses=1)
    slots = records.get_analysis_slots(settings)
    with slots.acquire():  # occupy the only slot
        response = _submit(client, dataset_id, OPERATION_BODIES["describe"])
        assert response.status_code == 503
        assert response.headers["retry-after"] == "5"
        assert "x-analysis-record-id" not in response.headers
        assert _record_count(db_engine) == 0
    # Slot released: the next request runs.
    assert _submit(client, dataset_id, OPERATION_BODIES["describe"]).status_code == 201


def test_slot_released_after_failed_analysis(
    client: TestClient, dataset_id: uuid.UUID, use_settings, monkeypatch
) -> None:
    use_settings(max_concurrent_analyses=1)

    def _boom(*_a, **_k):
        raise RuntimeError("fail")

    with monkeypatch.context() as m:
        m.setattr(records, "execute_analysis", _boom)
        assert _submit(client, dataset_id, OPERATION_BODIES["describe"]).status_code == 500
    # With capacity 1, a leaked slot would make this 503.
    assert _submit(client, dataset_id, OPERATION_BODIES["describe"]).status_code == 201


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


def test_list_newest_first_with_summaries(client: TestClient, dataset_id: uuid.UUID) -> None:
    ids = [
        _submit(client, dataset_id, OPERATION_BODIES[op]).json()["record_id"]
        for op in ("describe", "sort", "filter")
    ]
    response = client.get(f"/api/v1/datasets/{dataset_id}/analyses")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3 and body["limit"] == 50 and body["offset"] == 0
    assert [r["record_id"] for r in body["records"]] == list(reversed(ids))
    assert [r["operation"] for r in body["records"]] == ["filter", "sort", "describe"]
    for entry in body["records"]:
        assert set(entry) == {
            "record_id",
            "origin",
            "conversation_id",
            "operation",
            "status",
            "error_message",
            "created_at",
            "completed_at",
        }


def test_list_includes_failed_records(
    client: TestClient, dataset_id: uuid.UUID, db_session: Session, tmp_upload_dir
) -> None:
    _storage_path(db_session, dataset_id, tmp_upload_dir).unlink()
    _submit(client, dataset_id, OPERATION_BODIES["describe"])
    entry = client.get(f"/api/v1/datasets/{dataset_id}/analyses").json()["records"][0]
    assert entry["status"] == "failed" and entry["error_message"]


def test_list_pagination(client: TestClient, dataset_id: uuid.UUID) -> None:
    ids = [
        _submit(client, dataset_id, OPERATION_BODIES["describe"]).json()["record_id"]
        for _ in range(5)
    ]
    newest_first = list(reversed(ids))
    page1 = client.get(f"/api/v1/datasets/{dataset_id}/analyses?limit=2&offset=0").json()
    page2 = client.get(f"/api/v1/datasets/{dataset_id}/analyses?limit=2&offset=2").json()
    page3 = client.get(f"/api/v1/datasets/{dataset_id}/analyses?limit=2&offset=4").json()
    beyond = client.get(f"/api/v1/datasets/{dataset_id}/analyses?limit=2&offset=10").json()
    assert all(p["total"] == 5 for p in (page1, page2, page3, beyond))
    got = [r["record_id"] for p in (page1, page2, page3) for r in p["records"]]
    assert got == newest_first
    assert beyond["records"] == []


@pytest.mark.parametrize("query", ["limit=0", "limit=201", "offset=-1", "limit=abc"])
def test_list_invalid_pagination_is_422(
    client: TestClient, dataset_id: uuid.UUID, query: str
) -> None:
    assert client.get(f"/api/v1/datasets/{dataset_id}/analyses?{query}").status_code == 422


def test_list_scoped_to_dataset(client: TestClient, dataset_id: uuid.UUID) -> None:
    other = _upload(client)
    _submit(client, other, OPERATION_BODIES["describe"])
    mine = _submit(client, dataset_id, OPERATION_BODIES["sort"]).json()["record_id"]
    body = client.get(f"/api/v1/datasets/{dataset_id}/analyses").json()
    assert [r["record_id"] for r in body["records"]] == [mine]
    assert body["total"] == 1


def test_list_empty_and_unknown_dataset(client: TestClient, dataset_id: uuid.UUID) -> None:
    empty = client.get(f"/api/v1/datasets/{dataset_id}/analyses").json()
    assert empty["records"] == [] and empty["total"] == 0
    missing = uuid.uuid4()
    response = client.get(f"/api/v1/datasets/{missing}/analyses")
    assert response.status_code == 404
    assert response.json()["detail"] == f"Dataset {missing} not found."


# ---------------------------------------------------------------------------
# Get
# ---------------------------------------------------------------------------


def test_get_unknown_and_malformed(client: TestClient) -> None:
    missing = uuid.uuid4()
    response = client.get(f"/api/v1/analyses/{missing}")
    assert response.status_code == 404
    assert response.json()["detail"] == f"Analysis {missing} not found."
    assert client.get("/api/v1/analyses/not-a-uuid").status_code == 422


def test_get_failed_record(
    client: TestClient, dataset_id: uuid.UUID, db_session: Session, tmp_upload_dir
) -> None:
    _storage_path(db_session, dataset_id, tmp_upload_dir).unlink()
    record_id = _submit(client, dataset_id, OPERATION_BODIES["describe"]).headers[
        "x-analysis-record-id"
    ]
    body = client.get(f"/api/v1/analyses/{record_id}").json()
    assert body["status"] == "failed"
    assert body["result"] is None
    assert body["error_message"] == "The dataset's stored file could not be found."


def test_get_running_record(client: TestClient, dataset_id: uuid.UUID, db_session) -> None:
    record = AnalysisRecord(
        id=uuid.uuid4(),
        dataset_id=dataset_id,
        operation="describe",
        parameters={"operation": "describe", "columns": None},
        status=AnalysisStatus.RUNNING,
    )
    db_session.add(record)
    db_session.commit()
    body = client.get(f"/api/v1/analyses/{record.id}").json()
    assert body["status"] == "running" and body["result"] is None


# ---------------------------------------------------------------------------
# Timestamps: always UTC in the JSON response
# ---------------------------------------------------------------------------


def _assert_utc(value: str) -> datetime:
    assert value.endswith("Z"), value
    parsed = datetime.fromisoformat(value)
    assert parsed.utcoffset() == timedelta(0)
    return parsed


def test_timestamps_are_utc_on_submit_get_and_list(
    client: TestClient, dataset_id: uuid.UUID, db_engine
) -> None:
    before = datetime.now(UTC)
    submitted = _submit(client, dataset_id, OPERATION_BODIES["describe"]).json()
    after = datetime.now(UTC)
    fetched = client.get(f"/api/v1/analyses/{submitted['record_id']}").json()
    listed = client.get(f"/api/v1/datasets/{dataset_id}/analyses").json()["records"][0]

    for body in (submitted, fetched):
        created = _assert_utc(body["created_at"])
        completed = _assert_utc(body["completed_at"])
        _assert_utc(body["updated_at"])
        assert before - timedelta(seconds=1) <= created <= completed <= after
    assert fetched["created_at"] == submitted["created_at"]
    assert fetched["completed_at"] == submitted["completed_at"]
    assert listed["created_at"] == submitted["created_at"]
    assert listed["completed_at"] == submitted["completed_at"]

    stored = _fresh_record(db_engine, submitted["record_id"])
    assert stored.created_at == datetime.fromisoformat(submitted["created_at"])


def test_running_record_has_null_completed_at_and_utc_created_at(
    client: TestClient, dataset_id: uuid.UUID, db_session
) -> None:
    record = AnalysisRecord(
        dataset_id=dataset_id,
        operation="describe",
        parameters={"operation": "describe", "columns": None},
        status=AnalysisStatus.RUNNING,
        created_at=datetime(2026, 1, 15, 10, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))),
    )
    db_session.add(record)
    db_session.commit()
    body = client.get(f"/api/v1/analyses/{record.id}").json()
    assert body["created_at"] == "2026-01-15T04:30:00Z"  # same instant, in UTC
    assert body["completed_at"] is None
    _assert_utc(body["updated_at"])
    listed = client.get(f"/api/v1/datasets/{dataset_id}/analyses").json()["records"][0]
    assert listed["created_at"] == "2026-01-15T04:30:00Z"
    assert listed["completed_at"] is None


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


def test_delete_analysis(client: TestClient, dataset_id: uuid.UUID, db_engine) -> None:
    keep = _submit(client, dataset_id, OPERATION_BODIES["describe"]).json()["record_id"]
    drop = _submit(client, dataset_id, OPERATION_BODIES["sort"]).json()["record_id"]

    response = client.delete(f"/api/v1/analyses/{drop}")
    assert response.status_code == 200
    assert response.json() == {"message": "Analysis record deleted.", "record_id": drop}

    assert client.get(f"/api/v1/analyses/{drop}").status_code == 404
    assert client.get(f"/api/v1/analyses/{keep}").status_code == 200
    assert client.get(f"/api/v1/datasets/{dataset_id}").status_code == 200
    assert _record_count(db_engine) == 1
    # Second delete of the same record.
    assert client.delete(f"/api/v1/analyses/{drop}").status_code == 404


def test_delete_unknown_and_malformed(client: TestClient) -> None:
    assert client.delete(f"/api/v1/analyses/{uuid.uuid4()}").status_code == 404
    assert client.delete("/api/v1/analyses/not-a-uuid").status_code == 422


# ---------------------------------------------------------------------------
# Dataset deletion cascade
# ---------------------------------------------------------------------------


def test_dataset_delete_cascades_to_its_analyses_only(client: TestClient, db_engine) -> None:
    doomed = _upload(client)
    survivor = _upload(client)
    doomed_ids = [
        _submit(client, doomed, OPERATION_BODIES[op]).json()["record_id"]
        for op in ("describe", "sort", "filter")
    ]
    survivor_id = _submit(client, survivor, OPERATION_BODIES["describe"]).json()["record_id"]

    assert client.delete(f"/api/v1/datasets/{doomed}").status_code == 200

    for record_id in doomed_ids:
        assert client.get(f"/api/v1/analyses/{record_id}").status_code == 404
        assert _fresh_record(db_engine, record_id) is None
    assert client.get(f"/api/v1/analyses/{survivor_id}").status_code == 200
    assert _record_count(db_engine) == 1
    assert client.get(f"/api/v1/datasets/{doomed}/analyses").status_code == 404


# ---------------------------------------------------------------------------
# OpenAPI
# ---------------------------------------------------------------------------


def test_openapi_documents_analysis_routes(client: TestClient) -> None:
    spec = client.get("/api/openapi.json").json()
    paths = spec["paths"]
    assert set(paths["/api/v1/datasets/{dataset_id}/analyses"]) == {"get", "post"}
    assert set(paths["/api/v1/analyses/{analysis_id}"]) == {"get", "delete"}
    post = paths["/api/v1/datasets/{dataset_id}/analyses"]["post"]
    assert "201" in post["responses"]
    assert "AnalysisResult" in spec["components"]["schemas"]


# ---------------------------------------------------------------------------
# Provenance fields (Phase 3, M3.4): origin and conversation_id
# ---------------------------------------------------------------------------


def test_manual_analysis_reports_manual_origin(client: TestClient) -> None:
    dataset_id = _upload(client)
    created = _submit(client, dataset_id, {"operation": "describe"}).json()
    assert (created["origin"], created["conversation_id"]) == ("manual", None)
    fetched = client.get(f"/api/v1/analyses/{created['record_id']}").json()
    assert (fetched["origin"], fetched["conversation_id"]) == ("manual", None)
    listed = client.get(f"/api/v1/datasets/{dataset_id}/analyses").json()["records"]
    assert [(r["origin"], r["conversation_id"]) for r in listed] == [("manual", None)]


def test_assistant_analysis_reports_its_conversation(
    client: TestClient, db_session: Session, tmp_upload_dir
) -> None:
    from app.services.storage.local import LocalStorage
    from tests.conversation_helpers import assistant_record, new_conversation

    dataset_id = _upload(client)
    manual = _submit(client, dataset_id, {"operation": "describe"}).json()["record_id"]
    conversation_id = new_conversation(db_session, dataset_id)
    record_id = assistant_record(
        db_session, dataset_id, conversation_id, LocalStorage(tmp_upload_dir)
    )

    fetched = client.get(f"/api/v1/analyses/{record_id}").json()
    assert fetched["origin"] == "assistant"
    assert fetched["conversation_id"] == str(conversation_id)
    listed = {
        r["record_id"]: (r["origin"], r["conversation_id"])
        for r in client.get(f"/api/v1/datasets/{dataset_id}/analyses").json()["records"]
    }
    assert listed == {
        str(record_id): ("assistant", str(conversation_id)),
        manual: ("manual", None),
    }
