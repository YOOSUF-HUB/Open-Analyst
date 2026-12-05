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
├── components/       # Reusable UI components
│   └── ui/           # shadcn/ui primitives (Badge, Button, etc.)
├── lib/              # Shared utilities
│   └── utils.ts      # cn() helper for class composition
├── pages/            # Page-level components (one per route, future)
├── services/         # API client functions
└── test/             # Vitest tests
```

**Key decisions:**
- Path alias `@/` resolves to `src/` for clean imports.
- TypeScript strict mode — no implicit `any`.
- Tailwind CSS CSS variables for theming (dark mode compatible).
- API base URL read from `VITE_API_BASE_URL` environment variable.

**Future additions:**
- React Router for multi-page navigation (Phase 2+).
- Global state management (TBD — likely Zustand or React Query) (Phase 2+).
- Apache ECharts for data visualizations (Phase 3+).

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
├── exceptions.py     # Global exception handler
├── api/
│   └── v1/
│       ├── router.py         # Aggregates all v1 routers
│       └── routes/
│           ├── health.py     # /api/v1/health, /api/v1/health/ready
│           ├── datasets.py   # Phase 1 upload, profile, preview, delete
│           └── analyses.py   # Phase 2 analysis submit/list/get/delete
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
  that would stall every other request, including health checks.  (The Phase 1
  dataset routes are still `async def` with blocking calls — a known gap,
  not changed in M5.)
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
- LangGraph workflow orchestration (Phase 3+).
- File upload endpoints with Cloudflare R2 (Phase 7+).
- Authentication middleware (Phase 4+).

---

## Database Architecture

**Technology:** PostgreSQL 16, SQLAlchemy 2.x (ORM), Alembic (migrations)

**Current state:** Two application tables — `datasets` (Phase 1) and
`analysis_records` (Phase 2, FK → `datasets` with `ON DELETE CASCADE`).
CI runs a dedicated PostgreSQL 16 job (`tests/postgres`) against the Alembic
migrations; the main suite uses in-memory SQLite.

**Migration approach:** Alembic autogenerate from SQLAlchemy models.
All schema changes must be tracked as versioned migration files.

**Future entities (planned, not yet implemented):**
- `analysis_sessions` — conversational analysis sessions (Phase 3)

See [DATABASE_DESIGN.md](DATABASE_DESIGN.md) for detailed entity design.

---

## Communication

**Frontend → Backend:** HTTP REST over `VITE_API_BASE_URL` (default: `http://localhost:8000`).

**Backend → Database:** SQLAlchemy connection pool (pool_size=5, max_overflow=10).
Connection string built from `POSTGRES_*` environment variables.

**Inter-service (Docker):** Services communicate via Docker Compose service names
(e.g., backend connects to `postgres:5432`).

---

## Future AI Orchestration Architecture (Phase 3+)

The planned architecture keeps LLMs in the planning and interpretation layer
only — all numerical calculations are performed by deterministic tools.

```
User Message
     │
     ▼
LangGraph Orchestrator
     │
     ├─── Planner LLM (plan analysis steps)
     │
     ├─── Tool Executor
     │         ├── DuckDB (SQL analytics)
     │         ├── Pandas / Polars (data wrangling)
     │         ├── SciPy / Statsmodels (statistics)
     │         └── Scikit-learn (machine learning)
     │
     └─── Interpreter LLM (explain results in natural language)
```

LLM providers will be abstracted behind a common interface supporting:
- OpenAI-compatible APIs
- Ollama (local inference)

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
