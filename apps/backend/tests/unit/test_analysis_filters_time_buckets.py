"""
Unit tests for the Phase 3 M4.1 engine extensions.

- Optional ``filters`` on aggregate, describe and correlate (AND semantics,
  built by the same condition builder as ``filter``)
- Optional ``time_bucket`` on aggregate (month / quarter bucket-start dates)
- Serialisation: unset new fields are left out of stored parameters

Security focus: filter values must appear only in ``parameters``, never in
the SQL text; bucket units are allowlisted; identifiers stay quoted.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest
from pydantic import TypeAdapter, ValidationError

from app.config import Settings
from app.schemas.analysis import (
    MAX_FILTER_CONDITIONS_CEILING,
    AggregateRequest,
    AggregationSpec,
    AnalysisRequest,
    CorrelateRequest,
    DescribeRequest,
    FilterCondition,
    FilterRequest,
    TimeBucket,
)
from app.services.analysis import engine
from app.services.analysis.engine import execute_on_frame, validate_analysis_request
from app.services.analysis.exceptions import (
    ColumnTypeError,
    DuplicateAliasError,
    QueryBuilderError,
    ResourceLimitError,
    UnknownColumnError,
)
from app.services.analysis.query_builder import (
    build_aggregate_query,
    build_correlate_query,
    build_describe_query,
    build_filter_query,
    time_bucket_label,
)
from app.services.profiling.profiler import profile_dataframe
from tests.unit.test_query_builder import _make_profile

PROFILE = _make_profile(
    ("order_date", "datetime"),
    ("region", "categorical"),
    ("revenue", "numeric"),
    ("units", "numeric"),
    ("note", "text"),
)

ADAPTER: TypeAdapter[AnalysisRequest] = TypeAdapter(AnalysisRequest)

INJECTION = "x'; DROP TABLE dataset; --"


def _two_filters() -> list[FilterCondition]:
    return [
        FilterCondition(column="region", operator="eq", value="North"),
        FilterCondition(column="revenue", operator="gte", value=100),
    ]


def _bucket(unit: str = "month", column: str = "order_date") -> TimeBucket:
    return TimeBucket(column=column, unit=unit)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# SQL generation — filters
# ---------------------------------------------------------------------------


def test_aggregate_filters_sql_and_parameter_order() -> None:
    req = AggregateRequest(
        group_by=["region"],
        aggregations=[AggregationSpec(function="SUM", column="revenue")],
        filters=_two_filters(),
    )
    q = build_aggregate_query(req, PROFILE, max_result_rows=50)
    assert q.sql == (
        'SELECT "region", SUM("revenue") AS "sum_revenue" FROM dataset '
        'WHERE "region" = ? AND "revenue" >= ? '
        'GROUP BY "region" ORDER BY "region" LIMIT 50'
    )
    assert q.parameters == ["North", 100]


def test_ungrouped_aggregate_with_filters() -> None:
    req = AggregateRequest(
        aggregations=[AggregationSpec(function="COUNT", column="revenue")],
        filters=[FilterCondition(column="units", operator="lt", value=3)],
    )
    q = build_aggregate_query(req, PROFILE, max_result_rows=10)
    assert q.sql == (
        'SELECT COUNT("revenue") AS "count_revenue" FROM dataset WHERE "units" < ? LIMIT 10'
    )
    assert q.parameters == [3]


def test_describe_filters_sql_and_parameter_order() -> None:
    req = DescribeRequest(columns=["revenue"], filters=_two_filters())
    q = build_describe_query(req, PROFILE)
    assert q.sql.endswith(' FROM dataset WHERE "region" = ? AND "revenue" >= ?')
    assert q.parameters == ["North", 100]
    assert q.target_columns == ["revenue"]


def test_correlate_filters_sql_and_parameter_order() -> None:
    req = CorrelateRequest(columns=["revenue", "units"], filters=_two_filters())
    q = build_correlate_query(req, PROFILE)
    assert q.sql == (
        'SELECT CORR("revenue", "units") AS "revenue__units" FROM dataset '
        'WHERE "region" = ? AND "revenue" >= ?'
    )
    assert q.parameters == ["North", 100]


def test_parameter_order_follows_condition_order_across_operators() -> None:
    """Null checks bind nothing; LIKE values are escaped; order is preserved."""
    req = DescribeRequest(
        columns=["revenue"],
        filters=[
            FilterCondition(column="region", operator="neq", value="South"),
            FilterCondition(column="units", operator="is_not_null"),
            FilterCondition(column="note", operator="contains", value="a_b"),
            FilterCondition(column="revenue", operator="lt", value=20.5),
        ],
    )
    q = build_describe_query(req, PROFILE)
    assert q.sql.endswith(
        ' FROM dataset WHERE "region" != ? AND "units" IS NOT NULL'
        ' AND "note" LIKE ? ESCAPE \'\\\' AND "revenue" < ?'
    )
    assert q.parameters == ["South", r"%a\_b%", 20.5]


def test_where_clause_matches_filter_operation() -> None:
    """Optional filters reuse the filter builder: identical WHERE and parameters."""
    filters = _two_filters()
    filter_q = build_filter_query(FilterRequest(conditions=filters), PROFILE)
    describe_q = build_describe_query(
        DescribeRequest(columns=["revenue"], filters=filters), PROFILE
    )
    where = filter_q.sql.split(" FROM dataset ")[1].rsplit(" LIMIT ", 1)[0]
    assert describe_q.sql.endswith(" FROM dataset " + where)
    assert describe_q.parameters == filter_q.parameters


@pytest.mark.parametrize(
    "request_",
    [
        AggregateRequest(
            group_by=["region"],
            aggregations=[AggregationSpec(function="SUM", column="revenue")],
            filters=[FilterCondition(column="region", operator="eq", value=INJECTION)],
        ),
        DescribeRequest(filters=[FilterCondition(column="region", operator="eq", value=INJECTION)]),
        CorrelateRequest(
            filters=[FilterCondition(column="region", operator="eq", value=INJECTION)]
        ),
    ],
    ids=["aggregate", "describe", "correlate"],
)
def test_filter_values_are_never_interpolated(request_: object) -> None:
    builders = {
        AggregateRequest: build_aggregate_query,
        DescribeRequest: build_describe_query,
        CorrelateRequest: build_correlate_query,
    }
    q = builders[type(request_)](request_, PROFILE)  # type: ignore[index, operator]
    assert INJECTION not in q.sql
    assert "DROP" not in q.sql
    assert q.parameters == [INJECTION]


def test_filter_on_unknown_column_is_rejected() -> None:
    req = DescribeRequest(filters=[FilterCondition(column="missing", operator="eq", value=1)])
    with pytest.raises(UnknownColumnError):
        build_describe_query(req, PROFILE)


def test_filter_operator_type_allowlist_still_applies() -> None:
    req = CorrelateRequest(
        filters=[FilterCondition(column="revenue", operator="contains", value="1")]
    )
    with pytest.raises(ColumnTypeError):
        build_correlate_query(req, PROFILE)


def test_unset_filters_leave_sql_unchanged() -> None:
    plain = DescribeRequest(columns=["revenue"])
    q = build_describe_query(plain, PROFILE)
    assert "WHERE" not in q.sql
    assert q.parameters == []


# ---------------------------------------------------------------------------
# Too many filter conditions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "build",
    [
        lambda f, limit: build_aggregate_query(
            AggregateRequest(
                aggregations=[AggregationSpec(function="COUNT", column="revenue")], filters=f
            ),
            PROFILE,
            max_filter_conditions=limit,
        ),
        lambda f, limit: build_describe_query(
            DescribeRequest(filters=f), PROFILE, max_filter_conditions=limit
        ),
        lambda f, limit: build_correlate_query(
            CorrelateRequest(filters=f), PROFILE, max_filter_conditions=limit
        ),
    ],
    ids=["aggregate", "describe", "correlate"],
)
def test_too_many_filter_conditions_hits_resource_limit(build: object) -> None:
    filters = [FilterCondition(column="units", operator="gt", value=i) for i in range(3)]
    build(filters, 3)  # type: ignore[operator]  # at the limit: fine
    with pytest.raises(ResourceLimitError):
        build(filters, 2)  # type: ignore[operator]


@pytest.mark.parametrize("operation", ["aggregate", "describe", "correlate"])
def test_filters_above_schema_ceiling_are_rejected(operation: str) -> None:
    body: dict[str, object] = {
        "operation": operation,
        "filters": [
            {"column": "units", "operator": "gt", "value": i}
            for i in range(MAX_FILTER_CONDITIONS_CEILING + 1)
        ],
    }
    if operation == "aggregate":
        body["aggregations"] = [{"function": "COUNT", "column": "units"}]
    with pytest.raises(ValidationError):
        ADAPTER.validate_python(body)


@pytest.mark.parametrize("operation", ["aggregate", "describe", "correlate"])
def test_empty_filters_list_is_rejected(operation: str) -> None:
    body: dict[str, object] = {"operation": operation, "filters": []}
    if operation == "aggregate":
        body["aggregations"] = [{"function": "COUNT", "column": "units"}]
    with pytest.raises(ValidationError):
        ADAPTER.validate_python(body)


def test_settings_limit_applies_through_engine_validation() -> None:
    settings = Settings(max_filter_conditions=1)  # type: ignore[call-arg]
    req = DescribeRequest(filters=_two_filters())
    with pytest.raises(ResourceLimitError):
        validate_analysis_request(req, PROFILE, settings=settings)


# ---------------------------------------------------------------------------
# SQL generation — time buckets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("unit", ["month", "quarter"])
def test_time_bucket_sql(unit: str) -> None:
    req = AggregateRequest(
        group_by=["region", "order_date"],
        aggregations=[AggregationSpec(function="SUM", column="revenue")],
        time_bucket=_bucket(unit),
    )
    q = build_aggregate_query(req, PROFILE, max_result_rows=100)
    expr = f"CAST(date_trunc('{unit}', \"order_date\") AS DATE)"
    assert q.sql == (
        f'SELECT "region", {expr} AS "order_date_{unit}", SUM("revenue") AS "sum_revenue" '
        f'FROM dataset GROUP BY "region", {expr} ORDER BY "region", {expr} LIMIT 100'
    )
    assert q.parameters == []


def test_time_bucket_with_filters_places_where_before_group_by() -> None:
    req = AggregateRequest(
        group_by=["order_date"],
        aggregations=[AggregationSpec(function="COUNT", column="revenue")],
        time_bucket=_bucket("quarter"),
        filters=[FilterCondition(column="region", operator="eq", value="North")],
    )
    q = build_aggregate_query(req, PROFILE)
    assert ' FROM dataset WHERE "region" = ? GROUP BY ' in q.sql
    assert q.parameters == ["North"]


def test_time_bucket_label() -> None:
    assert time_bucket_label(_bucket("month")) == "order_date_month"
    assert time_bucket_label(_bucket("quarter")) == "order_date_quarter"


def test_time_bucket_label_with_special_characters_is_quoted() -> None:
    profile = _make_profile(('order "date"', "datetime"), ("revenue", "numeric"))
    req = AggregateRequest(
        group_by=['order "date"'],
        aggregations=[AggregationSpec(function="SUM", column="revenue")],
        time_bucket=TimeBucket(column='order "date"', unit="month"),
    )
    q = build_aggregate_query(req, profile)
    assert 'AS "order ""date""_month"' in q.sql
    assert 'date_trunc(\'month\', "order ""date""")' in q.sql


