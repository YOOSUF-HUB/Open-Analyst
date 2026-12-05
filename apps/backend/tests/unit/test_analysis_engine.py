"""
Tests for app/services/analysis/engine.py — DuckDB execution of built queries.

Coverage:
- Execution of all five operations, nulls, empty data, empty results, duplicates
- Correctness against pandas / NumPy reference calculations
- Validation surfaced as QueryBuilderError before DuckDB runs
- Security: injection strings, special-character identifiers, LIKE wildcards
- Resource safety: row/byte truncation, timeout, connection cleanup, no mutation
- JSON safety: NaN/Infinity never emitted; datetimes serialised as ISO text
"""

from __future__ import annotations

import json
import math

import duckdb
import numpy as np
import pandas as pd
import pytest

from app.config import Settings
from app.schemas.analysis import (
    AggregateRequest,
    AggregationSpec,
    AnalysisResult,
    CorrelateRequest,
    DescribeRequest,
    FilterCondition,
    FilterRequest,
    SortColumn,
    SortRequest,
)
from app.services.analysis import engine
from app.services.analysis.engine import execute_on_frame
from app.services.analysis.exceptions import (
    AnalysisEngineError,
    AnalysisExecutionError,
    AnalysisTimeoutError,
    ColumnTypeError,
    NonFiniteValueError,
    QueryBuilderError,
    ResourceLimitError,
    UnknownColumnError,
)
from app.services.profiling.profiler import profile_dataframe

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _settings(**overrides: object) -> Settings:
    return Settings(**overrides)  # type: ignore[arg-type]


SETTINGS = _settings()


@pytest.fixture
def people() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "age": [25, 30, 35, 40, np.nan, 30],
            "salary": [50_000.0, 75_000.0, 90_000.0, 120_000.0, 60_000.0, 75_000.0],
            "city": ["London", "Paris", "London", "Berlin", None, "Paris"],
            "active": [True, False, True, True, False, False],
            "joined_at": pd.to_datetime(
                ["2021-03-20", "2022-06-01", "2023-01-15", "2020-11-11", None, "2022-06-01"]
            ),
        }
    )


def _run(request, frame: pd.DataFrame, settings: Settings = SETTINGS) -> AnalysisResult:
    profile = profile_dataframe(frame, "t.csv", "csv")
    return execute_on_frame(request, profile, frame, settings=settings)


def _records(result: AnalysisResult) -> list[dict[str, object]]:
    return [dict(zip(result.columns, row, strict=True)) for row in result.rows]


def _assert_strict_json(result: AnalysisResult) -> None:
    # allow_nan=False raises on NaN/Infinity.
    json.dumps(result.model_dump(), allow_nan=False)


# ---------------------------------------------------------------------------
# Filter
# ---------------------------------------------------------------------------


def test_filter_multiple_conditions_and_semantics(people: pd.DataFrame) -> None:
    req = FilterRequest(
        conditions=[
            FilterCondition(column="age", operator="gte", value=30),
            FilterCondition(column="city", operator="neq", value="Berlin"),
            FilterCondition(column="active", operator="eq", value=False),
        ]
    )
    result = _run(req, people)
    expected = people[(people.age >= 30) & (people.city != "Berlin") & (~people.active)]
    assert result.row_count == len(expected) == 2
    assert {r["salary"] for r in _records(result)} == set(expected.salary)
    assert result.truncated is False
    assert result.result_limit == SETTINGS.max_analysis_result_rows
    assert result.columns == list(people.columns)
    _assert_strict_json(result)


def test_filter_null_operators(people: pd.DataFrame) -> None:
    is_null = _run(
        FilterRequest(conditions=[FilterCondition(column="city", operator="is_null")]), people
    )
    not_null = _run(
        FilterRequest(conditions=[FilterCondition(column="age", operator="is_not_null")]), people
    )
    assert is_null.row_count == 1
    assert _records(is_null)[0]["city"] is None
    assert not_null.row_count == 5


def test_filter_comparison_excludes_nulls(people: pd.DataFrame) -> None:
    """SQL three-valued logic: NULL never satisfies a comparison (matches pandas)."""
    result = _run(
        FilterRequest(conditions=[FilterCondition(column="age", operator="lt", value=1000)]),
        people,
    )
    assert result.row_count == int((people.age < 1000).sum()) == 5


def test_filter_datetime_and_boolean(people: pd.DataFrame) -> None:
    req = FilterRequest(
        conditions=[
            FilterCondition(column="joined_at", operator="gt", value="2022-01-01"),
            FilterCondition(column="active", operator="eq", value=True),
        ]
    )
    rows = _records(_run(req, people))
    assert len(rows) == 1
    assert rows[0]["joined_at"] == "2023-01-15T00:00:00"
    assert rows[0]["active"] is True


def test_filter_empty_result(people: pd.DataFrame) -> None:
    result = _run(
        FilterRequest(conditions=[FilterCondition(column="city", operator="eq", value="Tokyo")]),
        people,
    )
    assert result.rows == []
    assert result.row_count == 0
    assert result.truncated is False
    assert result.columns == list(people.columns)


