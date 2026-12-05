# Phase 2 — Deterministic Analysis Engine

## Objective

Build a deterministic, SQL-backed analytical engine that can execute structured
analytical requests against an uploaded dataset without any LLM involvement.

Users submit a typed JSON request identifying the operation and its parameters.
The engine validates the request, executes it safely using DuckDB in-process,
and persists the result in PostgreSQL for retrieval.

---

## Scope

### In Scope
- Pydantic v2 request/response schemas (discriminated union on `operation` field)
- `analysis_records` PostgreSQL table with JSONB result storage
- DuckDB in-process execution (zero deployment overhead)
- Operations: `filter`, `sort`, `aggregate`, `describe`, `correlate`
- Security-first query builder: column names validated against `profile_summary`,
  values bound as SQL parameters, operators/functions validated against allow-lists
- Descriptive statistics: mean, median, std, min, max, quartiles, percentiles, count
- Correlation: Pearson only, numeric columns, pair-wise null exclusion
- Aggregation functions: SUM, AVG, COUNT, MIN, MAX, MEDIAN, STDDEV, DISTINCT_COUNT
- Result persistence and retrieval (GET previous analyses for a dataset)
- FastAPI routes nested under `/api/v1/datasets/{dataset_id}/analyses`
- Frontend analysis panel
- Documentation updates (all phase-numbering conflicts resolved)

### Out of Scope
- LLM integration (Phase 3)
- LangGraph workflows (Phase 3)
- Natural language objective parsing (Phase 3)
- Statistical hypothesis testing
- Machine learning / forecasting
- Multi-file joins
- Document ingestion

---

## Filtering Contract (v1)

Supported operators:

| Operator | Description |
|---|---|
| `eq` | Equal |
| `neq` | Not equal |
| `gt` | Greater than |
| `lt` | Less than |
| `gte` | Greater than or equal |
| `lte` | Less than or equal |
| `contains` | Case-sensitive substring (string columns only) |
| `is_null` | Column value is null (no `value` field required) |
| `is_not_null` | Column value is not null (no `value` field required) |

**v1 semantics:**
- Multiple conditions are combined with AND only. OR support is deferred.
- `contains` is case-sensitive. Case-insensitive variant deferred.
- Numeric type compatibility is enforced by the query builder (not the schema).
- Up to 20 conditions per request.

---

## Planned Endpoints

```
POST   /api/v1/datasets/{dataset_id}/analyses          Submit analysis request
GET    /api/v1/datasets/{dataset_id}/analyses          List all analyses for dataset
GET    /api/v1/datasets/{dataset_id}/analyses/{id}     Get analysis result
DELETE /api/v1/datasets/{dataset_id}/analyses/{id}     Delete analysis record
```

---

## Implementation Milestones

| # | Milestone | Deliverables | Status |
|---|---|---|---|
| M1 | Schema and DB Foundation | Pydantic schemas, `AnalysisRecord` model, Alembic migration | Done |
| M2 | Query Builder | Column validation, identifier quoting, parameterised SQL, allow-lists | Done |
| M3 | Column Validation Layer | Validate requested columns against `profile_summary` | Done (type/limit gaps closed in M4) |
| M4 | DuckDB Execution Engine | filter, sort, aggregate, describe, correlate operations | Done — awaiting review |
| M5 | FastAPI Routes | 4 endpoints, result persistence, error handling | Not started |
| M6 | Frontend Analysis Panel | Request builder UI, result display | Not started |
| M7 | Documentation | All phase-numbering conflicts resolved, API spec updated | Partial |

---

## Acceptance Criteria

- [ ] All five operation types execute correctly against a profiled dataset
- [ ] Descriptive statistics match Pandas/NumPy reference values
- [ ] Pearson correlation matches NumPy reference values
- [ ] Column names and values are never interpolated into raw SQL strings
- [ ] An unknown column name returns 400, not a SQL error
- [ ] A dataset with no numeric columns returns a clear error for describe/correlate
- [ ] Results are persisted and retrievable by record ID
- [ ] Deleting a dataset cascades to its analysis records
- [ ] All CI checks pass — as configured in `.github/workflows/ci.yml`:
      backend `ruff check`, `ruff format --check`, `pytest`; frontend
      `tsc --noEmit`, `vitest` (`npm test`), `npm run build`.  No Python type
      checker (e.g. mypy) is configured; adding one would be a separate decision.

