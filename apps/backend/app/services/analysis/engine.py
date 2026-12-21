"""
DuckDB execution engine for the Phase 2 Deterministic Analysis Engine.

Flow:  request → query_builder (validated, parameterised SQL)
             → fresh in-memory DuckDB connection with the dataset registered
               under the fixed name ``dataset``
             → fetch → JSON-safe values → bounded ``AnalysisResult``.

Independent of FastAPI: callers pass a validated request plus either a
dataset source — the ``Dataset`` ORM row or a detached ``DatasetSnapshot``
(``execute_analysis``) — or an already-loaded frame and profile
(``execute_on_frame``).  ``validate_analysis_request`` runs the same request
validation without executing anything.

Phase 3 M4.1 extensions run through the same path: optional ``filters`` on
aggregate/describe/correlate (also applied to correlation's diagnostic
describe query) and month/quarter ``time_bucket`` on aggregate.

Safety
------
- SQL comes only from the query builder; values are bound as parameters.
- One connection per request: ``:memory:``, external file/network access
  disabled, extension auto-install/load disabled, memory and thread caps,
  configuration locked.  Closed in ``finally`` on every path.
- A watchdog timer calls ``interrupt()`` when the time limit is reached.
- Row output is capped at ``max_analysis_result_rows`` (one extra row is
  fetched to detect truncation) and then so that the whole serialized
  ``AnalysisResult`` fits ``max_analysis_result_bytes``.  Either cap sets
  ``truncated`` and a reason; metadata is always returned.
- Non-finite numbers never change results silently: ±Infinity in the input
  is rejected before execution, and an infinite computed value (e.g. a SUM
  that overflows) fails the request.  NaN in a computed value means
  "undefined" (e.g. correlation of a constant column) and becomes null.
"""

from __future__ import annotations

import datetime as dt
import decimal
import json
import logging
import math
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import duckdb
import numpy as np
import pandas as pd

from app.config import Settings, get_settings
from app.schemas.analysis import (
    AggregateRequest,
    AnalysisResult,
    CorrelateRequest,
    DescribeRequest,
    FilterRequest,
    ResultValue,
    SortRequest,
)
from app.schemas.dataset import ProfileSummary
from app.services.analysis.dataset_loader import DatasetSource, ensure_finite, load_dataset
from app.services.analysis.exceptions import (
    AnalysisExecutionError,
    AnalysisTimeoutError,
    QueryBuilderError,
)
from app.services.analysis.query_builder import (
    DESCRIBE_STAT_NAMES,
    BuiltQuery,
    build_aggregate_query,
    build_correlate_query,
    build_describe_query,
    build_filter_query,
    build_sort_query,
)
from app.services.storage.base import StorageBackend

logger = logging.getLogger(__name__)

# Must match the table name the query builder emits.
TABLE_NAME = "dataset"

AnalysisRequestModel = (
    FilterRequest | SortRequest | AggregateRequest | DescribeRequest | CorrelateRequest
)

_STAT_INDEX = {name: i for i, name in enumerate(DESCRIBE_STAT_NAMES)}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def execute_analysis(
    request: AnalysisRequestModel,
    dataset: DatasetSource,
    *,
    storage: StorageBackend | None = None,
    settings: Settings | None = None,
) -> AnalysisResult:
    """Load *dataset* from trusted storage and execute *request* against it.

    Raises ``QueryBuilderError`` for an invalid request and
    ``AnalysisEngineError`` for load/execution failures.
    """
    settings = settings or get_settings()
    loaded = load_dataset(dataset, storage=storage, settings=settings)
    return execute_on_frame(request, loaded.profile, loaded.frame, settings=settings)


def validate_analysis_request(
    request: AnalysisRequestModel,
    profile: ProfileSummary,
    *,
    settings: Settings | None = None,
) -> None:
    """Validate *request* against *profile* exactly as execution will, without running it.

    Builds (and discards) the same queries ``execute_on_frame`` builds, so it
    raises the same ``QueryBuilderError`` subclasses for unknown columns, type
    mismatches, invalid values and resource limits.  Touches no data.
    """
    settings = settings or get_settings()
    query = _build_query(request, profile, settings)
    if isinstance(request, CorrelateRequest):
        _correlation_diagnostics_query(request, query, profile, settings)


