"""
API tests for the Phase 3 M4.1 engine extensions, through the existing
``POST /datasets/{id}/analyses`` endpoint.

- Filtered aggregate, describe and correlate
- Monthly and quarterly aggregation
- Old request bodies return their previous results and stored parameters
- Stored parameters omit unset new fields and include set ones
- Invalid bucket configurations are rejected without a record
- Filter values are bound as parameters, never interpolated into SQL

Expected values are calculated independently with pandas / NumPy.
"""

from __future__ import annotations

import io
import uuid
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.services.analysis import engine
from tests.integration.test_analyses_api import (
    OPERATION_BODIES,
    SALES_CSV,
    STORED_PARAMETERS,
    _assert_safe,
    _fresh_record,
    _record_count,
    _submit,
    _upload,
    use_settings,  # noqa: F401  (fixture)
)

ORDERS_CSV = (
    "order_date,region,revenue,units\n"
    "2024-01-05,North,100.0,1\n"
    "2024-01-31,South,250.0,5\n"
    "2024-02-10,North,80.0,2\n"
    "2024-03-31,North,300.0,6\n"
    "2024-04-01,South,50.0,1\n"
    "2024-06-15,North,120.0,2\n"
    "2024-07-20,South,400.0,8\n"
    "2024-12-31,North,90.0,3\n"
    "2023-12-31,South,10.0,1\n"
)

INJECTION = "North' OR '1'='1"


def _orders_frame() -> pd.DataFrame:
    frame = pd.read_csv(io.StringIO(ORDERS_CSV))
    frame["order_date"] = pd.to_datetime(frame["order_date"])
    return frame


@pytest.fixture
def orders_id(client: TestClient) -> uuid.UUID:
    dataset_id = _upload(client, ORDERS_CSV)
    profile = client.get(f"/api/v1/datasets/{dataset_id}/profile")
    assert profile.status_code == 200, profile.text
    types = {c["name"]: c["logical_type"] for c in profile.json()["columns"]}
    assert types["order_date"] == "datetime"
    return dataset_id


def _ok(client: TestClient, dataset_id: uuid.UUID, body: dict) -> dict:
    response = _submit(client, dataset_id, body)
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------------------
# Filtered operations
# ---------------------------------------------------------------------------


def test_filtered_aggregate(client: TestClient, orders_id: uuid.UUID) -> None:
    body = {
        "operation": "aggregate",
        "group_by": ["region"],
        "aggregations": [{"function": "SUM", "column": "revenue", "alias": "total"}],
        "filters": [
            {"column": "units", "operator": "gte", "value": 2},
            {"column": "revenue", "operator": "lt", "value": 300},
        ],
    }
    result = _ok(client, orders_id, body)["result"]
    frame = _orders_frame()
    subset = frame[(frame["units"] >= 2) & (frame["revenue"] < 300)]
    expected = subset.groupby("region", sort=True)["revenue"].sum()
    assert result["columns"] == ["region", "total"]
    assert result["rows"] == [[region, float(v)] for region, v in expected.items()]


def test_filtered_describe(client: TestClient, orders_id: uuid.UUID) -> None:
    body = {
        "operation": "describe",
        "columns": ["revenue"],
        "filters": [{"column": "region", "operator": "eq", "value": "North"}],
    }
    result = _ok(client, orders_id, body)["result"]
    values = _orders_frame().query("region == 'North'")["revenue"]
    row = dict(zip(result["columns"], result["rows"][0], strict=True))
    assert row["column"] == "revenue"
    assert row["count"] == len(values)
    assert row["mean"] == pytest.approx(values.mean())
    assert row["median"] == pytest.approx(values.median())
    assert row["std"] == pytest.approx(values.std(ddof=1))
    assert (row["min"], row["max"]) == (values.min(), values.max())
    assert row["q1"] == pytest.approx(values.quantile(0.25))
    assert row["q3"] == pytest.approx(values.quantile(0.75))


def test_filtered_describe_by_date(client: TestClient, orders_id: uuid.UUID) -> None:
    body = {
        "operation": "describe",
        "columns": ["units"],
        "filters": [{"column": "order_date", "operator": "gte", "value": "2024-04-01"}],
    }
    result = _ok(client, orders_id, body)["result"]
    frame = _orders_frame()
    values = frame[frame["order_date"] >= "2024-04-01"]["units"]
    assert result["rows"][0][1] == len(values)
    assert result["rows"][0][2] == pytest.approx(values.mean())