---

## Resource Limits (configurable via Settings)

| Setting | Default |
|---|---|
| `max_filter_conditions` | 20 |
| `max_group_by_columns` | 5 |
| `max_aggregations_per_request` | 20 |
| `max_correlation_columns` | 50 |
| `max_analysis_result_rows` | 10 000 |
| `max_sort_columns` | 10 |
| `max_analysis_result_bytes` | 5 000 000 |
| `analysis_query_timeout_seconds` | 30 |
| `analysis_duckdb_memory_limit` | `"1GB"` |
| `analysis_duckdb_threads` | 2 |

The request schemas also cap conditions (20), group-by columns (5) and
aggregations (20) structurally; the settings above can only tighten those.

---

## Query Builder Architecture (Milestone 2 — Implemented)

**Location:** `apps/backend/app/services/analysis/`

### Package structure

```
app/services/analysis/
├── __init__.py
├── exceptions.py      — QueryBuilderError (request) + AnalysisEngineError (execution) families
├── query_builder.py   — BuiltQuery dataclass + five public build_* functions
├── dataset_loader.py  — M4: trusted dataset metadata → typed DataFrame
└── engine.py          — M4: DuckDB execution, result shaping, resource bounds
```

### Output type

```python
@dataclass
class BuiltQuery:
    sql:        str                           # DuckDB SQL with ? placeholders
    parameters: list[str | int | float | bool]  # bound values in order
    is_limited: bool                          # True when LIMIT was added
    target_columns: list[str]                 # describe/correlate: resolved columns, SQL order
```

### Public API

| Function | Input | Output SQL shape |
|---|---|---|
| `build_filter_query` | `FilterRequest`, `ProfileSummary` | `SELECT * FROM dataset WHERE … LIMIT N` |
| `build_sort_query` | `SortRequest`, `ProfileSummary` | `SELECT * FROM dataset ORDER BY … LIMIT N` |
| `build_aggregate_query` | `AggregateRequest`, `ProfileSummary` | `SELECT agg_exprs FROM dataset [GROUP BY …] LIMIT N` |
| `build_describe_query` | `DescribeRequest`, `ProfileSummary` | `SELECT stats… FROM dataset` |
| `build_correlate_query` | `CorrelateRequest`, `ProfileSummary` | `SELECT CORR(a, b) AS … FROM dataset` |

`filter`/`sort`/`aggregate` accept `max_result_rows` (default `10 000`).
`describe` and `correlate` are exempt — their output is bounded by column count.
Request-size limits are keyword arguments (`max_filter_conditions`,
`max_sort_columns`, `max_group_by_columns`, `max_aggregations`,
`max_correlation_columns`); the engine passes the values from `Settings`.
Grouped aggregates are emitted with `ORDER BY <group columns>` so results are
deterministic.

### Security model

1. **Values never interpolated** — all user-supplied filter values are returned
   as `?` positional parameters.  The SQL string contains only validated
   identifiers and literal integers (LIMIT).
2. **Identifiers double-quoted** — every column name is passed through
   `_quote_identifier()` which wraps in `"` and escapes embedded `"` as `""`.
3. **Column names validated** — each referenced column is looked up in
   `ProfileSummary.columns` before being quoted; unknown columns raise
   `UnknownColumnError`.
4. **Operators from allowlist** — filter operators are checked against a
   per-logical-type `frozenset`; type-incompatible operators raise
   `ColumnTypeError`.
5. **Functions from allowlist** — aggregation functions are validated against
   `_ALL_FUNCTIONS`; unknown names raise `QueryBuilderError`.
6. **LIKE wildcard injection prevented** — `contains` values are passed through
   `_escape_like_pattern()` which escapes `\`, `%`, and `_` before wrapping the
   value in `%…%`.  The DuckDB `ESCAPE '\'` clause is emitted alongside.
7. **Sort directions from allowlist** — `asc`/`desc` validated against
   `_VALID_DIRECTIONS`; any other value raises `QueryBuilderError`.
