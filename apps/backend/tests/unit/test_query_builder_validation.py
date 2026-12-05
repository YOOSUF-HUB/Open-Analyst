"""
M3 validation added to the query builder during M4:

- aggregation function / logical type compatibility
- filter value / logical type compatibility
- settings-driven request limits (conditions, sort columns, group-by, aggregations)
- duplicate column names in describe / correlate / group_by
- target_columns metadata on describe / correlate
"""

from __future__ import annotations

import pytest

from app.schemas.analysis import (
    AggregateRequest,
    AggregationSpec,
    CorrelateRequest,
    DescribeRequest,
    FilterCondition,
    FilterRequest,
    SortColumn,
    SortRequest,
)
from app.services.analysis.exceptions import (
    ColumnTypeError,
    QueryBuilderError,
    ResourceLimitError,
)
from app.services.analysis.query_builder import (
    build_aggregate_query,
    build_correlate_query,
    build_describe_query,
    build_filter_query,
    build_sort_query,
)
from tests.unit.test_query_builder import PROFILE

# ---------------------------------------------------------------------------
# Aggregation / type compatibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("function", ["SUM", "AVG", "MEDIAN", "STDDEV"])
@pytest.mark.parametrize("column", ["city", "bio", "active", "joined_at"])
def test_numeric_only_aggregations_reject_non_numeric(function: str, column: str) -> None:
    req = AggregateRequest(aggregations=[AggregationSpec(function=function, column=column)])
    with pytest.raises(ColumnTypeError, match="requires a numeric column"):
        build_aggregate_query(req, PROFILE)


@pytest.mark.parametrize("function", ["COUNT", "DISTINCT_COUNT", "MIN", "MAX"])
@pytest.mark.parametrize("column", ["age", "city", "bio", "active", "joined_at"])
def test_type_agnostic_aggregations_accept_any_type(function: str, column: str) -> None:
    req = AggregateRequest(aggregations=[AggregationSpec(function=function, column=column)])
    build_aggregate_query(req, PROFILE)


def test_grouped_aggregate_is_ordered_by_group_columns() -> None:
    req = AggregateRequest(
        group_by=["city"], aggregations=[AggregationSpec(function="SUM", column="salary")]
    )
    q = build_aggregate_query(req, PROFILE)
    assert 'GROUP BY "city" ORDER BY "city" LIMIT' in q.sql


def test_duplicate_group_by_rejected() -> None:
    req = AggregateRequest(
        group_by=["city", "city"], aggregations=[AggregationSpec(function="COUNT", column="age")]
    )
    with pytest.raises(QueryBuilderError, match="Duplicate"):
        build_aggregate_query(req, PROFILE)


# ---------------------------------------------------------------------------
# Filter value / type compatibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("age", "30"),  # numeric needs a number
        ("age", True),  # bool is not a number
        ("age", float("nan")),
        ("age", float("inf")),
        ("active", 1),  # boolean needs a bool
        ("active", "true"),
        ("city", 5),  # categorical needs a string
        ("bio", 1.5),  # text needs a string
        ("joined_at", 20240101),  # datetime needs ISO text
        ("joined_at", "not a date"),
        ("joined_at", "2024-13-01"),
        ("joined_at", "2024-01-01T00:00:00+02:00"),  # offsets rejected
    ],
)
def test_filter_value_type_mismatch_rejected(column: str, value: object) -> None:
    req = FilterRequest(conditions=[FilterCondition(column=column, operator="eq", value=value)])
    with pytest.raises(ColumnTypeError):
        build_filter_query(req, PROFILE)


@pytest.mark.parametrize(
    ("value", "bound"),
    [
        ("2024-01-31", "2024-01-31"),
        ("20240131", "2024-01-31"),
        ("2024-01-31T09:30:00", "2024-01-31 09:30:00"),
        ("2024-01-31 09:30", "2024-01-31 09:30:00"),
        ("2024-01-31T00:00:00", "2024-01-31 00:00:00"),
    ],
)
def test_datetime_filter_value_normalised(value: str, bound: str) -> None:
    req = FilterRequest(
        conditions=[FilterCondition(column="joined_at", operator="gte", value=value)]
    )
    assert build_filter_query(req, PROFILE).parameters == [bound]


def test_numeric_filter_accepts_int_and_float() -> None:
    req = FilterRequest(
        conditions=[
            FilterCondition(column="age", operator="gt", value=18),
            FilterCondition(column="salary", operator="lt", value=1.5e5),
        ]
    )
    assert build_filter_query(req, PROFILE).parameters == [18, 1.5e5]


# ---------------------------------------------------------------------------
# Settings-driven limits
# ---------------------------------------------------------------------------


def test_filter_condition_limit() -> None:
    conds = [FilterCondition(column="age", operator="gt", value=i) for i in range(4)]
    req = FilterRequest(conditions=conds)
    build_filter_query(req, PROFILE, max_filter_conditions=4)
    with pytest.raises(ResourceLimitError, match="filter conditions"):
        build_filter_query(req, PROFILE, max_filter_conditions=3)


def test_sort_column_limit() -> None:
    req = SortRequest(columns=[SortColumn(column=c) for c in ["age", "salary", "city"]])
    build_sort_query(req, PROFILE, max_sort_columns=3)
    with pytest.raises(ResourceLimitError, match="sort columns"):
        build_sort_query(req, PROFILE, max_sort_columns=2)


def test_group_by_limit() -> None:
    req = AggregateRequest(
        group_by=["city", "active"], aggregations=[AggregationSpec(function="COUNT", column="age")]
    )
    with pytest.raises(ResourceLimitError, match="group-by"):
        build_aggregate_query(req, PROFILE, max_group_by_columns=1)


def test_aggregation_count_limit() -> None:
    req = AggregateRequest(
        aggregations=[
            AggregationSpec(function="SUM", column="age"),
            AggregationSpec(function="AVG", column="age"),
        ]
    )
    with pytest.raises(ResourceLimitError, match="aggregations"):
        build_aggregate_query(req, PROFILE, max_aggregations=1)


# ---------------------------------------------------------------------------
# Describe / correlate target resolution
# ---------------------------------------------------------------------------


def test_describe_target_columns_auto() -> None:
    q = build_describe_query(DescribeRequest(), PROFILE)
    assert q.target_columns == ["age", "salary"]


def test_correlate_target_columns_explicit_order_kept() -> None:
    q = build_correlate_query(CorrelateRequest(columns=["salary", "age"]), PROFILE)
    assert q.target_columns == ["salary", "age"]


@pytest.mark.parametrize("builder", [build_describe_query, build_correlate_query])
def test_duplicate_numeric_targets_rejected(builder) -> None:
    req_cls = DescribeRequest if builder is build_describe_query else CorrelateRequest
    with pytest.raises(QueryBuilderError, match="Duplicate"):
        builder(req_cls(columns=["age", "age"]), PROFILE)