def test_filter_contains_is_case_sensitive(people: pd.DataFrame) -> None:
    upper = _run(
        FilterRequest(
            conditions=[FilterCondition(column="city", operator="contains", value="Lon")]
        ),
        people,
    )
    lower = _run(
        FilterRequest(
            conditions=[FilterCondition(column="city", operator="contains", value="lon")]
        ),
        people,
    )
    assert upper.row_count == 2
    assert lower.row_count == 0


# ---------------------------------------------------------------------------
# Sort
# ---------------------------------------------------------------------------


def test_sort_ascending_matches_pandas(people: pd.DataFrame) -> None:
    result = _run(SortRequest(columns=[SortColumn(column="salary")]), people)
    assert [r["salary"] for r in _records(result)] == list(people.salary.sort_values())


def test_sort_descending_nulls_last(people: pd.DataFrame) -> None:
    result = _run(SortRequest(columns=[SortColumn(column="age", direction="desc")]), people)
    ages = [r["age"] for r in _records(result)]
    assert ages == [40.0, 35.0, 30.0, 30.0, 25.0, None]


def test_sort_multi_column(people: pd.DataFrame) -> None:
    req = SortRequest(
        columns=[
            SortColumn(column="age", direction="asc"),
            SortColumn(column="salary", direction="desc"),
        ]
    )
    rows = _records(_run(req, people))
    expected = people.sort_values(["age", "salary"], ascending=[True, False], na_position="last")
    assert [r["salary"] for r in rows] == list(expected.salary)


# ---------------------------------------------------------------------------
# Aggregate
# ---------------------------------------------------------------------------


def test_ungrouped_aggregation_all_functions(people: pd.DataFrame) -> None:
    req = AggregateRequest(
        aggregations=[
            AggregationSpec(function="SUM", column="salary"),
            AggregationSpec(function="AVG", column="age"),
            AggregationSpec(function="COUNT", column="age"),
            AggregationSpec(function="DISTINCT_COUNT", column="age"),
            AggregationSpec(function="MIN", column="joined_at"),
            AggregationSpec(function="MAX", column="city"),
            AggregationSpec(function="MEDIAN", column="salary"),
            AggregationSpec(function="STDDEV", column="salary"),
        ]
    )
    result = _run(req, people)
    assert result.row_count == 1
    r = _records(result)[0]
    assert r["sum_salary"] == pytest.approx(people.salary.sum())
    assert r["avg_age"] == pytest.approx(people.age.mean())
    assert r["count_age"] == people.age.count() == 5  # COUNT ignores nulls
    assert r["distinct_count_age"] == people.age.nunique() == 4  # duplicates collapsed
    assert r["min_joined_at"] == "2020-11-11T00:00:00"
    assert r["max_city"] == "Paris"
    assert r["median_salary"] == pytest.approx(people.salary.median())
    assert r["stddev_salary"] == pytest.approx(people.salary.std(ddof=1))
    _assert_strict_json(result)


def test_grouped_aggregation_matches_pandas(people: pd.DataFrame) -> None:
    req = AggregateRequest(
        group_by=["city"],
        aggregations=[
            AggregationSpec(function="SUM", column="salary", alias="total"),
            AggregationSpec(function="COUNT", column="salary", alias="n"),
        ],
    )
    result = _run(req, people)
    assert result.columns == ["city", "total", "n"]
    got = {r["city"]: (r["total"], r["n"]) for r in _records(result)}
    expected = people.groupby("city", dropna=False).salary.agg(["sum", "count"])
    assert len(got) == len(expected) == 4  # NULL forms its own group (dropna=False)
    for city, row in expected.iterrows():
        key = None if pd.isna(city) else city
        assert got[key] == (pytest.approx(row["sum"]), row["count"])


def test_grouped_aggregation_is_deterministically_ordered(people: pd.DataFrame) -> None:
    req = AggregateRequest(
        group_by=["city"], aggregations=[AggregationSpec(function="COUNT", column="age")]
    )
    cities = [r[0] for r in _run(req, people).rows]
    assert cities == ["Berlin", "London", "Paris", None]


# ---------------------------------------------------------------------------
# Describe
# ---------------------------------------------------------------------------


def test_describe_shape(people: pd.DataFrame) -> None:
    result = _run(DescribeRequest(), people)
    assert result.columns == ["column", "count", "mean", "median", "std", "min", "max", "q1", "q3"]
    assert [r[0] for r in result.rows] == ["age", "salary"]
    assert result.result_limit is None
    assert result.truncated is False


def test_describe_explicit_columns(people: pd.DataFrame) -> None:
    result = _run(DescribeRequest(columns=["salary"]), people)
    assert [r[0] for r in result.rows] == ["salary"]


def test_describe_rejects_non_numeric(people: pd.DataFrame) -> None:
    with pytest.raises(ColumnTypeError):
        _run(DescribeRequest(columns=["city"]), people)


def test_describe_no_numeric_columns_clear_error() -> None:
    frame = pd.DataFrame({"name": ["a", "b"], "flag": [True, False]})
    with pytest.raises(QueryBuilderError, match="No numeric columns"):
        _run(DescribeRequest(), frame)


