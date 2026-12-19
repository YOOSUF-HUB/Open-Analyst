# API Specification

## Conventions

- **Base URL:** `/api/v1`
- **Content-Type:** `application/json`
- **Timestamps:** ISO 8601 with UTC timezone (`2024-01-01T12:00:00+00:00`)
- **Errors:** Standard FastAPI/Pydantic error format with `detail` field

### Error Response Shape

```json
{
  "detail": "Human-readable error message"
}
```

Any endpoint that uses the database can return `503` with `Retry-After: 5` when
no database connection becomes free in time. It is safe to retry. An analysis
whose result cannot be saved still returns the documented `500` with
`X-Analysis-Record-Id`.

Validation errors return a list of objects:
```json
{
  "detail": [
    {
      "loc": ["body", "field_name"],
      "msg": "field required",
      "type": "missing"
    }
  ]
}
```

---

## Health Endpoints

### GET /api/v1/health

Returns basic API health information. Always returns 200 when the backend is running.

**Response 200:**
```json
{
  "status": "ok",
  "version": "0.1.0",
  "timestamp": "2024-01-01T12:00:00+00:00"
}
```

**Fields:**
| Field | Type | Description |
|---|---|---|
| status | string | Always `"ok"` |
| version | string | Application version |
| timestamp | string | ISO 8601 UTC timestamp |

---

### GET /api/v1/health/ready

Checks whether the backend can successfully communicate with PostgreSQL.
Returns 200 if ready, 503 if the database is unavailable.

**Response 200:**
```json
{
  "status": "ready",
  "database": "connected",
  "timestamp": "2024-01-01T12:00:00+00:00"
}
```

**Response 503:**
```json
{
  "detail": {
    "status": "unavailable",
    "database": "unreachable",
    "timestamp": "2024-01-01T12:00:00+00:00"
  }
}
```

**Fields:**
| Field | Type | Description |
|---|---|---|
| status | string | `"ready"` or `"unavailable"` |
| database | string | `"connected"` or `"unreachable"` |
| timestamp | string | ISO 8601 UTC timestamp |

---

## Development API Docs

When `ENVIRONMENT=development` (the default), interactive API documentation is available:

- **Swagger UI:** http://localhost:8000/api/docs
- **ReDoc:** http://localhost:8000/api/redoc
- **OpenAPI JSON:** http://localhost:8000/api/openapi.json

API docs are disabled in production (`ENVIRONMENT=production`).

---

## Phase 1 Endpoints (Implemented)

### POST /api/v1/datasets/upload

Upload a CSV or Excel file. Profiles the dataset immediately (CSV and
single-sheet Excel). Multi-sheet Excel returns `NEEDS_SHEET_SELECTION`.

### POST /api/v1/datasets/{id}/profile

Select a sheet and profile a multi-sheet Excel dataset.

### GET /api/v1/datasets/{id}

Get dataset metadata (status, row/column counts, sheet names, error).

### GET /api/v1/datasets/{id}/profile

Get the full `ProfileSummary` for a profiled dataset.

### GET /api/v1/datasets/{id}/preview

Get a preview of dataset rows (default 100, max 500 via `?limit=`).

### DELETE /api/v1/datasets/{id}

Delete a dataset and its stored file. Cascades to all analysis records.

---

## Phase 2 Endpoints (Implemented — Milestone 5)

Deterministic analysis over a profiled dataset.  Submission and history are
nested under the dataset; a single analysis is addressed by its own id.

| Method | Path | Success |
|---|---|---|
| POST | `/api/v1/datasets/{dataset_id}/analyses` | 201 `AnalysisRecordResponse` |
| GET | `/api/v1/datasets/{dataset_id}/analyses` | 200 `AnalysisListResponse` |
| GET | `/api/v1/analyses/{analysis_id}` | 200 `AnalysisRecordResponse` |
| DELETE | `/api/v1/analyses/{analysis_id}` | 200 `AnalysisDeleteResponse` |

Path ids are UUIDs; a malformed id returns 422.  Analyses run synchronously
within the request (no background jobs).  There is no authentication yet:
any client that can reach the API can read and delete any analysis.

### POST /api/v1/datasets/{dataset_id}/analyses

Validate, execute and persist one analysis.  The body is a discriminated
object on `operation`:

```json
{ "operation": "describe" }

{ "operation": "describe", "columns": ["age", "salary"] }

{ "operation": "filter",
  "conditions": [
    { "column": "age", "operator": "gte", "value": 18 },
    { "column": "active", "operator": "eq", "value": true } ] }

{ "operation": "sort", "columns": [ { "column": "salary", "direction": "desc" } ] }

{ "operation": "aggregate",
  "group_by": ["region"],
  "aggregations": [
    { "function": "SUM", "column": "revenue", "alias": "total_revenue" },
    { "function": "COUNT", "column": "id", "alias": "num_records" } ] }

{ "operation": "correlate", "columns": ["age", "salary", "tenure"], "method": "pearson" }
```