def execute_on_frame(
    request: AnalysisRequestModel,
    profile: ProfileSummary,
    frame: pd.DataFrame,
    *,
    settings: Settings | None = None,
) -> AnalysisResult:
    """Execute *request* against an in-memory *frame* described by *profile*."""
    settings = settings or get_settings()
    started = time.perf_counter()

    # Validate and build everything before touching DuckDB.
    query = _build_query(request, profile, settings)
    ensure_finite(frame)
    diag_query: BuiltQuery | None = None
    if isinstance(request, CorrelateRequest):
        diag_query = _correlation_diagnostics_query(request, query, profile, settings)

    with _connection(settings) as conn, _deadline(conn, settings) as timed_out:
        try:
            conn.register(TABLE_NAME, frame)
            columns, raw_rows = _fetch(conn, query)
            diag_row = _fetch(conn, diag_query)[1][0] if diag_query is not None else None
        except duckdb.Error as exc:
            if timed_out.is_set() or isinstance(exc, duckdb.InterruptException):
                raise AnalysisTimeoutError(
                    "The analysis exceeded the time limit of "
                    f"{settings.analysis_query_timeout_seconds:g} seconds."
                ) from exc
            # DuckDB messages can echo data values; log the class only.
            logger.warning("DuckDB execution failed: %s", type(exc).__name__)
            raise AnalysisExecutionError(
                "The analysis could not be executed against this dataset."
            ) from exc

    if isinstance(request, DescribeRequest):
        out_columns, rows = _shape_describe(query.target_columns, raw_rows[0])
        limit: int | None = None
        truncated_by_rows = False
    elif isinstance(request, CorrelateRequest):
        assert diag_row is not None
        out_columns, rows = _shape_correlate(query.target_columns, raw_rows[0], diag_row)
        limit = None
        truncated_by_rows = False
    else:
        limit = settings.max_analysis_result_rows
        truncated_by_rows = len(raw_rows) > limit
        out_columns = columns
        rows = [[_json_safe(v) for v in row] for row in raw_rows[:limit]]

    envelope = _envelope_bytes(request.operation, out_columns, limit, len(rows))
    rows, truncated_by_bytes = _apply_byte_limit(
        rows, settings.max_analysis_result_bytes - envelope
    )

    reason = "byte_limit" if truncated_by_bytes else ("row_limit" if truncated_by_rows else None)
    return AnalysisResult(
        operation=request.operation,
        columns=out_columns,
        rows=rows,
        row_count=len(rows),
        truncated=reason is not None,
        truncation_reason=reason,
        result_limit=limit,
        execution_ms=round((time.perf_counter() - started) * 1000, 3),
    )


# ---------------------------------------------------------------------------
# Query building
# ---------------------------------------------------------------------------


def _build_query(
    request: AnalysisRequestModel, profile: ProfileSummary, settings: Settings
) -> BuiltQuery:
    # Fetch one row beyond the limit so truncation is detected exactly.
    fetch_rows = settings.max_analysis_result_rows + 1

    if isinstance(request, FilterRequest):
        return build_filter_query(
            request,
            profile,
            max_result_rows=fetch_rows,
            max_filter_conditions=settings.max_filter_conditions,
        )
    if isinstance(request, SortRequest):
        return build_sort_query(
            request,
            profile,
            max_result_rows=fetch_rows,
            max_sort_columns=settings.max_sort_columns,
        )
    if isinstance(request, AggregateRequest):
        return build_aggregate_query(
            request,
            profile,
            max_result_rows=fetch_rows,
            max_group_by_columns=settings.max_group_by_columns,
            max_aggregations=settings.max_aggregations_per_request,
            max_filter_conditions=settings.max_filter_conditions,
        )
    if isinstance(request, DescribeRequest):
        return build_describe_query(
            request, profile, max_filter_conditions=settings.max_filter_conditions
        )
    if isinstance(request, CorrelateRequest):
        return build_correlate_query(
            request,
            profile,
            max_correlation_columns=settings.max_correlation_columns,
            max_filter_conditions=settings.max_filter_conditions,
        )
    raise QueryBuilderError(f"Unsupported analysis operation: {type(request).__name__}.")


def _correlation_diagnostics_query(
    request: CorrelateRequest, query: BuiltQuery, profile: ProfileSummary, settings: Settings
) -> BuiltQuery:
    """The describe query whose ``std`` decides each diagonal cell of the matrix.

    It covers exactly the correlated columns and the same ``filters``, so the
    diagonal describes the same rows as the pairwise values.
    """
    return build_describe_query(
        DescribeRequest(columns=query.target_columns, filters=request.filters),
        profile,
        max_filter_conditions=settings.max_filter_conditions,
    )


# ---------------------------------------------------------------------------
# Connection lifecycle and execution
# ---------------------------------------------------------------------------


@contextmanager
def _connection(settings: Settings) -> Iterator[duckdb.DuckDBPyConnection]:
    conn = duckdb.connect(
        database=":memory:",
        config={
            "enable_external_access": False,
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
            "memory_limit": settings.analysis_duckdb_memory_limit,
            "threads": settings.analysis_duckdb_threads,
            "lock_configuration": True,
        },
    )
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def _deadline(conn: duckdb.DuckDBPyConnection, settings: Settings) -> Iterator[threading.Event]:
    """Interrupt *conn* if the block runs longer than the configured timeout."""
    timed_out = threading.Event()

    def _fire() -> None:
        timed_out.set()
        conn.interrupt()

    timer = threading.Timer(settings.analysis_query_timeout_seconds, _fire)
    timer.daemon = True
    timer.start()
    try:
        yield timed_out
    finally:
        timer.cancel()