def test_describe_single_value_std_is_null() -> None:
    frame = pd.DataFrame({"x": [np.nan, 5.0, np.nan]})
    row = _records(_run(DescribeRequest(), frame))[0]
    assert row["count"] == 1
    assert row["mean"] == 5.0
    assert row["std"] is None  # sample std undefined for n=1 (pandas: NaN)


# ---------------------------------------------------------------------------
# Correlate
# ---------------------------------------------------------------------------


def test_correlate_matrix_shape_and_symmetry(people: pd.DataFrame) -> None:
    result = _run(CorrelateRequest(), people)
    assert result.columns == ["column", "age", "salary"]
    m = [row[1:] for row in result.rows]
    assert m[0][0] == m[1][1] == 1.0
    assert m[0][1] == m[1][0]


def test_correlate_rejects_single_column(people: pd.DataFrame) -> None:
    with pytest.raises(QueryBuilderError, match="At least 2"):
        _run(CorrelateRequest(columns=["age"]), people)


def test_correlate_rejects_non_numeric(people: pd.DataFrame) -> None:
    with pytest.raises(ColumnTypeError):
        _run(CorrelateRequest(columns=["age", "city"]), people)


def test_correlate_no_numeric_columns_clear_error() -> None:
    frame = pd.DataFrame({"name": ["a", "b"]})
    with pytest.raises(QueryBuilderError, match="At least 2 numeric"):
        _run(CorrelateRequest(), frame)


def test_correlate_constant_column_is_null_like_pandas() -> None:
    frame = pd.DataFrame({"a": [1.0, 2.0, 3.0, 4.0], "c": [5.0, 5.0, 5.0, 5.0]})
    result = _run(CorrelateRequest(), frame)
    m = [row[1:] for row in result.rows]
    expected = frame.corr()
    for i in range(2):
        for j in range(2):
            ref = expected.iat[i, j]
            assert (m[i][j] is None) if math.isnan(ref) else m[i][j] == pytest.approx(ref)
    _assert_strict_json(result)


def test_correlate_limit_from_settings() -> None:
    frame = pd.DataFrame({f"c{i}": np.arange(5.0) * (i + 1) for i in range(4)})
    with pytest.raises(ResourceLimitError):
        _run(CorrelateRequest(), frame, _settings(max_correlation_columns=3))


# ---------------------------------------------------------------------------
# Correctness against pandas / NumPy on a larger random dataset
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def random_frame() -> pd.DataFrame:
    rng = np.random.default_rng(20261205)
    n = 2_000
    x = rng.normal(50, 10, n)
    y = 0.6 * x + rng.normal(0, 5, n)
    z = rng.exponential(3, n)
    frame = pd.DataFrame(
        {"x": x, "y": y, "z": z, "g": rng.choice(["a", "b", "c", "d"], n).astype(object)}
    )
    # Independent ~10% nulls per numeric column → exercises pair-wise exclusion.
    for col in ("x", "y", "z"):
        frame.loc[rng.random(n) < 0.1, col] = np.nan
    return frame


def test_describe_matches_pandas(random_frame: pd.DataFrame) -> None:
    result = _records(_run(DescribeRequest(), random_frame))
    ref = random_frame[["x", "y", "z"]].describe()
    for row in result:
        col = ref[row["column"]]
        assert row["count"] == int(col["count"])
        assert row["mean"] == pytest.approx(col["mean"], rel=1e-12)
        assert row["std"] == pytest.approx(col["std"], rel=1e-9)  # ddof=1
        assert row["min"] == pytest.approx(col["min"])
        assert row["max"] == pytest.approx(col["max"])
        assert row["q1"] == pytest.approx(col["25%"], rel=1e-12)  # linear interpolation
        assert row["median"] == pytest.approx(col["50%"], rel=1e-12)
        assert row["q3"] == pytest.approx(col["75%"], rel=1e-12)


def test_describe_std_is_sample_not_population(random_frame: pd.DataFrame) -> None:
    std = _records(_run(DescribeRequest(columns=["x"]), random_frame))[0]["std"]
    values = random_frame.x.dropna().to_numpy()
    assert std == pytest.approx(np.std(values, ddof=1), rel=1e-9)
    assert std != pytest.approx(np.std(values, ddof=0), rel=1e-9)


def test_correlate_matches_pandas_and_numpy(random_frame: pd.DataFrame) -> None:
    result = _run(CorrelateRequest(), random_frame)
    ref = random_frame[["x", "y", "z"]].corr(method="pearson")  # pair-wise complete
    cols = result.columns[1:]
    for i, row in enumerate(result.rows):
        for j, value in enumerate(row[1:]):
            assert value == pytest.approx(ref.loc[cols[i], cols[j]], rel=1e-9)

    pair = random_frame[["x", "y"]].dropna().to_numpy()
    numpy_r = np.corrcoef(pair[:, 0], pair[:, 1])[0, 1]
    assert result.rows[0][2] == pytest.approx(numpy_r, rel=1e-9)
    assert result.rows[0][2] > 0.5  # sanity: constructed correlation is strong