Filter operators: `eq neq gt lt gte lte contains is_null is_not_null` (AND
semantics).  Aggregation functions: `SUM AVG COUNT MIN MAX MEDIAN STDDEV
DISTINCT_COUNT` (`SUM AVG MEDIAN STDDEV` need numeric columns).

**Request size limits** (exceeding → 422, before any dataset work):
filter conditions ≤ 20; sort columns ≤ 10; group-by columns ≤ 5;
aggregations ≤ 20; describe/correlate `columns` ≤ 200; column names and
aliases ≤ 255 characters; string filter values ≤ 1 000 characters.
Configured limits (`MAX_*` settings) may be lower; exceeding those → 400.

**Response 201** — headers `Location: /api/v1/analyses/{record_id}`:

```json
{
  "record_id": "8c1e…", "dataset_id": "3f2a…", "operation": "aggregate",
  "parameters": { "operation": "aggregate", "group_by": ["region"],
                  "aggregations": [ { "function": "SUM", "column": "revenue", "alias": "total" } ] },
  "status": "completed",
  "result": {
    "operation": "aggregate",
    "columns": ["region", "total"],
    "rows": [["East", 40.25], ["North", 40.5], ["South", 20.0]],
    "row_count": 3,
    "truncated": false,
    "truncation_reason": null,
    "result_limit": 10000,
    "execution_ms": 12.4
  },
  "error_message": null,
  "created_at": "2026-12-05T10:00:00.123456Z",
  "updated_at": "2026-12-05T10:00:00.14Z",
  "completed_at": "2026-12-05T10:00:00.139Z"
}
```

`parameters` is the validated request with defaults filled in.

All analysis timestamps (`created_at`, `updated_at`, `completed_at`, here and in
the list summaries) are serialised in UTC with a `Z` suffix — the same instant
as stored, independent of the database session time zone.  `completed_at` is
`null` until the analysis completes.

**`AnalysisResult`** (same shape for every operation):

| Field | Meaning |
|---|---|
| `operation` | The operation that produced it |
| `columns` | Output column names |
| `rows` | Positional rows aligned with `columns`; cells are string, number, boolean or null (datetimes as ISO 8601 text) |
| `row_count` | `len(rows)` |
| `truncated` / `truncation_reason` | `true` with `"row_limit"` or `"byte_limit"` when rows were cut; otherwise `false` / `null` |
| `result_limit` | Row limit for filter/sort/aggregate; `null` for describe/correlate |
| `execution_ms` | Engine time in milliseconds |

Shapes: filter/sort → the dataset's columns; aggregate → group-by columns
then aliases (default alias `<function>_<column>`), ordered by the group
columns; describe → `["column","count","mean","median","std","min","max","q1","q3"]`,
one row per numeric column; correlate → `["column", c1, c2, …]`, a full
Pearson matrix.  A **truncated** result is still `status: "completed"`; the
rows are a prefix of the full result, and the whole serialized result stays
within `MAX_ANALYSIS_RESULT_BYTES`.

**Errors** — body `{"detail": "<message>"}`.  Messages never contain SQL,
file paths, stack traces or cell values.

| Status | When | Record created? |
|---|---|---|
| 422 | Body/path invalid (schema, unknown `operation`, size limits) | No |
| 404 | Dataset does not exist | No |
| 400 | Dataset not ready (not `PROFILED`, or sheet not selected) | No |
| 422 | Stored profile invalid; file type not analysable | No |
| 400 | Unknown column; function/operator incompatible with column type; value of the wrong type; missing value; invalid/duplicate alias; configured limit exceeded | No |
| 503 | Concurrency limit reached — header `Retry-After: 5` | No |
| 404 | Dataset's stored file missing or unreadable | Yes — `failed` |
| 422 | File unparseable, no longer matches its profile, or contains ±Infinity | Yes — `failed` |
| 504 | Query exceeded `ANALYSIS_QUERY_TIMEOUT_SECONDS` | Yes — `failed` |
| 500 | DuckDB execution failure (incl. numeric overflow) | Yes — `failed` |
| 500 | Unexpected error, or the result could not be saved (generic message) | Yes — `failed`* |
| 409 | The record or its dataset was deleted while the analysis ran | Deleted |

When a record exists, the error response carries
`X-Analysis-Record-Id: <uuid>` so the failed record can be fetched.
\*If the database is unavailable even for recording the failure, the
record can remain `running` (logged with its id).  CORS exposes `Location`,
`Retry-After` and `X-Analysis-Record-Id` to browser clients.

### GET /api/v1/datasets/{dataset_id}/analyses

