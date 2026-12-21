"""
Pydantic v2 schemas for the Phase 2 Deterministic Analysis Engine.

Operations supported:
  filter    — row-level filtering with structured conditions
  sort      — ordering by one or more columns
  aggregate — group-by with aggregation functions
  describe  — descriptive statistics for numeric columns
  correlate — Pearson correlation matrix for numeric columns

Execution logic lives in app/services/analysis/ (query_builder.py, engine.py).
These schemas define the request/response contract and perform structural validation only.

Filtering semantics (v1):
  - All conditions are combined with AND.
  - aggregate, describe and correlate accept the same conditions as optional
    ``filters`` (Phase 3, M4.1), applied before the computation.
  - Supported operators: eq, neq, gt, lt, gte, lte, contains, is_null, is_not_null.
  - is_null / is_not_null ignore the `value` field.
  - contains performs case-sensitive substring matching on string columns.
  - Numeric type compatibility is enforced by the execution layer, not here.

Time buckets (Phase 3, M4.1):
  - aggregate accepts ``time_bucket: {column, unit}`` with unit ``month`` or
    ``quarter``.  The column must be a datetime column listed in ``group_by``;
    it is grouped by the ISO date on which its bucket starts.

Stored parameters:
  - A record's ``parameters`` (and a plan step's arguments) are
    ``model_dump(mode="json")`` of the request.  The optional M4.1 fields are
    left out of that document when they are not set, so requests that do not
    use them are stored exactly as before.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, ClassVar, Literal

from pydantic import (
    BaseModel,
    Field,
    SerializerFunctionWrapHandler,
    field_serializer,
    field_validator,
    model_serializer,
)

from app.utils.timestamps import to_utc

# ---------------------------------------------------------------------------
# Structural request ceilings
# ---------------------------------------------------------------------------
# Hard upper bounds enforced while parsing the request body, so oversized
# requests are rejected (422) before any dataset work.  The configurable
# settings in app/config.py can only tighten these (Settings enforces
# ``<=`` each ceiling).  Column-list ceilings equal the default
# ``max_dataset_columns``: a request cannot usefully name more columns than a
# dataset may contain.
MAX_FILTER_CONDITIONS_CEILING = 20
MAX_SORT_COLUMNS_CEILING = 10
MAX_GROUP_BY_COLUMNS_CEILING = 5
MAX_AGGREGATIONS_CEILING = 20
MAX_REQUEST_COLUMNS_CEILING = 200
MAX_CORRELATION_COLUMNS_CEILING = MAX_REQUEST_COLUMNS_CEILING
MAX_IDENTIFIER_LENGTH = 255
MAX_FILTER_STRING_LENGTH = 1_000

# ---------------------------------------------------------------------------
# Operation type constants
# ---------------------------------------------------------------------------


class AnalysisOperationType:
    FILTER = "filter"
    SORT = "sort"
    AGGREGATE = "aggregate"
    DESCRIBE = "describe"
    CORRELATE = "correlate"


# ---------------------------------------------------------------------------
# Filter operation
# ---------------------------------------------------------------------------


class FilterCondition(BaseModel):
    """A single filter predicate applied to one column.

    For is_null and is_not_null operators the `value` field is ignored.
    For all other operators a non-None value is required; this is enforced
    by the query builder (Milestone 2), not here.
    """

    column: str = Field(min_length=1, max_length=MAX_IDENTIFIER_LENGTH)
    operator: Literal["eq", "neq", "gt", "lt", "gte", "lte", "contains", "is_null", "is_not_null"]
    value: str | int | float | bool | None = None

    @field_validator("value", mode="before")
    @classmethod
    def _bound_string_value(cls, value: object) -> object:
        # Checked before union coercion so a long digit string cannot slip
        # through as an int.
        if isinstance(value, str) and len(value) > MAX_FILTER_STRING_LENGTH:
            raise ValueError(
                f"String filter values may be at most {MAX_FILTER_STRING_LENGTH} characters."
            )
        return value


FilterConditions = Annotated[
    list[FilterCondition], Field(min_length=1, max_length=MAX_FILTER_CONDITIONS_CEILING)
]


class _OmitsUnsetOptions(BaseModel):
    """Leaves the listed optional fields out of serialised output while they are ``None``.

    Keeps the stored ``parameters`` of requests that do not use the Phase 3
    M4.1 options identical to what Phase 2 stored.  Every other field keeps
    the default serialisation (``None`` stays ``null``).
    """

    _omit_when_unset: ClassVar[tuple[str, ...]] = ()

    # No return annotation on purpose: Pydantic derives the serialisation JSON
    # schema from it, and any annotation here (even ``dict``) would replace the
    # model's own schema.  Without one the schema is the model's fields.
    @model_serializer(mode="wrap")
    def _omit_unset_options(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        if isinstance(data, dict):
            for name in self._omit_when_unset:
                if name in data and data[name] is None:
                    del data[name]
        return data


class FilterRequest(BaseModel):
    """Filter rows where ALL conditions match (AND semantics, v1)."""

    operation: Literal["filter"] = "filter"
    conditions: list[FilterCondition] = Field(
        min_length=1, max_length=MAX_FILTER_CONDITIONS_CEILING
    )


# ---------------------------------------------------------------------------
# Sort operation
# ---------------------------------------------------------------------------


class SortColumn(BaseModel):
    column: str = Field(min_length=1, max_length=MAX_IDENTIFIER_LENGTH)
    direction: Literal["asc", "desc"] = "asc"


class SortRequest(BaseModel):
    """Sort rows by one or more columns."""

    operation: Literal["sort"] = "sort"
    columns: list[SortColumn] = Field(min_length=1, max_length=MAX_SORT_COLUMNS_CEILING)


# ---------------------------------------------------------------------------
# Aggregate operation
# ---------------------------------------------------------------------------


class AggregationSpec(BaseModel):
    function: Literal["SUM", "AVG", "COUNT", "MIN", "MAX", "MEDIAN", "STDDEV", "DISTINCT_COUNT"]
    column: str = Field(min_length=1, max_length=MAX_IDENTIFIER_LENGTH)
    alias: str | None = Field(default=None, max_length=MAX_IDENTIFIER_LENGTH)


class TimeBucket(BaseModel):
    """Group a datetime ``group_by`` column by month or quarter (Phase 3, M4.1).

    The output column holds the ISO date on which each bucket starts (for
    example ``2024-04-01`` for April 2024, or for the second quarter of 2024)
    and is named ``<column>_<unit>``.
    """

    column: str = Field(min_length=1, max_length=MAX_IDENTIFIER_LENGTH)
    unit: Literal["month", "quarter"]


class AggregateRequest(_OmitsUnsetOptions):
    """Group rows and compute aggregate metrics.

    ``filters`` (optional, AND) select the rows first.  ``time_bucket``
    (optional) groups one datetime ``group_by`` column by month or quarter.
    """

    _omit_when_unset: ClassVar[tuple[str, ...]] = ("filters", "time_bucket")

    operation: Literal["aggregate"] = "aggregate"
    group_by: list[str] = Field(default_factory=list, max_length=MAX_GROUP_BY_COLUMNS_CEILING)
    aggregations: list[AggregationSpec] = Field(min_length=1, max_length=MAX_AGGREGATIONS_CEILING)
    filters: FilterConditions | None = None
    time_bucket: TimeBucket | None = None


# ---------------------------------------------------------------------------
# Describe operation
# ---------------------------------------------------------------------------


class DescribeRequest(_OmitsUnsetOptions):
    """Compute descriptive statistics for numeric columns.

    columns=None means all numeric columns detected in the profile.
    ``filters`` (optional, AND) select the rows first.
    """

    _omit_when_unset: ClassVar[tuple[str, ...]] = ("filters",)

    operation: Literal["describe"] = "describe"
    columns: list[str] | None = Field(default=None, max_length=MAX_REQUEST_COLUMNS_CEILING)
    filters: FilterConditions | None = None


# ---------------------------------------------------------------------------
# Correlate operation
# ---------------------------------------------------------------------------


class CorrelateRequest(_OmitsUnsetOptions):
    """Compute pairwise Pearson correlation for numeric columns.

    columns=None means all numeric columns detected in the profile.
    Null values are excluded pair-wise before correlation is computed.
    ``filters`` (optional, AND) select the rows first.
    """

    _omit_when_unset: ClassVar[tuple[str, ...]] = ("filters",)

    operation: Literal["correlate"] = "correlate"
    columns: list[str] | None = Field(default=None, max_length=MAX_CORRELATION_COLUMNS_CEILING)
    method: Literal["pearson"] = "pearson"
    filters: FilterConditions | None = None


# ---------------------------------------------------------------------------
# Discriminated union — routes validation to the correct request submodel
# ---------------------------------------------------------------------------


AnalysisRequest = Annotated[
    FilterRequest | SortRequest | AggregateRequest | DescribeRequest | CorrelateRequest,
    Field(discriminator="operation"),
]

# ---------------------------------------------------------------------------
# Response schemas
# ---------------------------------------------------------------------------


# A single result cell.  The engine converts every DuckDB value to one of
# these (datetimes become ISO 8601 strings; NaN/Infinity become null).
ResultValue = str | int | float | bool | None


class AnalysisResult(BaseModel):
    """Output of the execution engine — the same tabular shape for every operation.

    filter / sort:  ``columns`` are the dataset's columns; one row per record.
    aggregate:      group-by columns followed by aggregation aliases.
    describe:       ``["column", "count", "mean", "median", "std", "min", "max",
                    "q1", "q3"]``; one row per described column.
    correlate:      ``["column", <c1>, <c2>, ...]``; a full symmetric Pearson
                    matrix, one row per column.

    ``rows`` are positional lists aligned with ``columns`` (not dicts), so
    results with duplicate output names are represented faithfully.
    """

    operation: Literal["filter", "sort", "aggregate", "describe", "correlate"]
    columns: list[str]
    rows: list[list[ResultValue]]
    row_count: int = Field(ge=0, description="Number of rows in `rows`.")
    truncated: bool = Field(description="True when more rows existed than were returned.")
    truncation_reason: Literal["row_limit", "byte_limit"] | None = None
    result_limit: int | None = Field(
        default=None,
        description="Row limit applied to filter/sort/aggregate; null for describe/correlate.",
    )
    execution_ms: float = Field(ge=0)


AnalysisOperation = Literal["filter", "sort", "aggregate", "describe", "correlate"]
AnalysisRecordStatus = Literal["pending", "running", "completed", "failed"]
AnalysisOriginValue = Literal["manual", "assistant"]


class AnalysisRecordResponse(BaseModel):
    """Full representation of a persisted analysis record.

    ``result`` is the engine's ``AnalysisResult`` for a completed analysis and
    ``null`` while running or after a failure (see ``error_message``).
    ``parameters`` is the validated request exactly as stored.  ``origin`` is
    ``assistant`` exactly when ``conversation_id`` is set.  Timestamps are
    always serialised in UTC with a ``Z`` suffix, the same instant as stored.
    """

    record_id: uuid.UUID
    dataset_id: uuid.UUID
    origin: AnalysisOriginValue
    conversation_id: uuid.UUID | None
    operation: AnalysisOperation
    parameters: dict
    status: AnalysisRecordStatus
    result: AnalysisResult | None = None
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None

    @field_serializer("created_at", "updated_at", "completed_at")
    def _serialize_utc(self, value: datetime | None) -> datetime | None:
        return to_utc(value)


class AnalysisRecordSummary(BaseModel):
    """List-view representation: no result rows or request parameters.

    Timestamps are always serialised in UTC with a ``Z`` suffix.
    """

    record_id: uuid.UUID
    origin: AnalysisOriginValue
    conversation_id: uuid.UUID | None
    operation: AnalysisOperation
    status: AnalysisRecordStatus
    error_message: str | None = None
    created_at: datetime
    completed_at: datetime | None = None

    @field_serializer("created_at", "completed_at")
    def _serialize_utc(self, value: datetime | None) -> datetime | None:
        return to_utc(value)


class AnalysisListResponse(BaseModel):
    """One page of a dataset's analysis history, newest first."""

    dataset_id: uuid.UUID
    records: list[AnalysisRecordSummary]
    total: int = Field(ge=0, description="Total records for the dataset (all pages).")
    limit: int
    offset: int


class AnalysisDeleteResponse(BaseModel):
    message: str
    record_id: uuid.UUID