def test_grouped_stats_match_pandas(random_frame: pd.DataFrame) -> None:
    req = AggregateRequest(
        group_by=["g"],
        aggregations=[
            AggregationSpec(function="AVG", column="x", alias="mean"),
            AggregationSpec(function="MEDIAN", column="x", alias="median"),
            AggregationSpec(function="STDDEV", column="x", alias="std"),
            AggregationSpec(function="COUNT", column="x", alias="count"),
            AggregationSpec(function="SUM", column="z", alias="sum_z"),
        ],
    )
    got = {r["g"]: r for r in _records(_run(req, random_frame))}
    ref = random_frame.groupby("g").agg(
        mean=("x", "mean"),
        median=("x", "median"),
        std=("x", "std"),
        count=("x", "count"),
        sum_z=("z", "sum"),
    )
    assert set(got) == set(ref.index)
    for g, row in ref.iterrows():
        for stat in ("mean", "median", "std", "sum_z"):
            assert got[g][stat] == pytest.approx(row[stat], rel=1e-9)
        assert got[g]["count"] == row["count"]


def test_filter_matches_pandas_mask(random_frame: pd.DataFrame) -> None:
    req = FilterRequest(
        conditions=[
            FilterCondition(column="x", operator="gt", value=55),
            FilterCondition(column="g", operator="eq", value="b"),
        ]
    )
    expected = random_frame[(random_frame.x > 55) & (random_frame.g == "b")]
    result = _run(req, random_frame)
    assert result.row_count == len(expected)
    got = sorted(r["x"] for r in _records(result))
    assert got == pytest.approx(sorted(expected.x))


# ---------------------------------------------------------------------------
# Empty dataset
# ---------------------------------------------------------------------------


@pytest.fixture
def empty_frame_and_profile(people: pd.DataFrame):
    profile = profile_dataframe(people, "t.csv", "csv")
    return people.iloc[0:0], profile


def test_empty_dataset_filter_and_sort(empty_frame_and_profile) -> None:
    frame, profile = empty_frame_and_profile
    for req in (
        FilterRequest(conditions=[FilterCondition(column="age", operator="gt", value=1)]),
        SortRequest(columns=[SortColumn(column="age")]),
    ):
        result = execute_on_frame(req, profile, frame, settings=SETTINGS)
        assert result.rows == [] and result.truncated is False


def test_empty_dataset_aggregate_describe_correlate(empty_frame_and_profile) -> None:
    frame, profile = empty_frame_and_profile
    agg = execute_on_frame(
        AggregateRequest(
            aggregations=[
                AggregationSpec(function="COUNT", column="age"),
                AggregationSpec(function="SUM", column="age"),
            ]
        ),
        profile,
        frame,
        settings=SETTINGS,
    )
    assert agg.rows == [[0, None]]

    desc = _records(execute_on_frame(DescribeRequest(), profile, frame, settings=SETTINGS))
    assert desc[0]["count"] == 0
    assert all(desc[0][k] is None for k in ("mean", "median", "std", "min", "max", "q1", "q3"))

    corr = execute_on_frame(CorrelateRequest(), profile, frame, settings=SETTINGS)
    assert all(v is None for row in corr.rows for v in row[1:])


# ---------------------------------------------------------------------------
# Validation happens before execution
# ---------------------------------------------------------------------------


def test_unknown_column_raises_builder_error(people: pd.DataFrame) -> None:
    for req in (
        FilterRequest(conditions=[FilterCondition(column="nope", operator="eq", value="x")]),
        SortRequest(columns=[SortColumn(column="nope")]),
        AggregateRequest(aggregations=[AggregationSpec(function="COUNT", column="nope")]),
        DescribeRequest(columns=["nope"]),
        CorrelateRequest(columns=["age", "nope"]),
    ):
        with pytest.raises(UnknownColumnError):
            _run(req, people)


def test_sum_on_text_rejected_before_duckdb(people: pd.DataFrame, monkeypatch) -> None:
    def _no_connect(*_a: object, **_k: object) -> None:
        raise AssertionError("DuckDB must not be reached for an invalid request")

    monkeypatch.setattr(engine.duckdb, "connect", _no_connect)
    req = AggregateRequest(aggregations=[AggregationSpec(function="SUM", column="city")])
    with pytest.raises(ColumnTypeError):
        _run(req, people)


def test_wrong_value_type_rejected(people: pd.DataFrame) -> None:
    req = FilterRequest(conditions=[FilterCondition(column="age", operator="eq", value="thirty")])
    with pytest.raises(ColumnTypeError):
        _run(req, people)


def test_unsupported_request_type_rejected(people: pd.DataFrame) -> None:
    profile = profile_dataframe(people, "t.csv", "csv")
    with pytest.raises(QueryBuilderError, match="Unsupported"):
        execute_on_frame(object(), profile, people, settings=SETTINGS)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("settings_kw", "request_obj"),
    [
        (
            {"max_filter_conditions": 1},
            FilterRequest(
                conditions=[
                    FilterCondition(column="age", operator="gt", value=1),
                    FilterCondition(column="age", operator="lt", value=99),
                ]
            ),
        ),
        (
            {"max_sort_columns": 1},
            SortRequest(columns=[SortColumn(column="age"), SortColumn(column="salary")]),
        ),
        (
            {"max_group_by_columns": 1},
            AggregateRequest(
                group_by=["city", "active"],
                aggregations=[AggregationSpec(function="COUNT", column="age")],
            ),
        ),
        (
            {"max_aggregations_per_request": 1},
            AggregateRequest(
                aggregations=[
                    AggregationSpec(function="COUNT", column="age"),
                    AggregationSpec(function="SUM", column="age"),
                ]
            ),
        ),
    ],
)
def test_settings_resource_limits_enforced(people, settings_kw, request_obj) -> None:
    with pytest.raises(ResourceLimitError):
        _run(request_obj, people, _settings(**settings_kw))


