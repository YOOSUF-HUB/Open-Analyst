# Architecture

## Overview

Open Analyst is a monorepo containing a React frontend and a FastAPI backend,
communicating over HTTP. PostgreSQL provides persistent storage.

```
┌─────────────────────┐         ┌─────────────────────┐
│   Browser           │  HTTP   │   FastAPI Backend   │
│   React + Vite      │◄───────►│   Python 3.11+      │
│   Port 5173         │         │   Port 8000         │
└─────────────────────┘         └──────────┬──────────┘
                                           │ SQLAlchemy
                                ┌──────────▼──────────┐
                                │   PostgreSQL 16      │
                                │   Port 5432          │
                                └─────────────────────┘
```

---

## Frontend Architecture

**Technology:** React 18, TypeScript (strict), Vite, Tailwind CSS v3, shadcn/ui

**Directory structure:**
```
apps/frontend/src/
├── components/       # Reusable UI components (dataset profile views)
│   ├── analysis/     # Analysis panel (Phase 2, M6): workspace, history,
│   │   │             #   result view/table, charts, operation selector
│   │   └── forms/    # One form per operation + drafts.ts (draft → request)
│   └── ui/           # shadcn/ui primitives (Badge)
├── lib/
│   ├── utils.ts      # cn() helper for class composition
│   └── analysis.ts   # Pure analysis helpers (rules, formatting, errors, chart options)
├── pages/            # Page-level components (DataExplorer)
├── services/         # API client (api.ts — the only place that calls fetch)
├── types/            # API contract types (dataset.ts, analysis.ts)
└── test/             # Vitest tests
```

**Key decisions:**
- Path alias `@/` resolves to `src/` for clean imports.
- TypeScript strict mode — no implicit `any`.
- Tailwind CSS CSS variables for theming (dark mode compatible).
- API base URL read from `VITE_API_BASE_URL` environment variable.
- Apache ECharts (`echarts-for-react`) for charts: profile charts (Phase 1) and
  analysis charts (Phase 2).
- No router and no global state library: the Data Explorer is a single page
  driven by a typed state union, with component-local state.

### Analysis panel (Phase 2, M6) — decisions

- **Placement:** a **Profile / Analysis** tab bar in the Data Explorer's ready
  view.  There is no dataset list endpoint, so a dataset (and its analysis
  history) is reachable only in the session that uploaded it; a page reload
  returns to the upload screen (accepted for Phase 2).
- **Backend is the authority.** The frontend never computes analytical values;
  it builds typed requests, displays the backend's results unchanged (formatting
  only) and maps them onto ECharts options.  Operator-by-type and
  function-by-type maps are mirrored from `query_builder.py` only to filter form
  choices; `src/test/analysisBackendSync.test.ts` fails if they drift.  Lower
  configured limits are not exposed by the API and surface as backend 400s.
- **Synchronous submit, no polling.** `POST` returns the finished record (or
  an error), so there is no polling; `running` records in the history are
  labelled and refreshed manually.
- **State:** `AnalysisWorkspace` owns the operation, one draft per operation,
  submit state, the selected record and a history `refreshKey`;
  `AnalysisHistory` owns its paging.  Only the latest submit/selection updates
  the result panel (request counter); stale history responses are ignored.
- **Errors:** `ApiError` carries `status`, a readable message (FastAPI 422
  lists formatted), `retryAfterSeconds` (503) and `analysisRecordId`
  (`X-Analysis-Record-Id`); network failures are status 0.
  `describeAnalysisError(error, context)` turns these into UI messages and
  actions (e.g. Run disabled for `Retry-After` seconds; a failed record opened).
- **Charts:** correlation heatmap (2–30 columns) above the matrix table;
  aggregate bar chart only for exactly one group-by column and ≤ 50 groups;
  describe is a table only.  Result tables page 100 rows at a time over the
  rows returned (≤ 10,000).

**Future additions:**
- React Router and a dataset list (needs a backend `GET /datasets`) so a
  dataset and its history survive a reload.