# ---------------------------------------------------------------------------
# Invalid time bucket configurations
# ---------------------------------------------------------------------------


def test_time_bucket_unknown_column() -> None:
    req = AggregateRequest(
        group_by=["region"],
        aggregations=[AggregationSpec(function="SUM", column="revenue")],
        time_bucket=_bucket(column="shipped_at"),
    )
    with pytest.raises(UnknownColumnError):
        build_aggregate_query(req, PROFILE)


@pytest.mark.parametrize("column", ["region", "revenue", "note"])
def test_time_bucket_non_datetime_column(column: str) -> None:
    req = AggregateRequest(
        group_by=[column],
        aggregations=[AggregationSpec(function="COUNT", column="revenue")],
        time_bucket=_bucket(column=column),
    )
    with pytest.raises(ColumnTypeError):
        build_aggregate_query(req, PROFILE)


def test_time_bucket_column_must_be_in_group_by() -> None:
    req = AggregateRequest(
        group_by=["region"],
        aggregations=[AggregationSpec(function="SUM", column="revenue")],
        time_bucket=_bucket(),
    )
    with pytest.raises(QueryBuilderError, match="group_by"):
        build_aggregate_query(req, PROFILE)


def test_time_bucket_without_group_by() -> None:
    req = AggregateRequest(
        aggregations=[AggregationSpec(function="SUM", column="revenue")],
        time_bucket=_bucket(),
    )
    with pytest.raises(QueryBuilderError, match="group_by"):
        build_aggregate_query(req, PROFILE)