# ---------------------------------------------------------------------------
# Security
# ---------------------------------------------------------------------------

_INJECTIONS = [
    "' OR '1'='1",
    "London'; DROP TABLE dataset; --",
    '"; SELECT * FROM duckdb_settings(); --',
    "') UNION SELECT 1,2,3,4,5 --",
    "x' || (SELECT current_setting('memory_limit')) || '",
    "read_csv('/etc/passwd')",
    "\\'; --",
]


@pytest.mark.parametrize("payload", _INJECTIONS)
@pytest.mark.parametrize("operator", ["eq", "neq", "contains"])
def test_injection_values_are_inert(people: pd.DataFrame, payload: str, operator: str) -> None:
    req = FilterRequest(
        conditions=[FilterCondition(column="city", operator=operator, value=payload)]
    )
    result = _run(req, people)
    expected = {"eq": 0, "contains": 0, "neq": int(people.city.notna().sum())}[operator]
    assert result.row_count == expected
    assert result.columns == list(people.columns)  # SQL shape unchanged


def test_value_matching_payload_is_returned_literally() -> None:
    payload = "a'; DROP TABLE dataset; --"
    frame = pd.DataFrame({"s": [payload, "other", "x"], "n": [1, 2, 3]})
    result = _run(
        FilterRequest(conditions=[FilterCondition(column="s", operator="eq", value=payload)]), frame
    )
    assert result.rows == [[payload, 1]]


def test_special_character_column_names() -> None:
    frame = pd.DataFrame(
        {
            'quo"te': [1.0, 2.0, 3.0],
            "semi; DROP TABLE dataset; --": [3.0, 1.0, 2.0],
            "select": ["a", "b", "a"],
            "with space": [10.0, 20.0, 30.0],
        }
    )
    sorted_result = _run(
        SortRequest(columns=[SortColumn(column="semi; DROP TABLE dataset; --")]), frame
    )
    assert [r['quo"te'] for r in _records(sorted_result)] == [2.0, 3.0, 1.0]

    agg = _run(
        AggregateRequest(
            group_by=["select"],
            aggregations=[AggregationSpec(function="SUM", column='quo"te', alias='al"ias')],
        ),
        frame,
    )
    assert agg.columns == ["select", 'al"ias']
    assert agg.rows == [["a", 4.0], ["b", 2.0]]

    desc = _run(DescribeRequest(), frame)
    assert [r[0] for r in desc.rows] == ['quo"te', "semi; DROP TABLE dataset; --", "with space"]

    corr = _run(CorrelateRequest(columns=['quo"te', "with space"]), frame)
    assert corr.rows[0][2] == pytest.approx(1.0)


def test_describe_reshape_not_fooled_by_colliding_names() -> None:
    """A column literally named 'a_mean' must not be confused with a's mean."""
    frame = pd.DataFrame({"a": [1.0, 2.0, 3.0], "a_mean": [100.0, 200.0, 300.0]})
    rows = {r["column"]: r for r in _records(_run(DescribeRequest(), frame))}
    assert rows["a"]["mean"] == 2.0
    assert rows["a_mean"]["mean"] == 200.0


@pytest.mark.parametrize(
    ("needle", "expected"),
    [("%", ["50%"]), ("_", ["a_b"]), ("\\", ["back\\slash"]), ("a_", ["a_b"]), ("%off", [])],
)
def test_contains_wildcards_match_literally(needle: str, expected: list[str]) -> None:
    frame = pd.DataFrame({"s": ["50%", "a_b", "axb", "back\\slash", "plain"]})
    result = _run(
        FilterRequest(conditions=[FilterCondition(column="s", operator="contains", value=needle)]),
        frame,
    )
    assert [r[0] for r in result.rows] == expected


def test_external_access_disabled_in_engine_connection() -> None:
    with engine._connection(SETTINGS) as conn, pytest.raises(duckdb.Error):
        conn.execute("SELECT * FROM read_csv('/etc/hosts')").fetchall()


def test_engine_connection_configuration_is_locked() -> None:
    with engine._connection(SETTINGS) as conn, pytest.raises(duckdb.Error):
        conn.execute("SET enable_external_access = true")


# ---------------------------------------------------------------------------
# Truncation and response bounds
# ---------------------------------------------------------------------------


def _numbers(n: int) -> pd.DataFrame:
    return pd.DataFrame({"n": np.arange(n, dtype="int64"), "label": [f"row{i}" for i in range(n)]})


def test_row_limit_truncates_and_reports() -> None:
    result = _run(
        SortRequest(columns=[SortColumn(column="n")]),
        _numbers(12),
        _settings(max_analysis_result_rows=5),
    )
    assert result.row_count == 5
    assert [r[0] for r in result.rows] == [0, 1, 2, 3, 4]
    assert result.truncated is True
    assert result.truncation_reason == "row_limit"
    assert result.result_limit == 5