8. **Aggregation/type compatibility (M3, added in M4)** — `SUM`, `AVG`,
   `MEDIAN`, `STDDEV` require a numeric column; `COUNT`, `DISTINCT_COUNT`,
   `MIN`, `MAX` accept any type.  Violations raise `ColumnTypeError` before
   DuckDB is reached.
9. **Value/type compatibility (M3, added in M4)** — numeric columns need a
   finite int/float (not bool); boolean columns need a bool; categorical/text
   need a string; datetime columns need a timezone-naive ISO 8601 string,
   which is re-emitted in canonical form (`2024-01-31` or
   `2024-01-31 09:30:00`).

### DuckDB table convention

The generated SQL references the table name `dataset`.  The execution layer
(M4) registers the in-memory DataFrame under that exact name via
`duckdb.register("dataset", df)` before executing the query.

### Exception hierarchy

```
QueryBuilderError (ValueError)
├── UnknownColumnError    — column not in ProfileSummary
├── ColumnTypeError       — operator/function incompatible with column type
├── MissingValueError     — operator requires a value but None was given
├── InvalidAliasError     — alias empty or exceeds 255 chars
├── DuplicateAliasError   — two specs resolve to the same output alias
└── ResourceLimitError    — a request-size limit was exceeded

AnalysisEngineError (Exception)          — str(exc) is always user-safe
├── DatasetNotReadyError          — not PROFILED / no profile / no sheet selected
├── DatasetFileNotFoundError      — stored file missing, unreadable, bad storage key
├── UnsupportedDatasetFormatError — file_type not csv/xlsx
├── DatasetLoadError              — unparseable file, invalid profile, profile mismatch
│   └── NonFiniteValueError       — a numeric column contains ±Infinity
├── AnalysisExecutionError        — DuckDB failed executing a built query
└── AnalysisTimeoutError          — query exceeded analysis_query_timeout_seconds
```

`QueryBuilderError` means the *request* is invalid for this dataset (M5 → 400).
`AnalysisEngineError` means a valid request could not be executed.  Neither
message contains SQL, file paths or stack traces; the underlying cause is
chained on `__cause__` for server-side logging.  HTTP mapping is M5 work.

---

## DuckDB Execution Engine (Milestone 4 — Implemented)

**Location:** `apps/backend/app/services/analysis/engine.py`,
`apps/backend/app/services/analysis/dataset_loader.py`.
Independent of FastAPI — no routes or persistence (those are M5).

### Entry points

```python
execute_analysis(request, dataset: Dataset, *, storage=None, settings=None) -> AnalysisResult
execute_on_frame(request, profile: ProfileSummary, frame: pd.DataFrame, *, settings=None) -> AnalysisResult
load_dataset(dataset: Dataset, *, storage=None, settings=None) -> LoadedDataset(frame, profile)
```

### Execution flow

1. **Build** — the request goes through the M2/M3 query builder with limits
   from `Settings`.  Any validation failure raises `QueryBuilderError` before
   a DuckDB connection is opened.  The engine never writes SQL of its own.
2. **Connect** — a fresh `duckdb.connect(":memory:")` per request with
   `enable_external_access=false` (no file/network table functions),
   extension auto-install/auto-load disabled, `memory_limit` and `threads`
   from settings, and `lock_configuration=true` (no `SET` can undo the above).
   No persistent database files are created.
3. **Register** — the DataFrame is registered under the fixed name `dataset`;
   no user input selects the table name.
4. **Execute** — `conn.execute(sql, parameters)`; values are always bound.
   A watchdog `threading.Timer` calls `conn.interrupt()` at
   `analysis_query_timeout_seconds`, surfacing `AnalysisTimeoutError`.
5. **Close** — the connection is closed in `finally` on success, validation
   failure after connect, execution error and timeout alike.

### Dataset loading strategy

- The file is resolved only from trusted `Dataset` metadata:
  `storage.get_path(dataset.storage_path)`, which rejects anything but a bare
  filename (path traversal).  Analysis requests carry no paths.
- The dataset must be `PROFILED` with a stored profile; XLSX also needs
  `selected_sheet`.