def test_filtered_correlate(client: TestClient, orders_id: uuid.UUID) -> None:
    body = {
        "operation": "correlate",
        "columns": ["revenue", "units"],
        "filters": [{"column": "region", "operator": "eq", "value": "North"}],
    }
    result = _ok(client, orders_id, body)["result"]
    subset = _orders_frame().query("region == 'North'")
    expected = float(np.corrcoef(subset["revenue"], subset["units"])[0, 1])
    assert result["columns"] == ["column", "revenue", "units"]
    assert result["rows"] == [
        ["revenue", 1.0, pytest.approx(expected, rel=1e-12)],
        ["units", pytest.approx(expected, rel=1e-12), 1.0],
    ]


def test_filters_matching_no_rows(client: TestClient, orders_id: uuid.UUID) -> None:
    none = [{"column": "region", "operator": "eq", "value": "West"}]
    describe = _ok(
        client, orders_id, {"operation": "describe", "columns": ["revenue"], "filters": none}
    )
    assert describe["result"]["rows"] == [["revenue", 0, None, None, None, None, None, None, None]]
    correlate = _ok(client, orders_id, {"operation": "correlate", "filters": none})
    assert correlate["result"]["rows"] == [["revenue", None, None], ["units", None, None]]
    aggregate = _ok(
        client,
        orders_id,
        {
            "operation": "aggregate",
            "group_by": ["region"],
            "aggregations": [{"function": "COUNT", "column": "units"}],
            "filters": none,
        },
    )
    assert aggregate["result"]["rows"] == [] and aggregate["result"]["row_count"] == 0


# ---------------------------------------------------------------------------
# Time buckets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("unit", "freq"), [("month", "M"), ("quarter", "Q")])
def test_time_bucket_aggregation(
    client: TestClient, orders_id: uuid.UUID, unit: str, freq: str
) -> None:
    body = {
        "operation": "aggregate",
        "group_by": ["order_date"],
        "aggregations": [
            {"function": "SUM", "column": "revenue"},
            {"function": "COUNT", "column": "units", "alias": "orders"},
        ],
        "time_bucket": {"column": "order_date", "unit": unit},
    }
    result = _ok(client, orders_id, body)["result"]
    frame = _orders_frame()
    starts = frame["order_date"].dt.to_period(freq).dt.start_time.dt.date.map(str)
    expected = (
        frame.assign(bucket=starts)
        .groupby("bucket", sort=True)
        .agg(sum_revenue=("revenue", "sum"), orders=("units", "count"))
    )
    assert result["columns"] == [f"order_date_{unit}", "sum_revenue", "orders"]
    assert result["rows"] == [
        [bucket, float(r.sum_revenue), int(r.orders)] for bucket, r in expected.iterrows()
    ]


def test_quarter_bucket_values_are_iso_start_dates(
    client: TestClient, orders_id: uuid.UUID
) -> None:
    body = {
        "operation": "aggregate",
        "group_by": ["order_date"],
        "aggregations": [{"function": "COUNT", "column": "units"}],
        "time_bucket": {"column": "order_date", "unit": "quarter"},
    }
    rows = _ok(client, orders_id, body)["result"]["rows"]
    assert [r[0] for r in rows] == [
        "2023-10-01", "2024-01-01", "2024-04-01", "2024-07-01", "2024-10-01",
    ]  # fmt: skip


def test_time_bucket_with_second_group_and_filters(
    client: TestClient, orders_id: uuid.UUID, db_engine
) -> None:
    body = {
        "operation": "aggregate",
        "group_by": ["region", "order_date"],
        "aggregations": [{"function": "SUM", "column": "revenue"}],
        "filters": [{"column": "order_date", "operator": "gte", "value": "2024-01-01"}],
        "time_bucket": {"column": "order_date", "unit": "month"},
    }
    created = _ok(client, orders_id, body)
    frame = _orders_frame()
    subset = frame[frame["order_date"] >= "2024-01-01"]
    months = subset["order_date"].dt.to_period("M").dt.start_time.dt.date.map(str)
    expected = subset.assign(m=months).groupby(["region", "m"], sort=True)["revenue"].sum()
    assert created["result"]["columns"] == ["region", "order_date_month", "sum_revenue"]
    assert created["result"]["rows"] == [[r, m, float(v)] for (r, m), v in expected.items()]

    stored = _fresh_record(db_engine, created["record_id"]).parameters
    assert stored == {
        "operation": "aggregate",
        "group_by": ["region", "order_date"],
        "aggregations": [{"function": "SUM", "column": "revenue", "alias": None}],
        "filters": [{"column": "order_date", "operator": "gte", "value": "2024-01-01"}],
        "time_bucket": {"column": "order_date", "unit": "month"},
    }
    assert created["parameters"] == stored