@pytest.mark.parametrize("unit", ["week", "year", "MONTH", "", "month'); DROP TABLE dataset; --"])
def test_time_bucket_invalid_unit_rejected_by_schema(unit: str) -> None:
    with pytest.raises(ValidationError):
        ADAPTER.validate_python(
            {
                "operation": "aggregate",
                "group_by": ["order_date"],
                "aggregations": [{"function": "COUNT", "column": "revenue"}],
                "time_bucket": {"column": "order_date", "unit": unit},
            }
        )


def test_time_bucket_invalid_unit_rejected_by_builder() -> None:
    """Defence in depth: the builder allowlists units even if the schema is bypassed."""
    bucket = TimeBucket.model_construct(column="order_date", unit="week")
    req = AggregateRequest.model_construct(
        operation="aggregate",
        group_by=["order_date"],
        aggregations=[AggregationSpec(function="COUNT", column="revenue")],
        filters=None,
        time_bucket=bucket,
    )
    with pytest.raises(QueryBuilderError, match="time bucket unit"):
        build_aggregate_query(req, PROFILE)


@pytest.mark.parametrize(
    "body",
    [
        {"time_bucket": {"column": "", "unit": "month"}},
        {"time_bucket": {"unit": "month"}},
        {"time_bucket": {"column": "order_date"}},
    ],
)
def test_time_bucket_shape_validation(body: dict[str, object]) -> None:
    payload = {
        "operation": "aggregate",
        "group_by": ["order_date"],
        "aggregations": [{"function": "COUNT", "column": "revenue"}],
        **body,
    }
    with pytest.raises(ValidationError):
        ADAPTER.validate_python(payload)