- Global state / data-fetching library if cross-page state appears (TBD).

---

## Backend Architecture

**Technology:** Python 3.11+, FastAPI, Pydantic v2, SQLAlchemy 2.x, Alembic

**Directory structure:**
```
apps/backend/app/
├── main.py           # App factory, middleware, lifespan
├── config.py         # Pydantic settings (all env vars)
├── database.py       # Engine, session factory, Base, health check
├── logging_config.py # Structured stdout logging
├── exceptions.py     # Global handlers: 500, pool timeout (503), running turn (409)
├── api/
│   └── v1/
│       ├── router.py         # Aggregates all v1 routers
│       ├── dependencies.py   # get_owner: the request's OwnerContext (Phase 3 M3.4)
│       └── routes/
│           ├── health.py     # /api/v1/health, /api/v1/health/ready
│           ├── datasets.py   # Phase 1 upload, profile, preview, delete
│           ├── analyses.py   # Phase 2 analysis submit/list/get/delete
│           ├── assistant.py  # Phase 3 M2 assistant status
│           └── conversations.py  # Phase 3 M3.4 conversation create/list/get/delete, messages
├── models/           # SQLAlchemy ORM models (Dataset, AnalysisRecord) + types.py (UTCDateTime)
├── schemas/          # Pydantic request/response models
├── utils/            # Shared helpers (timestamps.to_utc)
└── services/
    ├── ingestion/    # CSV/XLSX readers and validators (Phase 1)
    ├── profiling/    # Dataset profiling (Phase 1)
    ├── storage/      # Local file storage (Phase 1)
    └── analysis/     # Phase 2: query_builder, dataset_loader, engine (DuckDB),
                      #          records (API orchestration + persistence)
```

**Key decisions:**
- Configuration via Pydantic `BaseSettings` — reads from environment variables and `.env`.
- API versioning via URL prefix `/api/v1`.
- CORS origins are configurable via environment variable (comma-separated).
- Database connection check on readiness endpoint (`/api/v1/health/ready`).
- Lifespan context manager replaces deprecated `on_event`.

### Analysis execution (Phase 2) — deviations and decisions

- **Synchronous handlers.** The analysis routes are plain `def`, so FastAPI
  runs them in its threadpool.  An analysis does blocking database, file and
  DuckDB work for up to `ANALYSIS_QUERY_TIMEOUT_SECONDS`; on the event loop
  that would stall every other request, including health checks.  Since Phase 3
  M3.2 the dataset and readiness handlers are plain `def` too: every handler
  that uses the database must be, because a blocking wait for a pooled
  connection on the event loop would stall the whole process.
- **Short transactions around execution.** A submit commits the `running`
  record, executes with *no* open transaction (the engine receives an
  immutable `DatasetSnapshot`, never a session-bound ORM object), then
  commits the outcome in a second short transaction.  Verified on PostgreSQL:
  no session is "idle in transaction" while DuckDB runs.
- **Concurrency cap.** A process-wide `threading.BoundedSemaphore`
  (`MAX_CONCURRENT_ANALYSES`, default 2) bounds simultaneous analyses, since
  each may use up to `ANALYSIS_DUCKDB_MEMORY_LIMIT`.  Excess requests get
  `503` + `Retry-After` and no record.  The cap is per process: N uvicorn
  workers allow N × the setting.
- **Layering.** Routes map exceptions to HTTP only; `services/analysis/records.py`
  owns transactions and status transitions; the M2–M4 builder, loader and
  engine are reused unchanged (two additive public helpers:
  `require_analysable`, `validate_analysis_request`).
- **No background jobs.** Analyses run within the request.  A process crash
  mid-analysis can leave a record `running`; startup reconciliation is
  deferred (see `docs/phases/PHASE_02.md`).
