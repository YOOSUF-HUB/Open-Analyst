"""
Aggregation output names must not collide with ``group_by`` columns.

DuckDB binds ``ORDER BY <name>`` to a SELECT alias before a table column, and
compares identifiers ignoring ASCII case.  An aggregation alias equal to a
grouping column (``SUM(x) AS "region"`` or ``AS "REGION"``) therefore made
grouped results sort by the aggregate instead of the group, with ties in no
fixed order, and produced duplicate output column names.  The builder now
rejects such requests before DuckDB runs.
"""

from __future__ import annotations

import duckdb
import pandas as pd
import pytest

from app.config import Settings
from app.schemas.analysis import AggregateRequest, AggregationSpec, TimeBucket
from app.services.analysis import engine
from app.services.analysis.engine import execute_on_frame, validate_analysis_request
from app.services.analysis.exceptions import DuplicateAliasError
from app.services.analysis.query_builder import build_aggregate_query
from tests.unit.test_query_builder import _make_profile

PROFILE = _make_profile(
    ("region", "categorical"),
    ("order_date", "datetime"),
    ("revenue", "numeric"),
    ("sum_revenue", "numeric"),
)

# Revenue totals (A=30, B=2, C=5) sort differently from the region names.
FRAME = pd.DataFrame(
    {
        "region": ["A", "B", "B", "C"],
        "order_date": pd.to_datetime(["2024-01-05", "2024-01-06", "2024-04-02", "2024-04-03"]),
        "revenue": [30.0, 1.0, 1.0, 5.0],
        "sum_revenue": [0.0, 0.0, 0.0, 0.0],
    }
)

SETTINGS = Settings()  # type: ignore[call-arg]


def _request(
    alias: str | None,
    group_by: list[str] | None = None,
    bucket: TimeBucket | None = None,
    column: str = "revenue",
) -> AggregateRequest:
    return AggregateRequest(
        group_by=group_by if group_by is not None else ["region"],
        aggregations=[AggregationSpec(function="SUM", column=column, alias=alias)],
        time_bucket=bucket,
    )


MONTH = TimeBucket(column="order_date", unit="month")


# ---------------------------------------------------------------------------
# Why: DuckDB's binding rule (a canary — if DuckDB changes, revisit the check)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("alias", ['"region"', '"REGION"'])
def test_duckdb_orders_by_a_colliding_alias_instead_of_the_column(alias: str) -> None:
    conn = duckdb.connect()
    try:
        conn.register("dataset", FRAME)
        rows = conn.execute(
            f'SELECT "region", SUM("revenue") AS {alias} FROM dataset '
            'GROUP BY "region" ORDER BY "region"'
        ).fetchall()
    finally:
        conn.close()
    assert [r[0] for r in rows] == ["B", "C", "A"]  # sorted by the sum, not the region


# ---------------------------------------------------------------------------
# Rejected collisions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("alias", ["region", "REGION", "Region", "rEgIoN"])
def test_alias_colliding_with_group_by_column_is_rejected(alias: str) -> None:
    with pytest.raises(DuplicateAliasError, match="collides with the 'group_by' column 'region'"):
        build_aggregate_query(_request(alias), PROFILE)


@pytest.mark.parametrize("alias", ["region", "REGION"])
def test_alias_colliding_with_second_group_by_column_is_rejected(alias: str) -> None:
    req = _request(alias, group_by=["order_date", "region"])
    with pytest.raises(DuplicateAliasError):
        build_aggregate_query(req, PROFILE)


@pytest.mark.parametrize("alias", ["region", "REGION"])
def test_alias_colliding_with_group_by_column_is_rejected_with_time_bucket(alias: str) -> None:
    req = _request(alias, group_by=["region", "order_date"], bucket=MONTH)
    with pytest.raises(DuplicateAliasError, match="'group_by' column 'region'"):
        build_aggregate_query(req, PROFILE)


@pytest.mark.parametrize("alias", ["order_date", "ORDER_DATE"])
def test_alias_colliding_with_bucketed_group_by_column_is_rejected(alias: str) -> None:
    """The rule covers every ``group_by`` column, including the bucketed one."""
    req = _request(alias, group_by=["order_date"], bucket=MONTH)
    with pytest.raises(DuplicateAliasError, match="'group_by' column 'order_date'"):
        build_aggregate_query(req, PROFILE)