def test_time_bucket_is_ignored_on_describe_and_correlate() -> None:
    """Request models ignore unknown fields (existing convention); a stray
    ``time_bucket`` is neither applied nor stored."""
    for operation in ("describe", "correlate"):
        req = ADAPTER.validate_python(
            {"operation": operation, "time_bucket": {"column": "order_date", "unit": "month"}}
        )
        assert "time_bucket" not in req.model_dump(mode="json")


# ---------------------------------------------------------------------------
# Label collisions
# ---------------------------------------------------------------------------


def test_bucket_label_collides_with_explicit_alias() -> None:
    req = AggregateRequest(
        group_by=["order_date"],
        aggregations=[
            AggregationSpec(function="SUM", column="revenue", alias="order_date_month"),
        ],
        time_bucket=_bucket(),
    )
    with pytest.raises(DuplicateAliasError, match="order_date_month"):
        build_aggregate_query(req, PROFILE)


def test_bucket_label_collides_with_auto_alias() -> None:
    """``SUM(month)`` auto-aliases to ``sum_month``, the label of bucketing ``sum`` by month."""
    profile = _make_profile(("sum", "datetime"), ("month", "numeric"))
    req = AggregateRequest(
        group_by=["sum"],
        aggregations=[AggregationSpec(function="SUM", column="month")],
        time_bucket=TimeBucket(column="sum", unit="month"),
    )
    # Auto alias "sum_month" equals the bucket label "sum_month".
    with pytest.raises(DuplicateAliasError, match="sum_month"):
        build_aggregate_query(req, profile)