- **UTC timestamps.** Analysis responses always serialise timestamps in UTC,
  independent of the PostgreSQL session `TimeZone`.  The `UTCDateTime` column
  type (same `timestamptz` DDL — no schema change) converts values to UTC on
  read; `field_serializer`s on the response schemas normalise again with
  `app.utils.timestamps.to_utc`.  Naive datetimes are never assumed to be UTC:
  they raise, except from SQLite (tests only), which cannot store offsets and
  whose values are UTC by construction.  Phase 1 dataset responses are not
  yet covered.

**Future additions:**
- LangGraph workflow orchestration and the LLM provider layer (Phase 3 —
  see the AI Orchestration section below; not implemented).
- Dataset file storage on Cloudflare R2 (Phase 7; uploads use local storage today).
- Authentication middleware and guest sessions (Phase 7; the ownership model
  is designed in Phase 3 — see PHASE_03.md §5.3).

---

## Database Architecture

**Technology:** PostgreSQL 16, SQLAlchemy 2.x (ORM), Alembic (migrations)

**Current state:** `datasets` (Phase 1), `analysis_records` (Phase 2, FK →
`datasets` with `ON DELETE CASCADE`), and the Phase 3 conversation and LLM
usage tables (M3.2; written only by the M3.3 services below):
`conversations`, `conversation_turns`, `conversation_messages`,
`analysis_plans`, `tool_invocations`, `llm_calls`, `llm_usage_daily`, plus
`analysis_records.origin` and `conversation_id`. Composite foreign keys keep
each tool invocation, its plan and its analysis record in one conversation and
dataset; PostgreSQL is authoritative, SQLite only approximates this
([PHASE_03_M3_1_DESIGN.md](PHASE_03_M3_1_DESIGN.md) §3.9).
CI runs a dedicated PostgreSQL 16 job (`tests/postgres`) against the Alembic
migrations; the main suite uses in-memory SQLite.

**Conversation persistence (M3.3).** `app/services/conversation` is the only
code that writes the conversation tables. The services take a session and an
`OwnerContext`, use short transactions and return plain views. Since M3.4 the
conversation routes call them; the turn runner (M5) is the next caller. The
rules that keep them correct:

- **One lock order:** dataset → conversation → turn → analysis records → plan →
  invocations. Every multi-table transaction starts with `lock_conversation`.
- **No transaction stays open** during an LLM request or a DuckDB run.
- **Only a running turn can be written.** A runner whose turn was recovered or
  cancelled meanwhile gets `TurnNotActiveError`, and its result is discarded.
- **Assistant analyses** use `records.submit_analysis` with a `provenance`
  argument. The record and its tool invocation are created together and closed
  together. Without the argument, manual analyses work exactly as in Phase 2.
- **Ownership** is checked on every request with one fixed local guest until
  Phase 7. Runners identify their turn with a `TurnRef` instead.

**Migration approach:** Alembic autogenerate from SQLAlchemy models.
All schema changes must be tracked as versioned migration files. Review the
generated file: autogenerate misses CHECK constraints added to existing tables
and ignores `ddl_if`.

See [DATABASE_DESIGN.md](DATABASE_DESIGN.md) for detailed entity design.

---

## Communication

**Frontend → Backend:** HTTP REST over `VITE_API_BASE_URL` (default: `http://localhost:8000`).

**Backend → Database:** SQLAlchemy (psycopg2). Connection string built from
`POSTGRES_*` environment variables. `app/database.py` holds one engine, pool
and session factory per process (Q10): created on first use, so the app starts
without a database; shared by `get_db()` and the readiness check; disposed in
the lifespan. The pool allows `DB_POOL_SIZE` + `DB_MAX_OVERFLOW` (5 + 10)
connections. A request that waits longer than `DB_POOL_TIMEOUT_SECONDS` (5)
gets `503` with `Retry-After`.

**Inter-service (Docker):** Services communicate via Docker Compose service names
(e.g., backend connects to `postgres:5432`).

---

## AI Orchestration Architecture (Phase 3 — designed in M1; provider layer implemented in M2; database and persistence services in M3.2–M3.3; conversation API in M3.4; engine extensions in M4.1)