def _fetch(
    conn: duckdb.DuckDBPyConnection, query: BuiltQuery
) -> tuple[list[str], list[tuple[object, ...]]]:
    cursor = conn.execute(query.sql, query.parameters)
    columns = [d[0] for d in cursor.description or []]
    return columns, cursor.fetchall()


# ---------------------------------------------------------------------------
# Result shaping
# ---------------------------------------------------------------------------


def _shape_describe(
    targets: list[str], row: tuple[object, ...]
) -> tuple[list[str], list[list[ResultValue]]]:
    """Reshape the single wide describe row into one row per column.

    Reshaped by position (the builder emits stats in DESCRIBE_STAT_NAMES
    order per target), so column names containing ``_`` cannot collide.
    """
    width = len(DESCRIBE_STAT_NAMES)
    rows: list[list[ResultValue]] = []
    for i, col in enumerate(targets):
        stats = row[i * width : (i + 1) * width]
        rows.append([col, *(_json_safe(v) for v in stats)])
    return ["column", *DESCRIBE_STAT_NAMES], rows


def _shape_correlate(
    targets: list[str], pair_row: tuple[object, ...], diag_row: tuple[object, ...]
) -> tuple[list[str], list[list[ResultValue]]]:
    """Expand upper-triangle CORR values into a full symmetric matrix.

    Diagonal follows pandas: 1.0 when the column has non-zero sample
    variance, otherwise null (constant column or fewer than two values).
    """
    n = len(targets)
    matrix: list[list[ResultValue]] = [[None] * n for _ in range(n)]

    width = len(DESCRIBE_STAT_NAMES)
    std_offset = _STAT_INDEX["std"]
    for i in range(n):
        std = _json_safe(diag_row[i * width + std_offset])
        matrix[i][i] = 1.0 if isinstance(std, float | int) and std > 0 else None

    k = 0
    for i in range(n):
        for j in range(i + 1, n):
            value = _json_safe(pair_row[k])
            matrix[i][j] = matrix[j][i] = value
            k += 1

    rows: list[list[ResultValue]] = [[targets[i], *matrix[i]] for i in range(n)]
    return ["column", *targets], rows


def _json_bytes(value: object) -> int:
    """Size of *value* as compact, strict, UTF-8 JSON (how responses are measured)."""
    encoded = json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
    return len(encoded.encode())


# Upper bound for the serialized ``execution_ms`` value (≈11.5 days, 3 decimals).
_EXECUTION_MS_BOUND = 999_999_999.999


def _envelope_bytes(
    operation: str, columns: list[str], limit: int | None, max_row_count: int
) -> int:
    """Upper bound on the size of a result with these columns and an empty ``rows``.

    Uses the longest value each variable field can take (``truncated=false``,
    the longer reason literal, the largest row count and execution time), so
    ``envelope + rows`` never underestimates the final response.
    """
    probe = AnalysisResult(
        operation=operation,  # type: ignore[arg-type]
        columns=columns,
        rows=[],
        row_count=max_row_count,
        truncated=False,
        truncation_reason="byte_limit",
        result_limit=limit,
        execution_ms=_EXECUTION_MS_BOUND,
    )
    return _json_bytes(probe.model_dump())


def _apply_byte_limit(
    rows: list[list[ResultValue]], max_bytes: int
) -> tuple[list[list[ResultValue]], bool]:
    """Keep the longest prefix of *rows* whose JSON array adds at most *max_bytes*.

    *max_bytes* is the budget left after the response envelope (which already
    counts ``[]``).  Each row costs its compact JSON size plus a separating
    comma.  If even the first row does not fit (e.g. one oversized cell), no
    rows are returned and the result is still marked truncated.
    """
    total = 0
    for i, row in enumerate(rows):
        total += _json_bytes(row) + (1 if i else 0)
        if total > max_bytes:
            return rows[:i], True
    return rows, False


def _json_safe(value: object) -> ResultValue:
    """Convert a DuckDB/NumPy/pandas scalar into a strict-JSON-compatible value."""
    if value is None:
        return None
    if isinstance(value, bool | str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return None  # undefined statistic (pandas NaN) → null
        if math.isinf(value):
            # Inputs are checked finite, so this is an overflow in a computed
            # value; returning null would silently hide it.
            raise AnalysisExecutionError("A computed value exceeded the supported numeric range.")
        return value
    if isinstance(value, np.generic):
        return _json_safe(value.item())
    if isinstance(value, decimal.Decimal):
        return _json_safe(float(value))
    if value is pd.NaT:
        return None
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, bytes | bytearray):
        return value.hex()
    # Nested types (LIST/STRUCT) cannot arise from a registered flat frame;
    # stringify defensively rather than fail.
    return str(value)