INVALID_BUCKETS = {
    "column_not_datetime": (
        {"group_by": ["region"], "time_bucket": {"column": "region", "unit": "month"}},
        400,
    ),
    "unknown_column": (
        {"group_by": ["region"], "time_bucket": {"column": "shipped_at", "unit": "month"}},
        400,
    ),
    "missing_from_group_by": (
        {"group_by": ["region"], "time_bucket": {"column": "order_date", "unit": "month"}},
        400,
    ),
    "no_group_by": ({"time_bucket": {"column": "order_date", "unit": "quarter"}}, 400),
    "invalid_unit": (
        {"group_by": ["order_date"], "time_bucket": {"column": "order_date", "unit": "week"}},
        422,
    ),
    "label_collides_with_alias": (
        {
            "group_by": ["order_date"],
            "time_bucket": {"column": "order_date", "unit": "month"},
            "aggregations": [{"function": "SUM", "column": "revenue", "alias": "order_date_month"}],
        },
        400,
    ),
    "empty_filters": ({"group_by": ["region"], "filters": []}, 422),
}


@pytest.mark.parametrize("case", list(INVALID_BUCKETS))
def test_invalid_configurations_create_no_record(
    client: TestClient, orders_id: uuid.UUID, db_engine, case: str
) -> None:
    overrides, status = INVALID_BUCKETS[case]
    body = {
        "operation": "aggregate",
        "aggregations": [{"function": "COUNT", "column": "units"}],
        **overrides,
    }
    before = _record_count(db_engine)
    response = _submit(client, orders_id, body)
    assert response.status_code == status, response.text
    if status == 400:
        _assert_safe(response.json()["detail"])
    assert _record_count(db_engine) == before


def test_too_many_filters_is_400(
    client: TestClient,
    orders_id: uuid.UUID,
    use_settings,  # noqa: F811
) -> None:
    use_settings(max_filter_conditions=1)
    body = {
        "operation": "describe",
        "filters": [
            {"column": "units", "operator": "gt", "value": 0},
            {"column": "units", "operator": "lt", "value": 9},
        ],
    }
    response = _submit(client, orders_id, body)
    assert response.status_code == 400
    _assert_safe(response.json()["detail"])


# ---------------------------------------------------------------------------
# Backward compatibility
# ---------------------------------------------------------------------------


def test_old_request_bodies_return_previous_results(client: TestClient) -> None:
    dataset_id = _upload(client, SALES_CSV)
    frame = pd.read_csv(io.StringIO(SALES_CSV))

    filt = _ok(client, dataset_id, OPERATION_BODIES["filter"])["result"]
    assert filt["row_count"] == int((frame["revenue"] >= 20).sum())

    sort = _ok(client, dataset_id, OPERATION_BODIES["sort"])["result"]
    assert [r[2] for r in sort["rows"]] == sorted(frame["revenue"], reverse=True)

    agg = _ok(client, dataset_id, OPERATION_BODIES["aggregate"])["result"]
    totals = frame.groupby("region", sort=True)["revenue"].sum()
    assert agg["columns"] == ["region", "total"]
    assert agg["rows"] == [[r, float(v)] for r, v in totals.items()]

    describe = _ok(client, dataset_id, OPERATION_BODIES["describe"])["result"]
    assert [r[0] for r in describe["rows"]] == ["revenue", "units"]
    assert describe["rows"][0][1] == len(frame)
    assert describe["rows"][0][2] == pytest.approx(frame["revenue"].mean())

    corr = _ok(client, dataset_id, OPERATION_BODIES["correlate"])["result"]
    expected = float(np.corrcoef(frame["revenue"], frame["units"])[0, 1])
    assert corr["rows"][0][2] == pytest.approx(expected, rel=1e-12)


@pytest.mark.parametrize("operation", ["aggregate", "describe", "correlate"])
def test_stored_parameters_omit_unset_new_fields(
    client: TestClient, db_engine, operation: str
) -> None:
    dataset_id = _upload(client, SALES_CSV)
    created = _ok(client, dataset_id, OPERATION_BODIES[operation])
    stored = _fresh_record(db_engine, created["record_id"]).parameters
    assert "filters" not in stored and "time_bucket" not in stored
    assert stored == STORED_PARAMETERS[operation] == created["parameters"]
    fetched = client.get(f"/api/v1/analyses/{created['record_id']}").json()
    assert fetched["parameters"] == STORED_PARAMETERS[operation]