def test_exactly_limit_rows_is_not_truncated() -> None:
    result = _run(
        SortRequest(columns=[SortColumn(column="n")]),
        _numbers(5),
        _settings(max_analysis_result_rows=5),
    )
    assert result.row_count == 5
    assert result.truncated is False
    assert result.truncation_reason is None


def test_grouped_aggregate_row_limit() -> None:
    req = AggregateRequest(
        group_by=["label"], aggregations=[AggregationSpec(function="COUNT", column="n")]
    )
    result = _run(req, _numbers(30), _settings(max_analysis_result_rows=10))
    assert result.row_count == 10 and result.truncation_reason == "row_limit"


def _response_bytes(result: AnalysisResult) -> int:
    """Size of the whole result as compact strict UTF-8 JSON (the byte-limit policy)."""
    return len(
        json.dumps(
            result.model_dump(), allow_nan=False, ensure_ascii=False, separators=(",", ":")
        ).encode()
    )


def _assert_within_byte_limit(result: AnalysisResult, limit: int) -> None:
    assert _response_bytes(result) <= limit
    # Pydantic's own JSON (what an API layer would likely emit) is never larger.
    assert len(result.model_dump_json().encode()) <= limit


def test_byte_limit_trims_rows_and_reports() -> None:
    settings = _settings(max_analysis_result_bytes=400)
    result = _run(SortRequest(columns=[SortColumn(column="n")]), _numbers(100), settings)
    assert 0 < result.row_count < 100
    assert result.row_count == len(result.rows)
    assert result.truncated is True
    assert result.truncation_reason == "byte_limit"
    assert [r[0] for r in result.rows] == list(range(result.row_count))  # prefix kept
    _assert_within_byte_limit(result, 400)


@pytest.mark.parametrize("limit", [300, 500, 1_000, 2_500, 5_000])
def test_whole_response_respects_byte_limit(limit: int) -> None:
    result = _run(
        SortRequest(columns=[SortColumn(column="n")]),
        _numbers(500),
        _settings(max_analysis_result_bytes=limit),
    )
    assert result.truncated is True and result.truncation_reason == "byte_limit"
    _assert_within_byte_limit(result, limit)
    # Close to maximal: one more row would not fit (allowing for the envelope's
    # worst-case allowance for execution_ms, row_count and the flag fields).
    next_row = json.dumps([result.row_count, f"row{result.row_count}"], separators=(",", ":"))
    assert _response_bytes(result) + len(next_row) + 1 > limit - 32


def test_byte_limit_metadata_retained_when_truncated() -> None:
    result = _run(
        SortRequest(columns=[SortColumn(column="n")]),
        _numbers(200),
        _settings(max_analysis_result_bytes=500),
    )
    assert result.operation == "sort"
    assert result.columns == ["n", "label"]
    assert result.result_limit == SETTINGS.max_analysis_result_rows
    assert result.execution_ms >= 0
    assert result.truncated is True and result.truncation_reason == "byte_limit"


def test_single_oversized_cell_returns_no_rows_but_is_flagged() -> None:
    frame = pd.DataFrame({"id": [1, 2], "blob": ["x" * 5_000, "y"]})
    result = _run(
        SortRequest(columns=[SortColumn(column="id")]),
        frame,
        _settings(max_analysis_result_bytes=1_000),
    )
    assert result.rows == [] and result.row_count == 0
    assert result.truncated is True
    assert result.truncation_reason == "byte_limit"
    assert result.columns == ["id", "blob"]  # metadata still describes the result
    assert result.result_limit == SETTINGS.max_analysis_result_rows
    _assert_within_byte_limit(result, 1_000)


def test_oversized_cell_after_first_row_keeps_preceding_rows() -> None:
    frame = pd.DataFrame({"id": [1, 2, 3], "blob": ["a", "x" * 5_000, "c"]})
    result = _run(
        SortRequest(columns=[SortColumn(column="id")]),
        frame,
        _settings(max_analysis_result_bytes=1_000),
    )
    assert result.rows == [[1, "a"]]  # a prefix: later rows are never skipped over
    assert result.truncation_reason == "byte_limit"
    _assert_within_byte_limit(result, 1_000)


def test_byte_limit_counts_utf8_bytes_not_characters() -> None:
    frame = pd.DataFrame({"id": range(50), "label": ["é漢🙂" * 10] * 50})
    result = _run(
        SortRequest(columns=[SortColumn(column="id")]),
        frame,
        _settings(max_analysis_result_bytes=1_500),
    )
    assert 0 < result.row_count < 50 and result.truncation_reason == "byte_limit"
    _assert_within_byte_limit(result, 1_500)


def test_result_that_fits_is_not_truncated() -> None:
    full = _run(SortRequest(columns=[SortColumn(column="n")]), _numbers(50))
    assert full.truncated is False
    fitted = _run(
        SortRequest(columns=[SortColumn(column="n")]),
        _numbers(50),
        _settings(max_analysis_result_bytes=_response_bytes(full) + 32),
    )
    assert fitted.truncated is False
    assert fitted.truncation_reason is None
    assert fitted.rows == full.rows


