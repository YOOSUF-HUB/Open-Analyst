"""
API tests: aggregation aliases that collide with ``group_by`` columns are
rejected with 400 before any analysis record is created; valid Phase 2
aggregate requests are unaffected.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from tests.integration.test_analyses_api import (
    OPERATION_BODIES,
    STORED_PARAMETERS,
    _assert_safe,
    _fresh_record,
    _record_count,
    _submit,
    _upload,
)

CSV = (
    "order_date,region,revenue\n"
    "2024-01-05,A,30.0\n"
    "2024-01-06,B,1.0\n"
    "2024-04-02,B,1.0\n"
    "2024-04-03,C,5.0\n"
)


@pytest.fixture
def dataset_id(client: TestClient) -> uuid.UUID:
    return _upload(client, CSV)


def _aggregate(alias: str | None, group_by: list[str], bucket: str | None = None) -> dict:
    body: dict = {
        "operation": "aggregate",
        "group_by": group_by,
        "aggregations": [{"function": "SUM", "column": "revenue", "alias": alias}],
    }
    if bucket is not None:
        body["time_bucket"] = {"column": "order_date", "unit": bucket}
    return body


REJECTED = {
    "exact": _aggregate("region", ["region"]),
    "case_insensitive": _aggregate("REGION", ["region"]),
    "mixed_case": _aggregate("Region", ["region"]),
    "exact_with_time_bucket": _aggregate("region", ["region", "order_date"], "month"),
    "case_insensitive_with_time_bucket": _aggregate("REGION", ["region", "order_date"], "quarter"),
    "bucketed_column": _aggregate("order_date", ["order_date"], "month"),
    "bucket_label_case_insensitive": _aggregate("ORDER_DATE_MONTH", ["order_date"], "month"),
}


@pytest.mark.parametrize("case", list(REJECTED))
def test_colliding_alias_is_400_without_record(
    client: TestClient, dataset_id: uuid.UUID, db_engine, case: str
) -> None:
    before = _record_count(db_engine)
    response = _submit(client, dataset_id, REJECTED[case])
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "collides" in detail
    _assert_safe(detail)
    assert "X-Analysis-Record-Id" not in response.headers
    assert _record_count(db_engine) == before


def test_non_colliding_alias_orders_by_group(client: TestClient, dataset_id: uuid.UUID) -> None:
    """Totals (A=30, B=2, C=5) differ from name order: rows must follow the names."""
    response = _submit(client, dataset_id, _aggregate("total", ["region"]))
    assert response.status_code == 201, response.text
    result = response.json()["result"]
    assert result["columns"] == ["region", "total"]
    assert result["rows"] == [["A", 30.0], ["B", 2.0], ["C", 5.0]]


def test_non_colliding_alias_with_time_bucket(client: TestClient, dataset_id: uuid.UUID) -> None:
    response = _submit(client, dataset_id, _aggregate("total", ["region", "order_date"], "quarter"))
    assert response.status_code == 201, response.text
    assert response.json()["result"]["rows"] == [
        ["A", "2024-01-01", 30.0],
        ["B", "2024-01-01", 1.0],
        ["B", "2024-04-01", 1.0],
        ["C", "2024-04-01", 5.0],
    ]


def test_default_alias_is_accepted(client: TestClient, dataset_id: uuid.UUID) -> None:
    response = _submit(client, dataset_id, _aggregate(None, ["region"]))
    assert response.status_code == 201, response.text
    assert response.json()["result"]["columns"] == ["region", "sum_revenue"]


def test_existing_phase_2_aggregate_request_is_unchanged(client: TestClient, db_engine) -> None:
    dataset_id = _upload(client)  # the Phase 2 sales fixture
    created = _submit(client, dataset_id, OPERATION_BODIES["aggregate"])
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["result"]["columns"] == ["region", "total"]
    assert body["result"]["rows"] == [["East", 40.25], ["North", 40.5], ["South", 20.0]]
    assert body["parameters"] == STORED_PARAMETERS["aggregate"]
    assert _fresh_record(db_engine, body["record_id"]).parameters == STORED_PARAMETERS["aggregate"]
