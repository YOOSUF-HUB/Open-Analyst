# Database Design

## Current State

PostgreSQL 16 running via Docker Compose.
Backend connects via SQLAlchemy (psycopg2).
Alembic manages all schema changes.

**Connection:** Configured via environment variables:
```
POSTGRES_HOST, POSTGRES_PORT, POSTGRES_DB, POSTGRES_USER, POSTGRES_PASSWORD
```

An explicit `DATABASE_URL` environment variable overrides all individual settings.

**Connection pool:** one SQLAlchemy engine and session factory per backend
process (decision Q10), created on first use and disposed at shutdown:

| Variable | Default | Meaning |
|---|---|---|
| `DB_POOL_SIZE` | 5 | Connections kept open |
| `DB_MAX_OVERFLOW` | 10 | Extra connections under load |
| `DB_POOL_TIMEOUT_SECONDS` | 5 | Wait for a free connection; then `503` with `Retry-After` |

---

## Migration Strategy

All schema changes are tracked as Alembic migration files.

```bash
# Generate migration from model changes
alembic revision --autogenerate -m "describe the change"

# Apply all pending migrations
alembic upgrade head

# Roll back one step
alembic downgrade -1
```

Migration files live in `apps/backend/alembic/versions/`.
They are committed to version control and applied in order.

Apply migrations **before** running new code: the code expects the new
columns, while old code works on the new schema. With Docker Compose:
`docker compose exec backend alembic upgrade head`.

Downgrading `d5e6f7a8b9c0` is refused while conversations or assistant analysis
records exist (see Phase 3 below).

---

## Phase 1 — Implemented

### datasets

Stores metadata about every uploaded file and its profiling result.

| Column | Type | Notes |
|---|---|---|
| id | UUID | Primary key, auto-generated |
| original_filename | VARCHAR(255) | User-supplied filename |
| storage_filename | VARCHAR(255) | UUID-prefixed filename on disk (unique) |
| file_type | VARCHAR(10) | `csv` or `xlsx` |
| file_size | INTEGER | Bytes |
| storage_path | VARCHAR(512) | Key within the storage backend |
| selected_sheet | VARCHAR(255) | Active sheet for Excel files (nullable) |
| sheet_names | JSONB | All sheet names for Excel files (nullable) |
| row_count | INTEGER | Set after profiling (nullable) |
| column_count | INTEGER | Set after profiling (nullable) |
| status | VARCHAR(30) | `UPLOADED` / `NEEDS_SHEET_SELECTION` / `PROFILED` / `FAILED` |
| profile_summary | JSONB | Full `ProfileSummary` model dump (nullable) |
| error_message | TEXT | Set on failure (nullable) |
| created_at | TIMESTAMP WITH TIME ZONE | Set by DB default |
| updated_at | TIMESTAMP WITH TIME ZONE | Set by DB default; updated on every change |

**Migration:** `a100747e3090_add_datasets_table.py`

---

## Phase 2 — Implemented (Milestone 1 schema, Milestone 5 usage)

### analysis_records

Persists every deterministic analysis request and its result.
One dataset may have many analysis records.

| Column | Type | Notes |
|---|---|---|
| id | UUID | Primary key, auto-generated |
| dataset_id | UUID | Foreign key → datasets.id ON DELETE CASCADE, indexed |
| operation | VARCHAR(30) | `filter` / `sort` / `aggregate` / `describe` / `correlate` |
| parameters | JSONB | Full validated request, defaults filled in (`model_dump(mode="json")`) |
| result | JSONB | `AnalysisResult` payload; set only when `completed`, otherwise NULL |
| status | VARCHAR(20) | `pending` / `running` / `completed` / `failed` |
| error_message | TEXT | User-safe message, set only when `failed` (nullable) |
| created_at | TIMESTAMP WITH TIME ZONE | Set by the application at insert (microsecond precision; DB default as fallback) |
| completed_at | TIMESTAMP WITH TIME ZONE | Set when status → `completed`; NULL for failed records (use `updated_at`) |
| updated_at | TIMESTAMP WITH TIME ZONE | Set by DB default; updated on every change |

The timestamp columns use the ORM type `UTCDateTime` (`app/models/types.py`).
It emits the same DDL as `DateTime(timezone=True)` (`timestamptz`), so the
schema is unchanged; Python always receives timezone-aware UTC values,
whatever the session `TimeZone` setting.

**Cascade:** Deleting a dataset deletes all associated analysis records.
The cascade is enforced by the database FK only — there is no ORM
relationship, so no application-side cleanup logic exists or is needed.
(Verified on PostgreSQL 16 in `tests/postgres`; SQLite tests enable
`PRAGMA foreign_keys=ON` for the same behaviour.)

**Status lifecycle (Milestone 5):**

```
(insert) ─► running ─┬─► completed   result + completed_at set
                     └─► failed      error_message set, result NULL
```

- Records are inserted directly as `running` (execution is synchronous);
  `pending` is reserved for future background execution.  Allowed
  transitions are enforced in `app/services/analysis/records.py`;
  `completed` and `failed` are terminal.
- Requests rejected by validation, readiness checks or the concurrency
  limit create **no** record.
- The `running` insert and the final update are separate short
  transactions; none is open while DuckDB executes.  The result, status
  and `completed_at` are written in one commit (never partially).
- **Known limitation:** a process crash during execution — or a database
  outage that prevents recording the failure — leaves a record `running`.
  There is no automatic reconciliation yet; such records can be identified
  with `status = 'running'` and an old `created_at`.