def test_bucket_label_collides_with_another_group_by_column() -> None:
    profile = _make_profile(
        ("order_date", "datetime"), ("order_date_month", "categorical"), ("revenue", "numeric")
    )
    req = AggregateRequest(
        group_by=["order_date", "order_date_month"],
        aggregations=[AggregationSpec(function="SUM", column="revenue")],
        time_bucket=_bucket(),
    )
    with pytest.raises(DuplicateAliasError, match="order_date_month"):
        build_aggregate_query(req, profile)


def test_bucket_label_may_reuse_its_own_source_column_name_space() -> None:
    """A dataset column named like the label is fine when it is not an output column."""
    profile = _make_profile(
        ("order_date", "datetime"), ("order_date_month", "categorical"), ("revenue", "numeric")
    )
    req = AggregateRequest(
        group_by=["order_date"],
        aggregations=[AggregationSpec(function="SUM", column="revenue")],
        time_bucket=_bucket(),
    )
    q = build_aggregate_query(req, profile)
    assert 'AS "order_date_month"' in q.sql


# ---------------------------------------------------------------------------
# Serialisation of stored parameters
# ---------------------------------------------------------------------------


def test_unset_new_fields_are_omitted_from_dumps() -> None:
    agg = AggregateRequest(aggregations=[AggregationSpec(function="COUNT", column="units")])
    for dumped in (agg.model_dump(mode="json"), agg.model_dump()):
        assert "filters" not in dumped and "time_bucket" not in dumped
    assert "filters" not in DescribeRequest().model_dump(mode="json")
    assert "filters" not in CorrelateRequest().model_dump(mode="json")
    assert '"filters"' not in agg.model_dump_json()


def test_set_new_fields_are_included_and_round_trip() -> None:
    agg = AggregateRequest(
        group_by=["order_date"],
        aggregations=[AggregationSpec(function="SUM", column="revenue")],
        filters=[FilterCondition(column="region", operator="eq", value="North")],
        time_bucket=_bucket("quarter"),
    )
    dumped = agg.model_dump(mode="json")
    assert dumped["filters"] == [{"column": "region", "operator": "eq", "value": "North"}]
    assert dumped["time_bucket"] == {"column": "order_date", "unit": "quarter"}
    assert ADAPTER.validate_python(dumped) == agg

    for req in (
        DescribeRequest(filters=[FilterCondition(column="units", operator="is_null")]),
        CorrelateRequest(filters=[FilterCondition(column="units", operator="is_null")]),
    ):
        dumped = req.model_dump(mode="json")
        # The filter condition keeps its own existing convention (value: None included).
        assert dumped["filters"] == [{"column": "units", "operator": "is_null", "value": None}]
        assert ADAPTER.validate_python(dumped) == req


def test_explicit_null_new_fields_are_omitted() -> None:
    req = ADAPTER.validate_python({"operation": "describe", "columns": None, "filters": None})
    assert req.model_dump(mode="json") == {"operation": "describe", "columns": None}


def test_serialisation_schema_still_lists_fields() -> None:
    """The omitting serializer must not blank the OpenAPI serialisation schema."""
    schema = AggregateRequest.model_json_schema(mode="serialization")
    assert {"filters", "time_bucket", "group_by", "aggregations"} <= set(schema["properties"])


# ---------------------------------------------------------------------------
# Execution against DuckDB — results checked against pandas
# ---------------------------------------------------------------------------