def test_default_alias_colliding_with_group_by_column_is_rejected() -> None:
    """``SUM(revenue)`` defaults to ``sum_revenue``, here also a grouping column."""
    req = _request(None, group_by=["sum_revenue"])
    with pytest.raises(DuplicateAliasError, match="'sum_revenue'"):
        build_aggregate_query(req, PROFILE)


@pytest.mark.parametrize("alias", ["ORDER_DATE_MONTH", "Order_Date_Month", "order_date_month"])
def test_time_bucket_label_collision_ignores_case(alias: str) -> None:
    req = _request(alias, group_by=["order_date"], bucket=MONTH)
    with pytest.raises(DuplicateAliasError, match="time bucket output column"):
        build_aggregate_query(req, PROFILE)


def test_time_bucket_label_colliding_with_group_by_column_ignores_case() -> None:
    profile = _make_profile(
        ("order_date", "datetime"), ("ORDER_DATE_MONTH", "categorical"), ("revenue", "numeric")
    )
    req = AggregateRequest(
        group_by=["order_date", "ORDER_DATE_MONTH"],
        aggregations=[AggregationSpec(function="SUM", column="revenue", alias="total")],
        time_bucket=MONTH,
    )
    with pytest.raises(DuplicateAliasError, match="time bucket output column"):
        build_aggregate_query(req, profile)


def test_collision_is_rejected_by_validation_before_duckdb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_connection(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("DuckDB must not be opened for an invalid request")

    monkeypatch.setattr(engine.duckdb, "connect", no_connection)
    with pytest.raises(DuplicateAliasError):
        validate_analysis_request(_request("REGION"), PROFILE, settings=SETTINGS)
    with pytest.raises(DuplicateAliasError):
        execute_on_frame(_request("region"), PROFILE, FRAME, settings=SETTINGS)


# ---------------------------------------------------------------------------
# Accepted names keep working and order by the group
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "alias", [None, "total", "region_total", "regions", "total_revenue", "Total"]
)
def test_non_colliding_aliases_are_accepted(alias: str | None) -> None:
    q = build_aggregate_query(_request(alias), PROFILE)
    assert q.sql.endswith('GROUP BY "region" ORDER BY "region" LIMIT 10000')


def test_alias_may_equal_a_column_that_is_not_grouped() -> None:
    """Only grouping columns are reserved; a non-grouped column name is fine."""
    build_aggregate_query(_request("revenue"), PROFILE)


def test_aliases_differing_only_in_case_from_each_other_are_unchanged() -> None:
    """Alias-to-alias comparison stays exact (no ordering impact; out of scope)."""
    req = AggregateRequest(
        group_by=["region"],
        aggregations=[
            AggregationSpec(function="SUM", column="revenue", alias="total"),
            AggregationSpec(function="MAX", column="revenue", alias="TOTAL"),
        ],
    )
    build_aggregate_query(req, PROFILE)


def test_ungrouped_aggregate_alias_is_unrestricted() -> None:
    build_aggregate_query(_request("region", group_by=[]), PROFILE)


def test_non_colliding_alias_orders_by_the_group_column() -> None:
    """The ordering the collision used to break: groups sort by name, not by total."""
    result = execute_on_frame(_request("total"), PROFILE, FRAME, settings=SETTINGS)
    assert result.columns == ["region", "total"]
    assert result.rows == [["A", 30.0], ["B", 2.0], ["C", 5.0]]


def test_non_colliding_alias_with_time_bucket_orders_by_group_then_bucket() -> None:
    req = _request("total", group_by=["region", "order_date"], bucket=MONTH)
    result = execute_on_frame(req, PROFILE, FRAME, settings=SETTINGS)
    assert result.columns == ["region", "order_date_month", "total"]
    assert result.rows == [
        ["A", "2024-01-01", 30.0],
        ["B", "2024-01-01", 1.0],
        ["B", "2024-04-01", 1.0],
        ["C", "2024-04-01", 5.0],
    ]
