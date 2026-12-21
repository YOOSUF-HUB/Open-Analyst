# API Specification

## Conventions

- **Base URL:** `/api/v1`
- **Content-Type:** `application/json`
- **Timestamps:** ISO 8601 in UTC. Analysis and conversation responses use a
  `Z` suffix (`2024-01-01T12:00:00Z`); the health endpoints write `+00:00`.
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

Delete a dataset and its stored file. Cascades to all its analysis records and
all its conversations (with their turns, messages, plans and audit rows).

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
object on `operation`.  Unsupported fields are ignored by the existing request
models, at the top level and in nested objects (conditions, sort columns,
aggregations, `time_bucket`): they are not rejected, have no effect and are
not stored in `parameters`.  Clients should not rely on this; send only the
documented fields.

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
An aggregation's output name — its `alias`, or the default
`<function>_<column>` — must not equal any `group_by` column, compared
ignoring ASCII letter case as DuckDB does (`"REGION"` collides with
`region`) → 400.  Such a name would make results sort by the aggregate
instead of the group.  Aliases are compared with each other exactly.

**Optional `filters` and `time_bucket`** (Phase 3 M4.1, additive):

```json
{ "operation": "describe", "columns": ["revenue"],
  "filters": [ { "column": "region", "operator": "eq", "value": "North" } ] }

{ "operation": "correlate", "columns": ["revenue", "units"],
  "filters": [ { "column": "order_date", "operator": "gte", "value": "2024-01-01" } ] }

{ "operation": "aggregate",
  "group_by": ["region", "order_date"],
  "aggregations": [ { "function": "SUM", "column": "revenue" } ],
  "filters": [ { "column": "units", "operator": "gte", "value": 2 } ],
  "time_bucket": { "column": "order_date", "unit": "quarter" } }
```

- `filters` (aggregate, describe, correlate): a list of the same condition
  objects as `filter.conditions`, combined with AND, applied before grouping
  or statistics.  Same operators, type checks, value rules and limits (1–20
  conditions; `MAX_FILTER_CONDITIONS` may be lower → 400).  Omit it or send
  `null` for no filtering; an empty list is rejected (422).  For correlate,
  the matrix diagonal is computed from the same filtered rows.
- `time_bucket` (aggregate only): `{ "column": <name>, "unit": "month" | "quarter" }`
  groups a datetime column by calendar month or quarter.  The column must
  exist, have logical type `datetime` and also appear in `group_by`.  Its
  output column is named `<column>_<unit>` (e.g. `order_date_quarter`) and
  holds the ISO date of the bucket start — `2024-04-01` for both April 2024
  and Q2 2024.  Rows are ordered chronologically by bucket within the
  `group_by` order; rows with a null date form one null bucket, ordered last.
  The output name must not equal an aggregation alias (explicit or default)
  or another `group_by` column, ignoring ASCII case (→ 400).  An unknown `unit` → 422; an unknown,
  non-datetime or ungrouped bucket column → 400.  `time_bucket` is not used by
  describe or correlate (sent there, it is ignored like any other
  unsupported field).
- Zero matching rows: grouped aggregates return no rows; an ungrouped
  aggregate returns one row (`COUNT` 0, other functions `null`); describe
  returns `count` 0 and `null` statistics; correlate returns a `null` matrix
  (also when one row matches).

**Request size limits** (exceeding → 422, before any dataset work):
filter conditions ≤ 20; sort columns ≤ 10; group-by columns ≤ 5;
aggregations ≤ 20; describe/correlate `columns` ≤ 200; column names and
aliases ≤ 255 characters; string filter values ≤ 1 000 characters.
Configured limits (`MAX_*` settings) may be lower; exceeding those → 400.

**Response 201** — headers `Location: /api/v1/analyses/{record_id}`:

```json
{
  "record_id": "8c1e…", "dataset_id": "3f2a…",
  "origin": "manual", "conversation_id": null, "operation": "aggregate",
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

`parameters` is the validated request with defaults filled in.  The optional
M4.1 fields (`filters`, `time_bucket`) appear only when set; requests without
them are stored and returned exactly as before.

`origin` is `manual` for analyses submitted through this endpoint and
`assistant` for analyses run by the conversational assistant; `conversation_id`
is the assistant conversation that ran it, and `null` exactly when `origin` is
`manual` (both added in Phase 3 M3.4, in the detail and list responses).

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
columns (a bucketed column is output as `<column>_<unit>`, see above);
describe → `["column","count","mean","median","std","min","max","q1","q3"]`,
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
| 400 | Unknown column; function/operator incompatible with column type; value of the wrong type; missing value; invalid/duplicate alias; invalid time bucket column or output-name collision; configured limit exceeded | No |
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
    { "record_id": "8c1e…", "origin": "manual", "conversation_id": null,
      "operation": "aggregate", "status": "completed",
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

Conversational analysis (LLM-backed). The assistant status (M2) and the
conversation endpoints (M3.4) are implemented; sending messages, turns and
plans arrive with the turn runner in M5. The full design is in
[phases/PHASE_03.md §12](phases/PHASE_03.md#12-api-design-planned-implemented-in-m2-m3-and-m5).

| Method | Path | Purpose | Milestone |
|---|---|---|---|
| GET | `/api/v1/assistant/status` | **Implemented.** Whether the assistant is configured | M2 |
| POST | `/api/v1/datasets/{dataset_id}/conversations` | **Implemented.** Create a conversation for a profiled dataset | M3.4 |
| GET | `/api/v1/datasets/{dataset_id}/conversations` | **Implemented.** List a dataset's conversations | M3.4 |
| GET | `/api/v1/conversations/{conversation_id}` | **Implemented.** One conversation, including the active turn | M3.4 |
| DELETE | `/api/v1/conversations/{conversation_id}` | **Implemented.** Delete a conversation and its assistant analyses | M3.4 |
| GET | `/api/v1/conversations/{conversation_id}/messages` | **Implemented.** Message history | M3.4 |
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
clarification answers (M5) returns 503. The conversation endpoints below do not
need the provider and keep working.

### Conversation endpoints (M3.4)

Common rules:

- **No provider needed.** All five work with `LLM_PROVIDER=disabled` or a
  misconfigured provider. They never create a provider, call an LLM or write
  token usage.
- **Ownership.** Until Phase 7 every request acts for one fixed local guest
  (the application is private). Ownership is still checked on every request:
  a conversation that does not exist and one that belongs to another owner
  return the same `404 {"detail": "Conversation <id> not found."}`, and other
  owners' conversations are never listed or counted. Dataset access is checked
  separately.
- Path ids are UUIDs; a malformed id returns 422. Invalid `limit`, `offset` or
  `after_seq` values return 422.
- Timestamps are UTC with a `Z` suffix.
- Responses never contain the conversation's internal state, turn leases,
  owner ids, request fingerprints or client message ids, or the provider and
  model.
- Any of them can return `503` with `Retry-After: 5` when no database
  connection is free.

**`ConversationResponse`**

```json
{
  "conversation_id": "5b0e…", "dataset_id": "3f2a…",
  "title": "What drives revenue?",
  "status": "processing",
  "created_at": "2026-12-21T09:00:00.123456Z",
  "updated_at": "2026-12-21T09:01:00.5Z",
  "last_message_at": "2026-12-21T09:01:00.5Z",
  "message_count": 3,
  "active_turn": {
    "turn_id": "9a41…", "turn_no": 2, "status": "running",
    "cancel_requested": false, "steps_total": 2, "steps_completed": 1,
    "created_at": "2026-12-21T09:01:00.5Z", "started_at": "2026-12-21T09:01:00.5Z"
  }
}
```

| Field | Meaning |
|---|---|
| `title` | The first user message, shortened to 200 characters; `null` until then. It cannot be set |
| `status` | `idle` · `awaiting_clarification` · `processing` (a turn is active) |
| `message_count` | Number of messages, which is also the highest `seq` |
| `active_turn` | The turn being processed (`pending` or `running`), or `null` |

The list returns `ConversationSummaryResponse` entries: the same fields without
`message_count` and `active_turn`.

#### POST /api/v1/datasets/{dataset_id}/conversations

Creates an empty conversation. No request body is read. Not idempotent: each
call creates a new conversation.

**Response 201:** `ConversationResponse` (`status: "idle"`, `message_count: 0`,
`active_turn: null`), header `Location: /api/v1/conversations/{conversation_id}`.

| Status | When |
|---|---|
| 404 | Dataset does not exist (`Dataset <id> not found.`) |
| 400 | Dataset not ready (not profiled, or a sheet still has to be selected) |
| 422 | Dataset's stored profile invalid, or file type not analysable; malformed id |

#### GET /api/v1/datasets/{dataset_id}/conversations

Query: `limit` 1–200 (default 50), `offset` ≥ 0 (default 0). Newest first
(`created_at DESC`, then id). This read never changes anything: a turn whose
process died is shown as no longer processing.

```json
{ "dataset_id": "3f2a…", "total": 4, "limit": 50, "offset": 0,
  "conversations": [ { "conversation_id": "5b0e…", "dataset_id": "3f2a…",
      "title": "What drives revenue?", "status": "idle",
      "created_at": "…Z", "updated_at": "…Z", "last_message_at": "…Z" } ] }