- Parsing **reuses the Phase 1 readers** (`read_csv` / `read_excel`) with the
  same limits, so the frame is exactly what was profiled (delimiter sniffing,
  encoding fallback, column de-duplication, blank-row removal).
- Columns are coerced to their **profiled logical types**: numeric stays
  numeric (±Infinity is **rejected** — see below); boolean stays bool; datetime →
  `datetime64` (unparseable values → NULL; offsets normalised to UTC, then
  dropped); categorical/text → string.  Columns missing from the profile are
  dropped.  A profiled column missing from the file raises `DatasetLoadError`.
- The stored file and the stored profile are read only — never modified.
- **XLSX:** openpyxl cached cell values (formulas never evaluated), using the
  sheet chosen at profiling.  Cell formatting is lost, and mixed-type text
  columns are stringified (`7` → `"7"`).

### Result structure (`AnalysisResult`)

Every operation returns the same tabular shape:

| Field | Meaning |
|---|---|
| `operation` | `filter` \| `sort` \| `aggregate` \| `describe` \| `correlate` |
| `columns` | Output column names |
| `rows` | Positional lists aligned with `columns` (not dicts, so duplicate names survive) |
| `row_count` | `len(rows)` |
| `truncated` / `truncation_reason` | `row_limit` or `byte_limit`; `null` when complete |
| `result_limit` | Row limit applied (filter/sort/aggregate); `null` for describe/correlate |
| `execution_ms` | Wall-clock time including query build, execution and shaping |

- **filter / sort:** the dataset's (profiled) columns.
- **aggregate:** group-by columns then aggregation aliases (default
  `<function>_<column>`), ordered by the group columns.
- **describe:** `["column","count","mean","median","std","min","max","q1","q3"]`,
  one row per numeric column.  Reshaped positionally, so a column literally
  named `a_mean` cannot be confused with column `a`'s mean.
- **correlate:** `["column", c1, c2, …]`, a full symmetric matrix.

**JSON safety:** every cell is converted to `str | int | float | bool | null`.
Datetimes/dates/times → ISO 8601 text; a computed NaN (undefined statistic,
e.g. correlation with a constant column) → `null`; a computed ±Infinity
(overflow, e.g. `SUM` of values near the float maximum) fails the request
with `AnalysisExecutionError` rather than becoming `null`; Decimal →
float; NumPy scalars → Python scalars; UUID → text; bytes → hex.  Results
always serialise with `json.dumps(..., allow_nan=False)`.

**Truncation and response size:** the builder is asked for
`max_analysis_result_rows + 1` rows; the extra row only signals truncation and
is never returned (exactly `limit` rows → `truncated=false`).
`max_analysis_result_bytes` bounds the **whole serialized `AnalysisResult`**
(metadata + columns + rows), measured as compact strict UTF-8 JSON
(`json.dumps(..., separators=(",", ":"), ensure_ascii=False, allow_nan=False)`).
The engine reserves a worst-case allowance for the metadata, then keeps the
longest *prefix* of rows that fits; rows are never skipped or edited.

- Either limit sets `truncated=true`.  `truncation_reason` is `byte_limit`
  whenever the byte limit removed rows (even if the row limit also applied),
  otherwise `row_limit`; `null` when complete.
- Metadata (`operation`, `columns`, `result_limit`, `execution_ms`) is always
  returned, including for describe/correlate (whose header row of columns is
  kept in full).
- A single cell larger than the budget yields `rows=[]`, `row_count=0`,
  `truncated=true`, `truncation_reason="byte_limit"` — never a partial cell.
- If the limit is configured below the metadata size itself, no rows are
  returned (flagged as above); only then can the response exceed the limit.

### Non-finite numeric values

Infinite values must never change results silently (previously they became
NULL, which altered counts and means).