@pytest.mark.parametrize(
    ("row_limit", "byte_limit", "reason"),
    [
        (100, 5_000_000, None),  # neither limit reached
        (10, 5_000_000, "row_limit"),  # rows capped, bytes fit
        (100, 600, "byte_limit"),  # only bytes bind
        (40, 600, "byte_limit"),  # both: bytes are what limited the returned rows
    ],
)
def test_truncation_reason_is_accurate(row_limit: int, byte_limit: int, reason: str | None) -> None:
    result = _run(
        SortRequest(columns=[SortColumn(column="n")]),
        _numbers(60),
        _settings(max_analysis_result_rows=row_limit, max_analysis_result_bytes=byte_limit),
    )
    assert result.truncation_reason == reason
    assert result.truncated is (reason is not None)
    if reason == "row_limit":
        assert result.row_count == row_limit
    if reason == "byte_limit":
        assert result.row_count < min(row_limit, 60)
    _assert_within_byte_limit(result, byte_limit)


def test_correlate_matrix_byte_limit_keeps_columns() -> None:
    rng = np.random.default_rng(1)
    frame = pd.DataFrame(rng.normal(size=(50, 30)), columns=[f"c{i}" for i in range(30)])
    result = _run(CorrelateRequest(), frame, _settings(max_analysis_result_bytes=4_000))
    assert result.truncated is True and result.truncation_reason == "byte_limit"
    assert result.columns == ["column", *frame.columns]  # header intact
    assert 0 < result.row_count < 30
    assert [r[0] for r in result.rows] == list(frame.columns[: result.row_count])
    assert result.result_limit is None
    _assert_within_byte_limit(result, 4_000)


def test_describe_byte_limit() -> None:
    frame = pd.DataFrame({f"col_{i}": np.arange(10, dtype=float) * i for i in range(20)})
    result = _run(DescribeRequest(), frame, _settings(max_analysis_result_bytes=1_000))
    assert result.truncation_reason == "byte_limit" and 0 < result.row_count < 20
    _assert_within_byte_limit(result, 1_000)


def test_byte_limit_smaller_than_metadata_returns_no_rows() -> None:
    result = _run(
        SortRequest(columns=[SortColumn(column="n")]),
        _numbers(5),
        _settings(max_analysis_result_bytes=10),
    )
    # The envelope alone exceeds the limit: no rows, explicitly flagged.
    assert result.rows == [] and result.truncated is True
    assert result.truncation_reason == "byte_limit"


# ---------------------------------------------------------------------------
# JSON safety
# ---------------------------------------------------------------------------


def test_json_safe_conversions() -> None:
    import datetime as dt
    import decimal
    import uuid

    j = engine._json_safe
    assert j(float("nan")) is None
    assert j(np.float64("nan")) is None
    assert j(np.int64(7)) == 7 and isinstance(j(np.int64(7)), int)
    assert j(np.bool_(True)) is True
    assert j(decimal.Decimal("1.50")) == 1.5
    assert j(decimal.Decimal("NaN")) is None
    assert j(dt.datetime(2024, 1, 2, 3, 4, 5)) == "2024-01-02T03:04:05"
    assert j(dt.date(2024, 1, 2)) == "2024-01-02"
    assert j(dt.time(3, 4)) == "03:04:00"
    assert j(dt.timedelta(minutes=1)) == 60.0
    assert j(pd.Timestamp("2024-01-02")) == "2024-01-02T00:00:00"
    assert j(pd.NaT) is None
    assert j(uuid.UUID(int=1)) == "00000000-0000-0000-0000-000000000001"
    assert j(b"\x01\xff") == "01ff"
    assert j(None) is None


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), np.float64("inf")])
def test_json_safe_rejects_infinite_computed_values(value: float) -> None:
    with pytest.raises(AnalysisExecutionError, match="numeric range"):
        engine._json_safe(value)


def test_nan_inputs_are_missing_and_results_strict_json() -> None:
    """NaN is pandas' missing marker: excluded like NULL, never emitted as NaN."""
    frame = pd.DataFrame({"a": [1.0, np.nan, 2.0, np.nan], "b": [1.0, 2.0, 3.0, 5.0]})
    profile = profile_dataframe(frame, "t.csv", "csv")
    desc = _records(
        execute_on_frame(DescribeRequest(columns=["a"]), profile, frame, settings=SETTINGS)
    )
    assert desc[0]["count"] == 2 and desc[0]["mean"] == 1.5
    for req in (
        SortRequest(columns=[SortColumn(column="a")]),
        DescribeRequest(),
        CorrelateRequest(),
        AggregateRequest(aggregations=[AggregationSpec(function="SUM", column="a")]),
    ):
        _assert_strict_json(execute_on_frame(req, profile, frame, settings=SETTINGS))