@pytest.fixture
def sales() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "order_date": pd.to_datetime(
                [
                    "2024-01-05",
                    "2024-01-31",
                    "2024-02-10",
                    "2024-03-31",
                    "2024-04-01",
                    "2024-06-15",
                    "2024-07-20",
                    "2024-12-31",
                    None,
                    "2023-12-31",
                ]
            ),
            "region": [
                "North",
                "South",
                "North",
                "North",
                "South",
                "North",
                "South",
                "North",
                "North",
                "South",
            ],
            "revenue": [100.0, 250.0, 80.0, 300.0, 50.0, 120.0, 400.0, 90.0, 70.0, 10.0],
            "units": [1.0, 5.0, 2.0, 6.0, 1.0, 2.0, 8.0, 3.0, 1.0, 1.0],
        }
    )


SETTINGS = Settings()  # type: ignore[call-arg]


def _run(request: object, frame: pd.DataFrame):  # noqa: ANN202
    profile = profile_dataframe(frame, "t.csv", "csv")
    return execute_on_frame(request, profile, frame, settings=SETTINGS)  # type: ignore[arg-type]


def _start_of(ts: pd.Timestamp, unit: str) -> str:
    if unit == "month":
        return ts.to_period("M").start_time.date().isoformat()
    return ts.to_period("Q").start_time.date().isoformat()


@pytest.mark.parametrize("unit", ["month", "quarter"])
def test_time_bucket_execution_matches_pandas(sales: pd.DataFrame, unit: str) -> None:
    result = _run(
        AggregateRequest(
            group_by=["order_date"],
            aggregations=[
                AggregationSpec(function="SUM", column="revenue"),
                AggregationSpec(function="COUNT", column="units"),
            ],
            time_bucket=_bucket(unit),
        ),
        sales,
    )
    assert result.columns == [f"order_date_{unit}", "sum_revenue", "count_units"]

    dated = sales.dropna(subset=["order_date"])
    keys = dated["order_date"].map(lambda t: _start_of(t, unit))
    expected = (
        dated.assign(bucket=keys)
        .groupby("bucket", sort=True)
        .agg(sum_revenue=("revenue", "sum"), count_units=("units", "count"))
        .reset_index()
    )
    expected_rows = [
        [r.bucket, float(r.sum_revenue), int(r.count_units)] for r in expected.itertuples()
    ]
    null_row = sales[sales["order_date"].isna()]
    expected_rows.append([None, float(null_row["revenue"].sum()), int(len(null_row))])
    assert result.rows == expected_rows


def test_month_and_quarter_bucket_start_dates(sales: pd.DataFrame) -> None:
    month = _run(
        AggregateRequest(
            group_by=["order_date"],
            aggregations=[AggregationSpec(function="COUNT", column="units")],
            time_bucket=_bucket("month"),
        ),
        sales,
    )
    quarter = _run(
        AggregateRequest(
            group_by=["order_date"],
            aggregations=[AggregationSpec(function="COUNT", column="units")],
            time_bucket=_bucket("quarter"),
        ),
        sales,
    )
    # Bucket boundaries: 2024-03-31 stays in March/Q1; 2024-04-01 starts April/Q2;
    # 2023-12-31 stays in the previous year.
    assert [r[0] for r in month.rows] == [
        "2023-12-01", "2024-01-01", "2024-02-01", "2024-03-01", "2024-04-01",
        "2024-06-01", "2024-07-01", "2024-12-01", None,
    ]  # fmt: skip
    assert [r[0] for r in quarter.rows] == [
        "2023-10-01", "2024-01-01", "2024-04-01", "2024-07-01", "2024-10-01", None,
    ]  # fmt: skip


