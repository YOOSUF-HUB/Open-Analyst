# Phase 2 — Deterministic Analysis Engine

> **Status:** Complete. M1–M6 are merged into `main` (last: PR #4, merge
> `751f114`), and CI passed on `main` (GitHub Actions run 47539158357).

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
- FastAPI routes: submit/list nested under `/api/v1/datasets/{dataset_id}/analyses`;
  get/delete at `/api/v1/analyses/{analysis_id}`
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

## Endpoints (Implemented in M5)

```
POST   /api/v1/datasets/{dataset_id}/analyses   Submit and run an analysis
GET    /api/v1/datasets/{dataset_id}/analyses   List a dataset's analyses (paginated, newest first)
GET    /api/v1/analyses/{analysis_id}           Get one analysis with its result
DELETE /api/v1/analyses/{analysis_id}           Delete one analysis record
```

Get/delete use a flat path (decision D1 in the M5 review); the nested paths
previously planned here were not implemented.  Full contract:
[API_SPECIFICATION.md](../API_SPECIFICATION.md).

---

## Implementation Milestones

| # | Milestone | Deliverables | Status |
|---|---|---|---|
| M1 | Schema and DB Foundation | Pydantic schemas, `AnalysisRecord` model, Alembic migration | Done |
| M2 | Query Builder | Column validation, identifier quoting, parameterised SQL, allow-lists | Done |
| M3 | Column Validation Layer | Validate requested columns against `profile_summary` | Done (type/limit gaps closed in M4) |
| M4 | DuckDB Execution Engine | filter, sort, aggregate, describe, correlate operations | Done |
| M5 | FastAPI Routes | 4 endpoints, result persistence, error handling | Done |
| M6 | Frontend Analysis Panel | Request builder UI, result display | Done — M6.1–M6.7 implemented, verified in the browser against Docker Compose, merged (PR #4) |
| M7 | Documentation | All phase-numbering conflicts resolved, API spec updated | Done (API spec updated in M5; phase numbering and project docs synchronised in Phase 3 M1) |

---

## Acceptance Criteria

- [x] All five operation types execute correctly against a profiled dataset
- [x] Descriptive statistics match Pandas/NumPy reference values
- [x] Pearson correlation matches NumPy reference values
- [x] Column names and values are never interpolated into raw SQL strings
- [x] An unknown column name returns 400, not a SQL error
- [x] A dataset with no numeric columns returns a clear error (400) for describe/correlate
- [x] Results are persisted and retrievable by record ID
- [x] Deleting a dataset cascades to its analysis records
- [x] All CI checks pass — as configured in `.github/workflows/ci.yml`:
      backend `ruff check`, `ruff format --check`, `pytest`; backend
      PostgreSQL 16 job `pytest -m postgres tests/postgres`; frontend
      `tsc --noEmit`, `vitest` (`npm test`), `npm run build`.  No Python type
      checker (e.g. mypy) is configured; adding one would be a separate decision.
      (Passed in GitHub Actions on `main`, run 47539158357.)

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
| `max_concurrent_analyses` | 2 |

The request schemas cap requests structurally (exceeding → 422): filter
conditions 20, sort columns 10, group-by columns 5, aggregations 20,
describe/correlate `columns` 200 (= default `max_dataset_columns`), names and
aliases 255 characters, string filter values 1 000 characters.  The
per-request settings can only tighten those ceilings: `Settings` rejects a
larger value at startup.  All settings are environment variables (upper
case) forwarded by `compose.yaml`.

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
├── engine.py          — M4: DuckDB execution, result shaping, resource bounds
└── records.py         — M5: API orchestration, transactions, status, concurrency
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
chained on `__cause__` for server-side logging.  The HTTP mapping (M5) is
in the FastAPI Analysis API section below.

---

## DuckDB Execution Engine (Milestone 4 — Implemented)

**Location:** `apps/backend/app/services/analysis/engine.py`,
`apps/backend/app/services/analysis/dataset_loader.py`.
Independent of FastAPI — routes and persistence are layered on top in M5.

### Entry points

```python
execute_analysis(request, dataset: DatasetSource, *, storage=None, settings=None) -> AnalysisResult
execute_on_frame(request, profile: ProfileSummary, frame: pd.DataFrame, *, settings=None) -> AnalysisResult
load_dataset(dataset: DatasetSource, *, storage=None, settings=None) -> LoadedDataset(frame, profile)
# M5 additions
require_analysable(dataset: DatasetSource) -> ProfileSummary
validate_analysis_request(request, profile, *, settings=None) -> None
# DatasetSource: the Dataset ORM row or a frozen DatasetSnapshot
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
- [x] API routes and persistence — M5 (below)
- [x] Frontend analysis panel — M6 (see below)

---

## FastAPI Analysis API (Milestone 5 — Implemented)

**Files:** `app/api/v1/routes/analyses.py` (HTTP mapping only),
`app/services/analysis/records.py` (orchestration).  Reuses the M2–M4
builder, loader, engine, schemas and exceptions; M4 gained two additive
public helpers only — `dataset_loader.require_analysable(dataset)` (the
metadata checks `load_dataset` already ran, now callable on their own) and
`engine.validate_analysis_request(request, profile, settings=…)` (runs the
engine's own `_build_query` without executing).  `DatasetSnapshot` (frozen,
deep-copied profile) lets the engine run without any session-bound object.

### Submit lifecycle

```
POST body ─► Pydantic (422) ─► dataset exists? (404) ─► require_analysable (400/422)
          ─► validate_analysis_request (400) ─► acquire slot (503 + Retry-After)
          ─► INSERT running, COMMIT  ← TX-A; DatasetSnapshot taken before commit
          ─► execute_analysis(snapshot)  ← no DB transaction open
          ─► TX-B: reload record ─► completed + result | failed + message, COMMIT
          ─► release slot (finally) ─► 201 / mapped error
```

| Stage | Failure | Record | HTTP |
|---|---|---|---|
| Body/path parsing | schema/limits | none | 422 |
| Dataset lookup | missing | none | 404 |
| Readiness | not `PROFILED`, no sheet | none | 400 |
| Readiness | invalid stored profile, unsupported type | none | 422 |
| Request validation | any `QueryBuilderError` | none | 400 |
| Slot | none free | none | 503 |
| Insert | dataset deleted meanwhile (FK) | none | 404 |
| Insert | other DB error | none (rolled back) | 500 |
| Execution | file missing/unreadable | `failed` | 404 |
| Execution | unparseable / profile mismatch / ±Infinity | `failed` | 422 |
| Execution | timeout | `failed` | 504 |
| Execution | DuckDB error / overflow | `failed` | 500 |
| Execution | unexpected exception | `failed` (generic message) | 500 |
| TX-B | record or dataset deleted meanwhile | gone | 409 |
| TX-B | commit of result fails | rolled back, then `failed` | 500 |
| TX-B | DB also refuses the failure update | stays `running` (logged) | 500 |

Failed responses after a record exists carry `X-Analysis-Record-Id`.  Every
`detail` is the typed exception's user-safe `str()`; anything else becomes the
generic 500 message, with the full exception logged server-side.

### Transactions

- TX-A and TX-B are short; no transaction is held while the file is read
  and DuckDB runs (asserted in SQLite tests via `Session.in_transaction()`
  and on PostgreSQL via `pg_stat_activity` — no "idle in transaction").
- Result, status and `completed_at` are written in one commit.  On a failed
  commit the session is rolled back before the failure update, so a partial
  result is never persisted.
- Status transitions are enforced (`running → completed | failed`;
  terminal states are final).

### Concurrency

`max_concurrent_analyses` (default 2) sizes a process-wide
`threading.BoundedSemaphore`, acquired non-blocking after validation and
released in `finally`.  Rejected requests get 503 with `Retry-After: 5` and
create no record.  Per process: with N uvicorn workers the effective cap is
N × the setting.

### Known limitations (M5)

- **Stale `running` records** (decision D4, reconciliation deferred): a
  process crash during execution, or a database outage that also prevents
  recording the failure, leaves the record `running` indefinitely.  The
  latter is logged with the record id.
- No authentication or ownership: any client that can reach the API can
  list, read and delete any dataset's analyses.
- Results (≤ 5 MB each) accumulate with no retention policy.
- The timeout bounds DuckDB only; file parsing before it is bounded by the
  dataset size limits.  There is no overall HTTP request deadline.
- `get_db()` creates a new SQLAlchemy engine per request (Phase 1 design);
  M5's two commits per submit work correctly but pay that cost.
- Timestamps are always serialised in UTC (`Z` suffix), whatever the
  database session's time zone: the `UTCDateTime` column type converts
  values read from PostgreSQL to UTC, and the response schemas'
  serializers normalise again via `app/utils/timestamps.to_utc`.  Naive
  datetimes are rejected, except from SQLite (test-only), whose values are
  UTC by construction.

### M5 acceptance criteria

- [x] Four endpoints (flat get/delete, nested submit/list); handlers are sync `def`
- [x] All five operations persist as `completed` with a typed `AnalysisResult` (CSV and XLSX)
- [x] Validation, readiness and capacity rejections create no record
- [x] Execution failures persist `failed` with a safe message; `X-Analysis-Record-Id` returned
- [x] Every handled path ends `completed` or `failed`; crash case documented
- [x] No DB transaction open during execution (SQLite + PostgreSQL tests)
- [x] HTTP mapping as above; no SQL, paths, tracebacks or cell values in responses
- [x] Paginated, newest-first list without result payloads
- [x] Dataset deletion cascades; analysis deletion affects nothing else
- [x] Truncated results persisted and returned unchanged
- [x] Concurrency cap with 503 + `Retry-After`; slot always released
- [x] Request ceilings in schemas, settings bounded by them
- [x] PostgreSQL 16 suite (`tests/postgres`) and CI job
- [x] compose forwards all analysis settings

## Frontend Analysis Panel (Milestone 6 — Implemented)

M6 was delivered in steps M6.1–M6.7, all implemented.  The analysis panel is
the Data Explorer's **Analysis** tab; design decisions are summarised in
[ARCHITECTURE.md](../ARCHITECTURE.md#analysis-panel-phase-2-m6--decisions).

### M6.1 — Types and API client (Implemented, awaiting review)

**`apps/frontend/src/types/analysis.ts`** mirrors `app/schemas/analysis.py`
field for field (snake_case JSON names):

- Literals: `AnalysisOperation` (from the runtime list `ANALYSIS_OPERATIONS`),
  `AnalysisStatus`, `FilterOperator`, `AggregationFunction`, `SortDirection`.
- Requests: `FilterCondition`, `FilterRequest`, `SortColumn`, `SortRequest`,
  `AggregationSpec`, `AggregateRequest`, `DescribeRequest`,
  `CorrelateRequest`, and the `AnalysisRequest` union discriminated by
  `operation`.  Fields with a Pydantic default are optional (`direction`,
  `group_by`, `alias`, `value`, describe/correlate `columns`, `method`);
  `operation` is always required (it is the discriminator).
- Responses: `ResultValue`, `AnalysisResult` (incl. `truncated`,
  `truncation_reason`, `result_limit`, `execution_ms`),
  `AnalysisRecordResponse`, `AnalysisRecordSummary` (no `result`,
  `parameters`, `updated_at` or `dataset_id`), `AnalysisListResponse`,
  `AnalysisDeleteResponse`, plus `ListAnalysesOptions`.  Response fields are
  always present, so nullable ones are `T | null`.
- `parameters` is `Record<string, unknown>`, matching the backend's `dict`.

**`apps/frontend/src/services/api.ts`** (same `request<T>()` client):

- `submitAnalysis(datasetId, request)` → `POST /api/v1/datasets/{id}/analyses`
- `listAnalyses(datasetId, {limit, offset})` → `GET …/analyses?limit=&offset=`
  (built with `URLSearchParams`; omitted options are not sent)
- `getAnalysis(id)` → `GET /api/v1/analyses/{id}`
- `deleteAnalysis(id)` → `DELETE /api/v1/analyses/{id}`
- Path ids are `encodeURIComponent`-encoded.

**`ApiError`** (backward compatible — `status` and `message` unchanged):

- New optional `retryAfterSeconds` (from `Retry-After`: delta-seconds or an
  HTTP date) and `analysisRecordId` (from `X-Analysis-Record-Id`); both are
  `undefined` when the header is missing or invalid, and header parsing never
  throws.
- FastAPI validation arrays are formatted as `field.path: message`, joined by
  `; ` (request location and the analysis union tag are dropped, and
  Pydantic's `Value error, ` prefix removed).  String details are unchanged;
  other shapes fall back to JSON; a missing detail stays `HTTP <status>`.
  This applies to every endpoint, including Phase 1 upload/profile errors.
- A rejected `fetch` (backend unreachable) becomes `ApiError` with status
  `0` (`NETWORK_ERROR_STATUS`).  Caller aborts (`AbortError`) are rethrown
  unchanged; HTTP errors are never turned into network errors.

**Tests:** `src/test/analysisApi.test.ts` (15) and 32 new cases in
`src/test/api.test.ts`; fixtures use response bodies captured from the M5
API.  Verification: `vitest` 67 passed (21 existing + 46 new);
`tsc --noEmit` clean; `npm run build` succeeds (the existing >500 kB chunk
warning is unchanged — ECharts; bundle +1.7 kB).  The frontend has no
ESLint/Prettier configuration; `npm run lint` is `tsc --noEmit`.


### M6.2 — Analysis helpers (Implemented, awaiting review)

**`apps/frontend/src/lib/analysis.ts`** — pure functions, no React, no
analytical computation (the backend computes every value):

- **Mirrored backend rules** for form choices: `OPERATORS_BY_TYPE`
  (`_OPERATORS_BY_TYPE`), `FUNCTION_TYPES` (`_FUNCTION_TYPES`),
  `operatorsForType`, `operatorNeedsValue`, `isFunctionAllowed`,
  `columnsForFunction`, `numericColumns`, `defaultAlias` (backend's
  `<function>_<column>`), and `REQUEST_LIMITS` (schema ceilings 20/10/5/20,
  filter strings 1000).  `src/test/analysisBackendSync.test.ts` reads
  `query_builder.py` as text and fails if the two maps drift (verified by a
  deliberate mutation).
- **Input → request:** `parseFilterValue(raw, type)` converts form text to the
  JSON type the backend expects (number / boolean / string; plain decimal
  notation only); `getRequestIssues(request)` lists structural gaps
  (missing column or value, value given for `is_null`, row ceilings, blank
  alias, describe < 1 / correlate < 2 explicit columns).  Type/limit checks
  that need settings stay on the backend.
- **Display:** `formatCell` (null → "null", numbers ≤ 6 fraction digits),
  `formatTimestamp` (UTC → local or given zone), `formatDuration`,
  `resultColumnLabel` (describe headers), `describeTruncation`, and label maps
  for operations, operators, functions and statuses.
- **Errors:** `describeAnalysisError(error, context)` →
  `{kind, message, recordId?, retryAfterSeconds?, refreshHistory}` with
  `context` = `submit | load | delete | history`, because a 404 means
  "dataset gone" on submit/history but "analysis deleted" on load/delete.
  Kinds: validation, record_failed, dataset_not_found, analysis_not_found,
  deleted_during_run (409), busy (503, uses `Retry-After`), timeout (504),
  server, network, unknown.
- **Charts** (ECharts options built from backend values unchanged):
  `aggregateChartSpec` (exactly one group-by column, 1–50 groups, ≥ 1
  all-numeric aggregation column) + `buildAggregateBarOption`;
  `isHeatmapRenderable` (square matrix, 2–30 columns) +
  `buildCorrelationHeatmapOption` (diverging −1…1 scale; null coefficients
  become empty cells labelled "—"); `groupByFromParameters`.

**Tests:** `src/test/analysisLib.test.ts` (51) and
`src/test/analysisBackendSync.test.ts` (2).  Verification: `vitest` 120
passed (67 before M6.2); `tsc --noEmit` clean; `npm run build` succeeds
(bundle unchanged — nothing in the app imports the helpers yet).

### M6.3 — Operation selector and forms (Implemented, awaiting review)

All under `apps/frontend/src/components/analysis/`.  The forms are controlled
views over plain *drafts*; they make no API calls and hold no state of their
own, so the workspace (M6.6) can keep one draft per operation and switching
operations does not lose input.

- **`OperationSelector.tsx`** — five toggle buttons (`aria-pressed`).
- **`forms/drafts.ts`** — draft types, `initialDrafts()`, and
  `buildRequest(operation, drafts, columns)` → `{request, issues}` (plus one
  builder per operation).  `issues` combines `getRequestIssues` with the
  backend rules a form can know: filter values parsed by column type
  (`parseFilterValue`), no value sent for `is_null`/`is_not_null`, datetime
  date + optional time joined without an offset, blank aliases omitted (others
  trimmed), duplicate aggregation result names (incl. the backend default
  `<function>_<column>`), numeric-only functions, and describe/correlate on
  datasets with too few numeric columns.  Run should be enabled only when
  `issues` is empty.
- **`forms/ColumnChecklist.tsx`** — shared column picker: optional
  "all numeric columns" radio (`null`), cap with disabled extra boxes, and
  selections kept in profile order.
- **`forms/FilterForm.tsx`** — 1–20 condition rows; operators limited by
  column type; value input by type (number, true/false select, date + optional
  time, text ≤ 1000 chars); hidden for `is empty`/`is not empty`.  Changing to
  a column of another type resets a disallowed operator and clears the value.
- **`forms/SortForm.tsx`** — 1–10 rows of column + ascending/descending.
- **`forms/AggregateForm.tsx`** — group-by checklist (0–5) and 1–20
  aggregation rows; numeric-only functions list only numeric columns and
  clear a column that no longer fits; the result-name placeholder shows the
  backend default.
- **`forms/DescribeForm.tsx`**, **`forms/CorrelateForm.tsx`** — "all numeric
  columns" (`columns: null`) or a picked list (≥ 1 / ≥ 2); a message instead
  of the form when the dataset has no / fewer than two numeric columns.
  Correlate never sends `method` (backend default `pearson`).
- `forms/fieldStyles.ts` — shared Tailwind classes.

**Tests:** `src/test/analysisDrafts.test.ts` (22, draft → request) and
`src/test/AnalysisForms.test.tsx` (27, user-event through a test harness
wired as M6.6 will wire the forms).  Verification: `vitest` 169 passed (120
before M6.3); `tsc --noEmit` clean; `npm run build` succeeds (bundle
unchanged — the forms are not mounted yet).

### M6.4 — Result views and charts (Implemented, awaiting review)

All under `apps/frontend/src/components/analysis/`; display only — every
value shown or charted is the backend's, unchanged (formatting aside).

- **`AnalysisResultView.tsx`** — one record: operation, status badge,
  started/completed time (UTC → viewer's local time), execution time and row
  count; then by status: `failed` → `error_message` alert (generic fallback);
  `running`/`pending` → "not finished yet, refresh the history" (no polling,
  D2); `completed` → truncation notice, chart where it applies, table.
- **`ResultTable.tsx`** — positional table for all operations (index keys, so
  duplicate output names are safe); nulls in muted italic, numbers
  right-aligned via `formatCell`; describe headers relabelled ("Std dev",
  "Q1"…); describe/correlate rows labelled by their first cell (row
  headers); 100 rows per page with Previous/Next over the returned rows only
  (a new result starts on page 1); empty → "No rows matched." (filter) or
  "No results.".
- **`TruncationNotice.tsx`** — `describeTruncation` message for `row_limit` /
  `byte_limit` (`role="status"`).
- **`AggregateBarChart.tsx`** — shown only when `aggregateChartSpec` allows it
  (one group-by column from the stored `parameters`, ≤ 50 groups, numeric
  aggregation columns).
- **`CorrelationHeatmap.tsx`** — shown when `isHeatmapRenderable` (2–30
  columns); above 30 a note points to the table.  The table is always shown
  as the accessible fallback.  Null coefficients are empty cells labelled
  "—".
- **`AnalysisStatusBadge.tsx`** — status → `Badge` variant (completed default,
  failed destructive, running secondary, pending outline).

**Tests:** `src/test/AnalysisResultView.test.tsx` (23; ECharts stubbed so the
exact options passed to each chart are asserted).  Verification: `vitest` 192
passed (169 before M6.4); `tsc --noEmit` clean; `npm run build` succeeds (JS
bundle unchanged — not mounted yet; CSS +1 kB from the new Tailwind classes).

### M6.5 — Analysis history (Implemented, awaiting review)

**`apps/frontend/src/components/analysis/AnalysisHistory.tsx`** — the
dataset's analyses, newest first, from `listAnalyses(datasetId, {limit: 10,
offset})` (summaries only; results are fetched one at a time by the parent).

- **Props:** `datasetId`, `refreshKey` (change it after a submit to return to
  page 1 and reload), `selectedRecordId`, `onSelect(id)`, `onDeleted(id)`,
  optional `onDatasetNotFound()`.  The component owns paging and loading.
- **Entries:** operation, status badge, local start time, and for failed
  records the error message (two lines, full text on hover); the selected
  entry is highlighted (`aria-current`).
- **Paging:** "11–20 of 37" with Previous/Next (disabled at the ends and
  while loading); hidden for ≤ 10 entries.  If a page comes back empty (its
  last entry was deleted, here or elsewhere) the last non-empty page is shown.
- **Refresh** reloads the current page.  Loads go through one effect with a
  `cancelled` flag, so a late response for an earlier dataset/page is ignored.
- **Delete:** inline two-click confirmation ("Confirm?", disarms after 3 s,
  D6) → `deleteAnalysis`; on success `onDeleted` and reload.  A 404 shows
  "This analysis was already deleted.", calls `onDeleted` and reloads; other
  errors (e.g. network) show the message and keep the entry.
- **States:** "Loading history…" on first load; "No analyses yet — run one
  to see it here."; load errors as an inline alert with Retry (the last
  loaded page stays visible); a 404 on listing shows "This dataset no longer
  exists." and calls `onDatasetNotFound`.  Messages come from
  `describeAnalysisError(error, "history" | "delete")`.

**Tests:** `src/test/AnalysisHistory.test.tsx` (17; the API module is mocked
with a small in-memory backend, the real `ApiError` is kept).  Verification:
`vitest` 209 passed (192 before M6.5); `tsc --noEmit` clean; `npm run build`
succeeds (JS bundle unchanged — not mounted yet).

### M6.6 — Workspace and Data Explorer integration (Implemented, awaiting review)

**`apps/frontend/src/components/analysis/AnalysisWorkspace.tsx`** (`datasetId`,
`columns`, `onDatasetGone`) — history on the left, builder and result on the
right (stacked on small screens).  It owns the selected operation, one draft
per operation, submit state, the selected record and the history's
`refreshKey`.

- **Run** is enabled only when `buildRequest` reports no issues; the issues
  are listed under the form.  While running, the button shows a spinner and
  "Running…" and the form is disabled.
- **Success (201):** the returned record is shown directly (no extra GET) and
  the history returns to page 1 and reloads.
- **Errors** (messages from `describeAnalysisError(error, "submit")`, shown
  above Run):
  - 400/422 validation, network, 500 without record → message only.
  - 503 → busy message; Run disabled for `Retry-After` seconds.
  - 504 / execution failures with `X-Analysis-Record-Id` → message, history
    reloaded, and the failed record opened in the result panel.
  - 409 → "deleted before it completed", history reloaded (its record id
    names a deleted record, so it is not opened).
  - 404 without record (dataset gone), from submit or from the history list →
    the workspace is replaced by "This dataset no longer exists." with an
    **Upload a dataset** button (`onDatasetGone`).
- **History selection** loads the full record with `getAnalysis`; a request
  counter ensures only the latest submit/selection updates the result panel.
  A 404 there shows "This analysis has been deleted." and reloads the
  history.  Deleting the shown record clears the result panel.

**`apps/frontend/src/pages/DataExplorer.tsx`** — the ready view gains a
**Profile / Analysis** tab bar (`role="tablist"`).  Profile holds the existing
content unchanged.  The workspace mounts on the first visit to Analysis and
then stays mounted (hidden panels), so switching tabs keeps drafts and the
result; it is keyed by dataset id, and a new upload starts on Profile.
`onDatasetGone` returns to the upload screen with "This dataset no longer
exists. Upload a file to continue."  Upload, sheet selection, preview and
dataset delete are unchanged.

**Tests:** `src/test/AnalysisWorkspace.test.tsx` (13; real forms, history and
result view with the API module and ECharts mocked) and 3 new tab tests in
`src/test/DataExplorer.test.tsx` (workspace stubbed; the 2 existing tests are
unchanged).  Verification: `vitest` 225 passed (209 before M6.6); `tsc
--noEmit` clean; `npm run build` succeeds (JS 1,238.00 → 1,276.32 kB now the
panel is mounted; the existing >500 kB chunk warning is unchanged).

### M6.7 — Verification and documentation (Done, awaiting review)

**Automated** (`apps/frontend`): `npm test` 12 files / 225 tests passed;
`tsc --noEmit` clean; `npm run build` succeeds (JS 1,276.32 kB, the
pre-existing >500 kB chunk warning only).

**Manual, in a real browser** (headless Google Chrome 158 driven over the
DevTools protocol; Docker Compose stack: Vite dev server on :5173, backend
on :8000, PostgreSQL 16; migration head `c3d4e5f60781`).  A generated
240-row sales CSV (9 columns: numeric, categorical, text, boolean, datetime;
with missing values) and a 100,000-row version were uploaded through the UI.

| Check | Result |
|---|---|
| Tabs | Ready view opens on Profile; Analysis mounts on first open; switching tabs keeps the operation and result |
| Initial state | Run disabled; "Condition 1: choose a column." listed; empty history message |
| Filter | `region = North` AND `revenue ≥ 200` AND `order_date > 2024-06-01 09:30` (Chrome date + time inputs gave `2024-06-01`, `09:30`) → 15 rows, same rows as an independent Python filter of the CSV |
| Sort | `revenue desc, region` → 240 rows, top rows match Python; result paging "Rows 1–100 of 240" → "101–200" |
| Aggregate | group by `region`, `SUM(revenue)`, `COUNT(order_id) AS orders` → sums and counts match Python; bar chart drawn; `SUM` column list offered numeric columns only |
| Describe | all numeric columns → readable headers; revenue mean 276.013542, median 220.84, std 209.511429 match Python |
| Correlate | all numeric columns → heatmap drawn (diverging −1…1 scale) above the matrix table; r(revenue, units) = 0.632509 matches Python |
| History | 11 runs → "1–10 of 11"; Next → oldest entry; opening it reloads the full record; two-click delete ("Confirm?") removes it, clears the result panel and returns to page 1 with no pager |
| 400 | With `MAX_FILTER_CONDITIONS=1` (temporary), a 2-condition filter showed the backend message "Too many filter conditions: 2 (maximum 1)." inline; no history entry created |
| Truncation | Sorting 100,000 rows: "Showing the first 10,000 rows — results are limited to 10,000 rows. Add filters to narrow it."; "Rows 1–100 of 10,000" |
| 503 | With `MAX_CONCURRENT_ANALYSES=1` (temporary) and background requests holding the slot: "The server is busy running other analyses. Try again in 5 seconds."; Run disabled, re-enabled after ≈ 5 s; no record created |
| Console | No console errors or uncaught exceptions in either session |

The backend was restored to its defaults afterwards and the test datasets
were deleted through the API (their analysis records cascaded).

**Known limitations (accepted or deferred):**
- A reload loses the current dataset and its history (no dataset list API).
- In the aggregate bar chart, series share one y-axis, so a small series
  (e.g. a count beside a revenue sum) can be too small to see; the table shows
  every value.
- A null correlation coefficient is an empty, unshaded cell labelled "—".
- `running` records are not polled; the history's Refresh button updates them.
- Configured limits lower than the schema ceilings surface as backend 400s.
- Numeric result headers are left-aligned while numeric cells are
  right-aligned (cosmetic).

## Dependencies

- `duckdb>=1.1.0,<2.0` — in-process SQL analytical engine (added in M4; 1.5.6 verified)

No LLM dependencies. No LangGraph. No OpenAI SDK.