**Ordering:** history is listed by `created_at DESC, id DESC`, served by
`ix_analysis_records_dataset_id` for the dataset filter.

**Size:** each `result` is bounded by `MAX_ANALYSIS_RESULT_BYTES` (default
5 MB of serialized JSON).  There is no retention policy; history grows until
records or datasets are deleted.

**Migration:** `c3d4e5f60781_add_analysis_records_table.py`

---

## Phase 3 — Schema implemented (M3.2)

Models: `app/models/conversation.py` and `app/models/llm_usage.py`. The full
specification is [PHASE_03_M3_1_DESIGN.md](PHASE_03_M3_1_DESIGN.md); the
reasoning is in
[PHASE_03_ARCHITECTURE_DECISIONS.md](PHASE_03_ARCHITECTURE_DECISIONS.md). The
services (M3.3) and the conversation API (M3.4) needed no schema change.

**Who writes what:**

| Tables | Written by |
|---|---|
| `conversations`, `conversation_turns`, `conversation_messages`, `analysis_plans`, `tool_invocations`, `llm_calls` | `app/services/conversation` only |
| `analysis_records` | `app/services/analysis/records.py`; for assistant analyses together with `app/services/conversation/plans.py` |
| `llm_usage_daily` | `app/services/llm/ledger.py` only |

**Lock order** for every transaction that changes more than one of the
conversation tables: dataset → conversation → turn → analysis records → plan →
invocations. Lock modes and reasons are in the M3.1 design §6.5.

**Migration:** `d5e6f7a8b9c0_add_conversation_tables.py`

| Table | Purpose | Key constraints |
|---|---|---|
| `conversations` | One conversation per dataset thread; working state (pending clarification) | FK → `datasets` ON DELETE CASCADE; exactly one owner: CHECK `(owner_guest_id IS NULL) <> (owner_user_id IS NULL)` |
| `conversation_turns` | One row per user message or clarification answer; status `pending` · `running` · `completed` · `failed` · `cancelled`; lease, cancel flag, progress | Unique `(conversation_id, client_message_id)`; partial unique `(conversation_id) WHERE status IN ('pending','running')` |
| `conversation_messages` | Ordered user/assistant messages with structured payloads (clarifications, plans, verified findings with provenance) | Unique `(conversation_id, seq)`; composite FK `(turn_id, conversation_id)` → turn CASCADE; size CHECKs on content and payload |
| `analysis_plans` | The validated plan of a turn | One per turn; composite FK → turn CASCADE; unique `(id, conversation_id)` |
| `tool_invocations` | One row per plan step; results are referenced, not copied | `conversation_id` NOT NULL; FK `(plan_id, conversation_id)` → `analysis_plans` CASCADE; FK `(analysis_record_id, conversation_id)` → `analysis_records` ON DELETE SET NULL `(analysis_record_id)`; `analysis_record_id` unique |
| `llm_calls` | LLM call metadata: purpose, model, tokens, latency, status, context manifest — **no prompt or response content** | Composite FK → turn CASCADE |
| `llm_usage_daily` | Daily usage per scope: actual, retained and reserved tokens, logical calls, HTTP requests | PK `(usage_date, scope, scope_id)`, never NULL. No foreign keys, so deleting conversations or datasets does not change it |

Additive change to **`analysis_records`**:

| Column | Type | Notes |
|---|---|---|
| origin | VARCHAR(20) NOT NULL, default `manual` | `manual` · `assistant`; existing rows become `manual` |
| conversation_id | UUID NULL | Set only for assistant analyses. FK `(conversation_id, dataset_id)` → `conversations (id, dataset_id)` ON DELETE CASCADE; CHECK `(origin = 'assistant') = (conversation_id IS NOT NULL)`; unique `(id, conversation_id)` |

**Provenance integrity:** an invocation, its plan and its analysis
record always share one conversation and one dataset. PostgreSQL enforces this.
SQLite (tests only) links an invocation to its record by `analysis_record_id`
alone, because it cannot set one column of a composite key to NULL. See the
M3.1 design §3.9.

**Deletion behaviour:**

- Deleting a conversation deletes its turns, messages, plans, invocations,
  LLM-call rows and its assistant analysis records. Manual analysis records
  are untouched.
- Deleting a dataset deletes its conversations and all its analysis records.
- Deleting one assistant analysis record sets only the invocation's
  `analysis_record_id` to NULL; the invocation and its conversation stay.

**Downgrade behaviour:** the migration refuses to downgrade while any
conversation or assistant analysis record exists, and deletes nothing. The
operator must back up first and then remove or convert that data by hand.
Converting assistant records to manual ones starts with clearing
`tool_invocations.analysis_record_id`; the foreign key rejects it otherwise.
Without such data it downgrades normally and keeps all manual records. See the
M3.1 design §9.1.

**Message contents:** messages hold bounded text and payloads only, never
datasets, previews or full results (M3.1 design §4.4–4.5).

**Ownership:** every conversation has exactly one owner. Until Phase 7 that is
one fixed local guest, which is acceptable only because the application is
private. `datasets` has no owner columns yet. Dataset ownership, guest
sessions and guest-to-account claiming are Phase 7.

---

## Data Persistence

PostgreSQL data is persisted via a Docker named volume (`postgres_data`).
Data survives container restarts and rebuilds.

To reset the database (destroy all data):
```bash
docker compose down -v
```