def test_bucket_with_second_group_and_filters_matches_pandas(sales: pd.DataFrame) -> None:
    result = _run(
        AggregateRequest(
            group_by=["region", "order_date"],
            aggregations=[AggregationSpec(function="SUM", column="revenue")],
            time_bucket=_bucket("quarter"),
            filters=[
                FilterCondition(column="revenue", operator="gte", value=80),
                FilterCondition(column="order_date", operator="gte", value="2024-01-01"),
            ],
        ),
        sales,
    )
    subset = sales[(sales["revenue"] >= 80) & (sales["order_date"] >= "2024-01-01")]
    expected = (
        subset.assign(q=subset["order_date"].map(lambda t: _start_of(t, "quarter")))
        .groupby(["region", "q"], sort=True)["revenue"]
        .sum()
        .reset_index()
    )
    assert result.columns == ["region", "order_date_quarter", "sum_revenue"]
    assert result.rows == [[r.region, r.q, float(r.revenue)] for r in expected.itertuples()]


def test_filtered_aggregate_matches_pandas(sales: pd.DataFrame) -> None:
    result = _run(
        AggregateRequest(
            group_by=["region"],
            aggregations=[
                AggregationSpec(function="AVG", column="revenue"),
                AggregationSpec(function="MAX", column="units"),
            ],
            filters=[FilterCondition(column="units", operator="lte", value=5)],
        ),
        sales,
    )
    subset = sales[sales["units"] <= 5]
    expected = subset.groupby("region", sort=True).agg(
        avg_revenue=("revenue", "mean"), max_units=("units", "max")
    )
    assert result.rows == [
        [region, pytest.approx(row.avg_revenue), float(row.max_units)]
        for region, row in expected.iterrows()
    ]


def test_filtered_describe_matches_pandas(sales: pd.DataFrame) -> None:
    result = _run(
        DescribeRequest(
            columns=["revenue"],
            filters=[FilterCondition(column="region", operator="eq", value="North")],
        ),
        sales,
    )
    values = sales.loc[sales["region"] == "North", "revenue"]
    row = dict(zip(result.columns, result.rows[0], strict=True))
    assert row["count"] == len(values)
    assert row["mean"] == pytest.approx(values.mean())
    assert row["median"] == pytest.approx(values.median())
    assert row["std"] == pytest.approx(values.std(ddof=1))
    assert row["min"] == values.min() and row["max"] == values.max()
    assert row["q1"] == pytest.approx(values.quantile(0.25))
    assert row["q3"] == pytest.approx(values.quantile(0.75))


def test_filtered_correlate_matches_pandas(sales: pd.DataFrame) -> None:
    result = _run(
        CorrelateRequest(
            columns=["revenue", "units"],
            filters=[FilterCondition(column="region", operator="eq", value="South")],
        ),
        sales,
    )
    subset = sales.loc[sales["region"] == "South", ["revenue", "units"]]
    expected = subset.corr(method="pearson").loc["revenue", "units"]
    assert result.rows == [
        ["revenue", 1.0, pytest.approx(expected)],
        ["units", pytest.approx(expected), 1.0],
    ]
    unfiltered = sales[["revenue", "units"]].corr().loc["revenue", "units"]
    assert not math.isclose(expected, unfiltered)


def test_correlate_diagnostic_query_uses_the_same_filters(
    sales: pd.DataFrame, monkeypatch: pytest.MonkeyPatch
) -> None:
    executed: list[tuple[str, list[object]]] = []
    original = engine._fetch

    def spy(conn, query):  # noqa: ANN001, ANN202
        executed.append((query.sql, list(query.parameters)))
        return original(conn, query)

    monkeypatch.setattr(engine, "_fetch", spy)
    filters = [
        FilterCondition(column="region", operator="eq", value="South"),
        FilterCondition(column="units", operator="gt", value=1),
    ]
    _run(CorrelateRequest(columns=["revenue", "units"], filters=filters), sales)

    assert len(executed) == 2
    (pair_sql, pair_params), (diag_sql, diag_params) = executed
    where = ' WHERE "region" = ? AND "units" > ?'
    assert pair_sql.endswith(where) and diag_sql.endswith(where)
    assert pair_params == diag_params == ["South", 1]