def test_explicit_null_new_fields_are_stored_like_unset(client: TestClient, db_engine) -> None:
    dataset_id = _upload(client, SALES_CSV)
    body = {**OPERATION_BODIES["aggregate"], "filters": None, "time_bucket": None}
    created = _ok(client, dataset_id, body)
    assert (
        _fresh_record(db_engine, created["record_id"]).parameters
        == (STORED_PARAMETERS["aggregate"])
    )


@pytest.mark.parametrize("operation", ["describe", "correlate"])
def test_stored_parameters_include_set_filters(
    client: TestClient, orders_id: uuid.UUID, db_engine, operation: str
) -> None:
    filters = [{"column": "units", "operator": "is_not_null", "value": None}]
    created = _ok(
        client,
        orders_id,
        {"operation": operation, "filters": [{"column": "units", "operator": "is_not_null"}]},
    )
    stored = _fresh_record(db_engine, created["record_id"]).parameters
    assert stored["filters"] == filters
    assert "time_bucket" not in stored


# ---------------------------------------------------------------------------
# Security: parameter values never reach the SQL text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("operation", ["aggregate", "describe", "correlate"])
def test_filter_values_are_bound_not_interpolated(
    client: TestClient,
    orders_id: uuid.UUID,
    db_engine,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    executed: list[tuple[str, list[object]]] = []
    original = engine._fetch

    def spy(conn, query):  # noqa: ANN001, ANN202
        executed.append((query.sql, list(query.parameters)))
        return original(conn, query)

    monkeypatch.setattr(engine, "_fetch", spy)
    body: dict = {
        "operation": operation,
        "filters": [
            {"column": "region", "operator": "eq", "value": INJECTION},
            {"column": "revenue", "operator": "gt", "value": 12345.5},
        ],
    }
    if operation == "aggregate":
        body["aggregations"] = [{"function": "COUNT", "column": "units"}]
    created = _ok(client, orders_id, body)

    assert executed, "no query reached DuckDB"
    for sql, params in executed:
        assert INJECTION not in sql and "1'='1" not in sql and "12345.5" not in sql
        assert params == [INJECTION, 12345.5]
    # The injection string matched nothing and the data is untouched.
    if operation == "aggregate":
        assert created["result"]["rows"] == [[0]]
    elif operation == "describe":
        assert all(row[1] == 0 for row in created["result"]["rows"])
    stored = _fresh_record(db_engine, created["record_id"]).parameters
    assert stored["filters"][0]["value"] == INJECTION
    again = _ok(client, orders_id, {"operation": "describe", "columns": ["revenue"]})
    assert again["result"]["rows"][0][1] == len(_orders_frame())


# ---------------------------------------------------------------------------
# Assistant provenance: plan steps with the new fields still match records
# ---------------------------------------------------------------------------


def test_planned_filtered_step_matches_its_record(
    client: TestClient, db_session: Session, tmp_upload_dir: Path
) -> None:
    """Plans store step requests with the same serialisation as records, so
    ``begin_step``'s argument comparison holds for requests with ``filters``."""
    from pydantic import TypeAdapter

    from app.schemas.analysis import AnalysisRequest
    from app.services.analysis import records
    from app.services.storage.local import LocalStorage
    from tests.conversation_helpers import (
        SETTINGS,
        finalise,
        new_conversation,
        provenance,
        save_plan,
        start,
        upload,
    )

    request = {
        "operation": "aggregate",
        "group_by": ["region"],
        "aggregations": [{"function": "SUM", "column": "revenue"}],
        "filters": [{"column": "units", "operator": "gte", "value": 2}],
    }
    dataset_id = upload(client)
    turn = start(db_session, new_conversation(db_session, dataset_id))
    plan = save_plan(db_session, turn, request, {"operation": "describe"})
    record = records.submit_analysis(
        db_session,
        dataset_id,
        TypeAdapter(AnalysisRequest).validate_python(request),
        storage=LocalStorage(tmp_upload_dir),
        settings=SETTINGS,
        provenance=provenance(turn, plan),
    )
    finalise(db_session, turn)
    assert record.status == "completed"
    assert record.result.rows == [["North", 30.0], ["South", 20.0]]
    assert record.parameters["filters"] == [{"column": "units", "operator": "gte", "value": 2}]
    assert "time_bucket" not in record.parameters