@pytest.mark.parametrize("bad", [np.inf, -np.inf])
@pytest.mark.parametrize(
    "request_",
    [
        SortRequest(columns=[SortColumn(column="a")]),
        FilterRequest(conditions=[FilterCondition(column="b", operator="gt", value=0)]),
        DescribeRequest(),
        CorrelateRequest(),
        AggregateRequest(aggregations=[AggregationSpec(function="AVG", column="a")]),
    ],
    ids=["sort", "filter", "describe", "correlate", "aggregate"],
)
def test_infinite_input_rejected_before_execution(
    bad: float, request_: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every operation refuses ±inf input — even those DuckDB would not fail on."""
    frame = pd.DataFrame({"a": [1.0, bad, 2.0], "b": [1.0, 2.0, 3.0]})
    profile = profile_dataframe(frame, "t.csv", "csv")
    original = frame.copy()

    def _no_connection(*_a: object, **_k: object) -> None:
        raise AssertionError("DuckDB must not be opened for non-finite input")

    monkeypatch.setattr(engine, "_connection", _no_connection)
    with pytest.raises(NonFiniteValueError) as info:
        execute_on_frame(request_, profile, frame, settings=SETTINGS)  # type: ignore[arg-type]
    assert "'a'" in str(info.value) and "1 infinite value" in str(info.value)
    pd.testing.assert_frame_equal(frame, original)


def test_finite_extremes_are_accepted() -> None:
    big = np.finfo(np.float64).max
    frame = pd.DataFrame({"a": [big, -big, 0.0, np.nan], "b": [1.0, 2.0, 3.0, 4.0]})
    result = _run(SortRequest(columns=[SortColumn(column="a")]), frame)
    assert [r[0] for r in result.rows] == [-big, 0.0, big, None]


def test_overflowing_computed_value_fails_instead_of_null() -> None:
    frame = pd.DataFrame({"a": [1e308, 1e308]})
    with pytest.raises(AnalysisExecutionError) as info:
        _run(AggregateRequest(aggregations=[AggregationSpec(function="SUM", column="a")]), frame)
    assert "SELECT" not in str(info.value)


# ---------------------------------------------------------------------------
# Execution errors, timeout, cleanup, immutability
# ---------------------------------------------------------------------------


class _ConnectionSpy:
    def __init__(self) -> None:
        self.connections: list[duckdb.DuckDBPyConnection] = []
        self._real = duckdb.connect

    def __call__(self, *args: object, **kwargs: object) -> duckdb.DuckDBPyConnection:
        conn = self._real(*args, **kwargs)
        self.connections.append(conn)
        return conn

    def all_closed(self) -> bool:
        for conn in self.connections:
            try:
                conn.execute("SELECT 1")
            except duckdb.ConnectionException:
                continue
            return False
        return bool(self.connections)


@pytest.fixture
def spy(monkeypatch) -> _ConnectionSpy:
    s = _ConnectionSpy()
    monkeypatch.setattr(engine.duckdb, "connect", s)
    return s


def test_connection_closed_after_success(people: pd.DataFrame, spy: _ConnectionSpy) -> None:
    _run(DescribeRequest(), people)
    _run(CorrelateRequest(), people)
    assert len(spy.connections) == 2
    assert spy.all_closed()


def test_execution_error_is_typed_safe_and_closes_connection(spy: _ConnectionSpy) -> None:
    # Profile says numeric but the frame holds text: a profile/data mismatch
    # that only DuckDB can detect.
    good = pd.DataFrame({"v": [1.0, 2.0]})
    profile = profile_dataframe(good, "t.csv", "csv")
    bad = pd.DataFrame({"v": ["secret-value-1", "secret-value-2"]})
    req = AggregateRequest(aggregations=[AggregationSpec(function="SUM", column="v")])
    with pytest.raises(AnalysisExecutionError) as info:
        execute_on_frame(req, profile, bad, settings=SETTINGS)
    message = str(info.value)
    assert "SELECT" not in message and "secret-value" not in message and "dataset" in message
    assert isinstance(info.value.__cause__, duckdb.Error)
    assert spy.all_closed()


def test_timeout_interrupts_query_and_closes_connection(
    people: pd.DataFrame, spy: _ConnectionSpy, monkeypatch
) -> None:
    def _slow_fetch(conn, query):
        # Stand-in for a pathological query: runs far longer than the limit.
        return [], conn.execute(
            "SELECT COUNT(*) FROM range(1000000000) a, range(100000) b"
        ).fetchall()

    monkeypatch.setattr(engine, "_fetch", _slow_fetch)
    import time

    started = time.perf_counter()
    with pytest.raises(AnalysisTimeoutError, match="time limit"):
        _run(DescribeRequest(), people, _settings(analysis_query_timeout_seconds=0.3))
    assert time.perf_counter() - started < 10
    assert spy.all_closed()


def test_engine_errors_share_base_class() -> None:
    assert issubclass(AnalysisTimeoutError, AnalysisEngineError)
    assert issubclass(AnalysisExecutionError, AnalysisEngineError)
    assert not issubclass(AnalysisEngineError, QueryBuilderError)


def test_input_frame_not_mutated(people: pd.DataFrame) -> None:
    before = people.copy(deep=True)
    for req in (
        SortRequest(columns=[SortColumn(column="age", direction="desc")]),
        FilterRequest(conditions=[FilterCondition(column="age", operator="gt", value=1)]),
        DescribeRequest(),
        CorrelateRequest(),
    ):
        _run(req, people)
    pd.testing.assert_frame_equal(people, before)


def test_execution_ms_reported(people: pd.DataFrame) -> None:
    assert _run(DescribeRequest(), people).execution_ms >= 0