def test_correlate_diagonal_reflects_filtered_rows() -> None:
    """``units`` varies overall but is constant within ``North``: the filtered
    diagonal must be null, proving the diagnostic query saw the filtered rows."""
    frame = pd.DataFrame(
        {
            "region": ["North", "North", "North", "South", "South"],
            "revenue": [1.0, 2.0, 3.0, 4.0, 5.0],
            "units": [2.0, 2.0, 2.0, 7.0, 9.0],
        }
    )
    unfiltered = _run(CorrelateRequest(columns=["revenue", "units"]), frame)
    assert unfiltered.rows[1][2] == 1.0
    filtered = _run(
        CorrelateRequest(
            columns=["revenue", "units"],
            filters=[FilterCondition(column="region", operator="eq", value="North")],
        ),
        frame,
    )
    assert filtered.rows == [["revenue", 1.0, None], ["units", None, None]]


# ---------------------------------------------------------------------------
# Zero matching rows, empty and single-row correlation
# ---------------------------------------------------------------------------

NO_ROWS = [FilterCondition(column="region", operator="eq", value="Nowhere")]


def test_zero_rows_grouped_aggregate(sales: pd.DataFrame) -> None:
    result = _run(
        AggregateRequest(
            group_by=["order_date"],
            aggregations=[AggregationSpec(function="SUM", column="revenue")],
            time_bucket=_bucket(),
            filters=NO_ROWS,
        ),
        sales,
    )
    assert result.columns == ["order_date_month", "sum_revenue"]
    assert result.rows == [] and result.row_count == 0


def test_zero_rows_ungrouped_aggregate(sales: pd.DataFrame) -> None:
    result = _run(
        AggregateRequest(
            aggregations=[
                AggregationSpec(function="SUM", column="revenue"),
                AggregationSpec(function="COUNT", column="revenue"),
            ],
            filters=NO_ROWS,
        ),
        sales,
    )
    assert result.rows == [[None, 0]]


def test_zero_rows_describe(sales: pd.DataFrame) -> None:
    result = _run(DescribeRequest(columns=["revenue"], filters=NO_ROWS), sales)
    assert result.rows == [["revenue", 0, None, None, None, None, None, None, None]]


def test_zero_rows_correlate(sales: pd.DataFrame) -> None:
    result = _run(CorrelateRequest(columns=["revenue", "units"], filters=NO_ROWS), sales)
    assert result.rows == [["revenue", None, None], ["units", None, None]]


def test_single_row_correlate(sales: pd.DataFrame) -> None:
    result = _run(
        CorrelateRequest(
            columns=["revenue", "units"],
            filters=[FilterCondition(column="revenue", operator="eq", value=400)],
        ),
        sales,
    )
    assert result.rows == [["revenue", None, None], ["units", None, None]]


def test_filter_with_injection_value_matches_nothing_and_leaves_data(sales: pd.DataFrame) -> None:
    before = sales.copy()
    result = _run(
        DescribeRequest(
            columns=["revenue"],
            filters=[FilterCondition(column="region", operator="eq", value=INJECTION)],
        ),
        sales,
    )
    assert result.rows[0][1] == 0
    pd.testing.assert_frame_equal(sales, before)


def test_unfiltered_requests_return_previous_results(sales: pd.DataFrame) -> None:
    """Requests without the new fields behave exactly as before (pandas reference)."""
    agg = _run(
        AggregateRequest(
            group_by=["region"], aggregations=[AggregationSpec(function="SUM", column="revenue")]
        ),
        sales,
    )
    assert agg.rows == [
        [region, float(total)]
        for region, total in sales.groupby("region", sort=True)["revenue"].sum().items()
    ]
    desc = _run(DescribeRequest(columns=["units"]), sales)
    assert desc.rows[0][1] == int(sales["units"].count())
    assert desc.rows[0][2] == pytest.approx(sales["units"].mean())
    corr = _run(CorrelateRequest(columns=["revenue", "units"]), sales)
    assert corr.rows[0][2] == pytest.approx(
        float(np.corrcoef(sales["revenue"], sales["units"])[0, 1])
    )