```

Unknown dataset → 404.

#### GET /api/v1/conversations/{conversation_id}

**Response 200:** `ConversationResponse`. If the active turn's lease has
expired (its process died), the turn is first ended as `failed`
(`interrupted`), or `cancelled` if cancellation had been requested, its open
work is closed and a notice message is added; the response then shows the
conversation as usable again. Unknown or another owner's conversation → 404.

#### DELETE /api/v1/conversations/{conversation_id}

Deletes the conversation with its turns, messages, plans, tool invocations,
LLM call audit rows and **assistant** analysis records. Manual analysis records
and the daily token usage are kept.

**Response 200:** `{ "message": "Conversation deleted.", "conversation_id": "…" }`

| Status | When |
|---|---|
| 404 | Unknown or another owner's conversation (also when deleted already) |
| 409 | A turn is still running. Body: `{"detail": "Another request is still being processed in this conversation.", "turn_id": "<uuid>"}`. A turn whose lease has expired does not block deletion |

#### GET /api/v1/conversations/{conversation_id}/messages

Query: `after_seq` 0–2147483647 (default 0), `limit` 1–200 (default 50).
Returns messages with `seq > after_seq` in ascending `seq` order. `seq` runs
1, 2, 3, … without gaps, so paging with `next_after_seq` never skips or repeats
a message, even while new messages are added.

```json
{ "conversation_id": "5b0e…",
  "messages": [
    { "message_id": "…", "turn_id": "9a41…", "seq": 1, "role": "user",
      "kind": "text", "content": "What drives revenue?", "payload": null,
      "created_at": "…Z" },
    { "message_id": "…", "turn_id": "9a41…", "seq": 2, "role": "assistant",
      "kind": "notice", "content": "This request was interrupted before it finished. Please send it again.",
      "payload": { "code": "interrupted" }, "created_at": "…Z" } ],
  "has_more": false,
  "next_after_seq": 2 }
```

| Field | Meaning |
|---|---|
| `role` | `user` · `assistant` |
| `kind` | `text` · `clarification_request` · `clarification_answer` · `plan` · `findings` · `notice` · `error` |
| `payload` | Structured part used to redraw the message, or `null`. Its shape per kind is defined with the turn runner (M5) |
| `has_more` | More messages follow this page |
| `next_after_seq` | The last `seq` on this page, to pass as `after_seq`; `null` for an empty page |

Unknown or another owner's conversation → 404.

**Changes to existing endpoints:**

- **M3.4 (implemented):** analysis detail and list responses include `origin`
  and `conversation_id` (additive; see Phase 2 above).
- **M4.1 (implemented):** `aggregate`, `describe` and `correlate` requests
  accept optional `filters`, and `aggregate` accepts `time_bucket` (`month` |
  `quarter`) for a datetime group-by column (additive; see Phase 2 above).
  The rest of M4 is not implemented yet.

Assistant results are read through the existing `GET /api/v1/analyses/{analysis_id}`.
Until Phase 7 the analysis endpoints show assistant records without a
conversation ownership check (the application is private).