Full design: [phases/PHASE_03.md](phases/PHASE_03.md). Approved decisions
(Q1–Q20), alternatives and remaining open items:
[PHASE_03_ARCHITECTURE_DECISIONS.md](PHASE_03_ARCHITECTURE_DECISIONS.md).
Database and persistence design:
[PHASE_03_M3_1_DESIGN.md](PHASE_03_M3_1_DESIGN.md).
Implemented so far: the provider layer `app/services/llm` (M2: protocol,
environment credential resolver, Groq through one OpenAI-compatible adapter,
structured output with one repair, retries and timeouts, typed errors,
`FakeProvider`), `GET /api/v1/assistant/status`, and the persistence services
with the token budget stored in PostgreSQL (M3.3), and the conversation API
(M3.4: create, list, get and delete conversations, read their messages), and
the deterministic engine extensions (M4.1: optional `filters` and `time_bucket`).
The provider is disabled by default (`LLM_PROVIDER=disabled`) and nothing calls
it yet. Everything else in this section (dataset context, tools, sending
messages, the graph, verification) is not implemented.

**Conversation API (M3.4) — decisions and deviations:**

- **Provider-independent.** The five conversation endpoints never create a
  provider, call an LLM or write token usage, so they work while the provider
  is disabled or misconfigured (M3.1-D11). Tests block every provider and
  ledger constructor to prove it.
- **Owner as a dependency.** Handlers take the owner from
  `api/v1/dependencies.get_owner`, so Phase 7 changes only the resolver, and
  tests act as another owner by overriding it. Missing and inaccessible
  conversations return the same 404.
- **409 with the turn.** `TurnInProgressError` is mapped once, in
  `app/exceptions.py`, to `409 {"detail": ..., "turn_id": ...}`; `detail`
  stays a string as in every other error.
- **Deviation from the M3.1 plan:** the frontend types for the new analysis
  fields (`origin`, `conversation_id`) are not updated in M3.4. They move to
  the frontend conversation milestone (M6). The fields are additive, so the
  current frontend is unaffected.
- **Scope kept narrow:** sending messages, turn status, cancellation and plans
  stay in M5. Accepting a turn without the runner would leave it blocking the
  conversation until its lease expired.

**Engine extensions (M4.1) — decisions:**

- **One query path.** `aggregate`, `describe` and `correlate` accept optional
  `filters`, built by the same condition builder as the `filter` operation
  (`query_builder._build_where_sql`): the same column validation, operator
  allowlist per type, identifier quoting and `?` parameter binding, and the
  same `MAX_FILTER_CONDITIONS` limit. No second SQL builder exists. The
  correlation diagonal comes from a describe query built with the same
  `filters` (`engine._correlation_diagnostics_query`), so the whole matrix
  describes the same rows.
- **Time buckets (D1, D2).** `aggregate.time_bucket = {column, unit}` with
  `unit` in an allowlist (`month`, `quarter`; the schema rejects anything else
  and the builder checks again). The column must be a profiled `datetime`
  column listed in `group_by`; all checks run before DuckDB is opened. The
  bucket is `CAST(date_trunc('<unit>', col) AS DATE)` in SELECT, GROUP BY and
  ORDER BY, so values are ISO bucket-start dates (`2024-04-01` for April and
  for Q2) in chronological order. The output column is `<column>_<unit>`;
  a collision with an aggregation alias or another group-by column is
  rejected as a duplicate alias.
- **Alias collisions (review follow-up; predates M4.1).** DuckDB binds
  `ORDER BY <name>` to a SELECT alias before a table column and compares
  identifiers ignoring ASCII case, so `SUM(x) AS "REGION"` grouped by
  `region` sorted rows by the sum, with ties in no fixed order. Aggregation
  output names (explicit or default) that equal any `group_by` column, and the
  bucket label, are now compared ASCII case-insensitively and rejected as a
  duplicate alias (400) before DuckDB runs and before a record exists.