Paginated history, newest first (`created_at DESC`, then `id DESC`).
Query: `limit` 1–200 (default 50), `offset` ≥ 0 (default 0); invalid → 422.
Unknown dataset → 404.  Entries omit `result` and `parameters`.

```json
{
  "dataset_id": "3f2a…", "total": 37, "limit": 50, "offset": 0,
  "records": [
    { "record_id": "8c1e…", "operation": "aggregate", "status": "completed",
      "error_message": null,
      "created_at": "2026-12-05T10:00:00.123456Z",
      "completed_at": "2026-12-05T10:00:00.139Z" }
  ]
}
```

### GET /api/v1/analyses/{analysis_id}

The full `AnalysisRecordResponse` (as returned by POST).  `running` and
`failed` records have `result: null`; failed records carry `error_message`.
Unknown id → 404 `{"detail": "Analysis <id> not found."}`.

### DELETE /api/v1/analyses/{analysis_id}

Deletes one record; the dataset and other records are untouched.

**Response 200:** `{ "message": "Analysis record deleted.", "record_id": "..." }`
Unknown id → 404.  Deleting a dataset (`DELETE /api/v1/datasets/{id}`)
deletes all of its analysis records (database `ON DELETE CASCADE`).

---

## Phase 3 Endpoints

Conversational analysis (LLM-backed). Only `GET /assistant/status` (M2) is
implemented; the conversation endpoints are planned. They replace the earlier
`/sessions` proposal. The full design, including
request and response shapes and error semantics, is in
[phases/PHASE_03.md §12](phases/PHASE_03.md#12-api-design-planned-implemented-in-m2-m3-and-m5).
This section is updated with the final contracts as each milestone lands.

| Method | Path | Purpose | Milestone |
|---|---|---|---|
| GET | `/api/v1/assistant/status` | **Implemented (M2).** Whether the assistant is configured (see below) | M2 |
| POST | `/api/v1/datasets/{dataset_id}/conversations` | Create a conversation for a profiled dataset | M3 |
| GET | `/api/v1/datasets/{dataset_id}/conversations` | List a dataset's conversations | M3 |
| GET | `/api/v1/conversations/{conversation_id}` | Conversation state, including the active turn | M3 |
| DELETE | `/api/v1/conversations/{conversation_id}` | Delete a conversation and its assistant analyses | M3 |
| GET | `/api/v1/conversations/{conversation_id}/messages` | Message history | M3 |
| POST | `/api/v1/conversations/{conversation_id}/messages` | Send a message; runs one synchronous turn (`client_message_id` for idempotency) | M5 |
| POST | `/api/v1/conversations/{conversation_id}/clarifications/{clarification_id}/answers` | Answer clarification questions | M5 |
| GET | `/api/v1/conversations/{conversation_id}/turns/{turn_id}` | Turn status, progress and plan (polled while a turn runs) | M5 |
| POST | `/api/v1/conversations/{conversation_id}/turns/{turn_id}/cancel` | Cancel a turn before execution or between steps (idempotent) | M5 |
| GET | `/api/v1/conversations/{conversation_id}/plans` | Plans with step status and analysis record ids | M5 |
| GET | `/api/v1/plans/{plan_id}` | One plan with its tool invocations | M5 |

### GET /api/v1/assistant/status (M2)

Reports whether the LLM provider is configured. It never contacts the
provider and never returns secrets.

```json
// 200
{
  "enabled": true,
  "status": "ready",
  "provider": "groq",
  "model": "<GROQ_MODEL>",
  "structured_mode": "auto",
  "detail": null
}
```

| Field | Meaning |
|---|---|
| `enabled` | `true` only when `status` is `ready` |
| `status` | `disabled` (`LLM_PROVIDER=disabled`, the default) · `ready` · `misconfigured` |
| `provider` | `groq`, or the unsupported value configured; `null` when disabled |
| `model` | The configured `GROQ_MODEL`; `null` when disabled or unset |
| `structured_mode` | `auto`, `json_schema` or `json_object`; shows `json_object` once this process has fallen back from `json_schema` |
| `detail` | When `misconfigured`, a safe explanation naming the missing settings (e.g. `"GROQ_API_KEY is not set."`); otherwise `null` |

Always 200. When the assistant is not `ready`, only submitting a message or
clarification answers (M5) returns 503. The other conversation endpoints do not
need the provider and keep working.

**Planned changes to existing endpoints:**

- **M3:** analysis responses gain `origin` (`manual` | `assistant`) and
  `conversation_id` (additive).
- **M4:** `aggregate`, `describe` and `correlate` requests accept optional
  `filters`, and `aggregate` accepts `time_bucket` (`month` | `quarter`) for a
  datetime group-by column (additive).

Assistant results are read through the existing `GET /api/v1/analyses/{analysis_id}`.