| Input | Behaviour |
|---|---|
| `inf`, `-inf`, `Infinity`, `+inf` … in a numeric CSV column | **Rejected** at load: `NonFiniteValueError` (a `DatasetLoadError`), message names the column and count, no paths or SQL |
| `inf` text in an otherwise numeric XLSX column | Same (Excel cannot store ±Infinity as a number; pandas converts the text) |
| `NaN`, `nan`, `NA`, blank | **Missing value** (pandas' standard NA markers).  Phase 1 profiling already counts these in `missing_count`; analysis treats them as NULL |
| Finite values, including extremes (`1e300`, float max) | Unchanged |
| A frame passed directly to `execute_on_frame` | Same check runs before DuckDB is opened |
| Computed ±Infinity (overflow) | `AnalysisExecutionError`; never emitted as `null` |

The stored file and profile are never modified; the user must fix the data and
re-upload.  Phase 1 upload and profiling still accept such files; the
rejection happens when analysis loads the data.

### Statistical semantics

| Statistic | Definition | Reference match |
|---|---|---|
| mean / AVG | arithmetic mean of non-null values | `pandas.Series.mean()` |
| std / STDDEV | **sample** standard deviation (`STDDEV_SAMP`, ddof=1) | `pandas .std()`, `np.std(ddof=1)` — *not* NumPy's default ddof=0 |
| median / MEDIAN | 50th percentile, linear interpolation | `pandas .median()` |
| q1 / q3 | `PERCENTILE_CONT(0.25/0.75)` (linear interpolation) | `pandas .quantile()` / `describe()` 25%/75% |
| count / COUNT | non-null values | `pandas .count()` |
| DISTINCT_COUNT | distinct non-null values | `pandas .nunique()` |
| Pearson r | `CORR(a,b)` over rows where **both** are non-null (pair-wise) | `DataFrame.corr()`; `np.corrcoef` on pair-wise complete rows |
| Correlation diagonal | 1.0 if sample std > 0, else `null` | pandas (`NaN` for constant / <2 values) |

Nulls: comparisons never match NULL (SQL three-valued logic, same as a pandas
mask); `is_null`/`is_not_null` test it explicitly.  Sorts put NULLs last in
both directions (pandas `na_position="last"`).  `GROUP BY` keeps NULL as its
own group (pandas `dropna=False`).  On an empty table `COUNT` is 0 and other
aggregates are `null`.  Std with one value, and correlations with fewer than
two complete pairs or zero variance, are `null`.

Verified with `rel=1e-9`–`1e-12` tolerances against pandas/NumPy on a seeded
2 000-row dataset with ~10% independent nulls per column
(`tests/unit/test_analysis_engine.py`).

### Known limitations

- **Leading zeros in all-digit columns:** Phase 1 profiles a column such as
  `02139, 10001` as numeric, so the zeros are already lost at profiling.  M4
  follows the profile.  Mixed identifiers (`00123`, `A-7`) are text and keep
  their zeros.
- Datetime filter values are timezone-naive; offsets are rejected.  Stored
  datetimes with offsets are compared in UTC.
- Mixed-offset datetime text is profiled as categorical by Phase 1, so it is
  filtered as text, not as datetimes.
- Whole file is parsed per request (bounded by `max_dataset_rows` and the
  upload size limit).  No caching yet.
- The timeout interrupts DuckDB work only; file parsing before execution is
  bounded by the dataset size limits, not by the timer.
- Filters are AND-only; `contains` is case-sensitive (v1 contract).

### M4 acceptance criteria

- [x] DuckDB added as a runtime dependency; `test_query_builder_duckdb.py` runs (never skipped)
- [x] Dataset loaded only via trusted metadata; CSV and XLSX; profile types preserved
- [x] All five operations execute via builder SQL with bound parameters
- [x] Aggregation/type and value/type compatibility validated before execution (M3 gaps closed)
- [x] Unknown columns raise `UnknownColumnError` (M5 maps to 400), never a SQL error
- [x] Datasets without numeric columns give a clear error for describe/correlate
- [x] Descriptive statistics and Pearson correlation match pandas/NumPy
- [x] Row and byte truncation are explicit; output is strict JSON
- [x] Settings-driven resource limits and query timeout enforced
- [x] Connections closed on success and on every failure path; no files written
- [x] Original file and stored profile unchanged
- [x] Typed, user-safe errors; no HTTP mapping (M5)
- [ ] API routes, persistence, frontend — M5/M6, not implemented

## Dependencies

- `duckdb>=1.1.0,<2.0` — in-process SQL analytical engine (added in M4; 1.5.6 verified)

No LLM dependencies. No LangGraph. No OpenAI SDK.