- **Stored parameters unchanged (D3).** The new fields are left out of
  `model_dump` output while unset (a wrap `model_serializer` on the three
  request models), so records, plan steps and the provenance argument
  comparison keep their previous JSON for existing requests. Existing fields
  keep their conventions (`alias: null`, `columns: null`, `value: null`).
  Regression tests pin the stored parameters of every operation.
- **No new surface.** No new tables, migration, dependency, endpoint or
  frontend change; no raw SQL input; DuckDB limits, deadline and result
  bounds are unchanged.

LLMs interpret, plan and explain. Every number comes from the deterministic
engine (Phase 2, extended in Phase 3 M4) and is checked by code before it is
shown. The graph coordinates; it never calculates.

```
User message ─► POST /conversations/{id}/messages ─► conversation.turns
                                                        │ (owner check, lease, idempotency,
                                                        │  cancellation flag, daily budget)
                                                        ▼
                               LangGraph StateGraph (fixed nodes, bounded)
   load context ─► understand (LLM) ─► clarify? ─► plan (LLM) ─► validate (code)
        ─► persist plan ─► execute (code: ToolExecutor ─► analysis.records.submit_analysis ─► DuckDB)
        ─► interpret (LLM ─► Findings with evidence refs) ─► verify (code) ─► compose (code)
                                                        │
                services/llm: LLMProvider protocol (structured output only) + CredentialResolver
                one adapter on the OpenAI Python SDK: Groq now; OpenAI and Ollama later
```

Approved key decisions:

- **Application tables only (Q1, Q14).** Conversations, turns, messages,
  plans, tool invocations and LLM-call metadata live in our own tables. Each
  turn runs the graph from `START` to `END`. There is no LangGraph
  checkpointer and no psycopg 3. Leases, idempotency keys and stale-turn
  recovery live in the database.
- **Groq for development (Q18).** It is configured with `LLM_PROVIDER=groq`,
  `GROQ_API_KEY` and `GROQ_MODEL`; no model id is hard-coded. CI uses a
  scripted fake provider.
- **Structured plans, not native tool calling.** Plans are validated by the
  Phase 2 validators, then run automatically. They are shown to the user and
  can be cancelled (Q4, Q20).
- **In-process tool calls.** Tools call the analysis service directly, never
  the API over HTTP. Assistant analyses are `analysis_records` rows with
  `origin = 'assistant'` and a `conversation_id`, and they are deleted with
  their conversation (Q7, Q17).
- **Minimal dataset context (Q6).** Metadata and profile statistics only; no
  raw categorical values or sample rows by default.
- **Synchronous turns (Q3),** with no Redis or Celery. A turn has a 120 s
  deadline, and the environment must allow 150 s requests: checked locally
  before M5 and for the host in Phase 7. Turn state is in the database, so
  asynchronous execution can be added later without a migration.
- **No open transactions** during LLM calls, file loading or DuckDB runs.
- **Private until Phase 7.** All conversations belong to one fixed local guest.
  Ownership is still checked; isolated guests and authentication are required
  before public deployment.
- **Atomic token budget.** Each provider request is reserved in PostgreSQL
  before it is sent. If its real usage is unknown, the reservation is kept. If
  the budget cannot be recorded, no request is sent.
- **Assistant off by default.** With `LLM_PROVIDER=disabled`, Phases 0–2 are
  unaffected and conversations can still be created, read and deleted. Only
  submitting messages or clarification answers returns 503.

Statistical tests are in the backlog, and machine learning is Phase 5.

---

## Future Cloud Architecture (Phase 7+)

| Component | Service |
|---|---|
| Frontend hosting | Vercel |
| Backend hosting | Render |
| Database | Supabase (PostgreSQL) |
| File storage | Cloudflare R2 |
| Bot protection | Cloudflare Turnstile |
| Scheduled cleanup | Cloudflare Worker |

Phase 0–6 uses local Docker Compose only.
