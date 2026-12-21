# Open Analyst — CLAUDE.md

This file is the authoritative guide for Claude Code sessions on this project.
Read it fully before making changes.

---

## Product Context

Open Analyst is an open-source AI Data Analyst that allows users to upload datasets,
describe their analytical objectives in natural language, and receive statistics,
visualizations, insights, and reports from an AI-driven analysis pipeline.

Target users: data analysts, researchers, business intelligence teams, and
anyone who needs to extract insights from structured data without writing code.

---

## Technology Stack

| Layer | Technology |
|---|---|
| Frontend | React 18, TypeScript (strict), Vite, Tailwind CSS v3, shadcn/ui |
| Backend | Python 3.11+, FastAPI, Pydantic v2, SQLAlchemy 2.x |
| Database | PostgreSQL 16 |
| Migrations | Alembic |
| Package manager (backend) | pip / pyproject.toml |
| Package manager (frontend) | npm |
| Linting/formatting (backend) | Ruff |
| Testing (backend) | pytest, httpx2 |
| Testing (frontend) | Vitest, React Testing Library |
| Infrastructure | Docker, Docker Compose |
| CI | GitHub Actions |

---

## Repository Structure

```
open-analyst/
├── apps/
│   ├── frontend/           # React + Vite + TypeScript application
│   └── backend/            # FastAPI application
├── docs/
│   ├── PROJECT_OVERVIEW.md
│   ├── ARCHITECTURE.md
│   ├── DATABASE_DESIGN.md
│   ├── API_SPECIFICATION.md
│   ├── DEVELOPMENT_ROADMAP.md
│   └── phases/             # Phase-by-phase scope documents
├── infrastructure/
│   └── docker/             # Additional Docker configs (future)
├── scripts/                # Development helper scripts (future)
├── .github/
│   └── workflows/ci.yml    # GitHub Actions CI
├── compose.yaml            # Docker Compose (development)
├── .env.example            # Environment variable template
└── CLAUDE.md               # This file
```

---

## Architecture Overview

**Frontend** (`apps/frontend/src/`):
- `components/` — Reusable UI components
- `components/analysis/` — Analysis panel (workspace, history, results, charts; `forms/`)
- `components/ui/` — shadcn/ui base components
- `lib/` — Shared utilities (e.g., `cn()` helper; `analysis.ts` pure analysis helpers)
- `pages/` — Page-level components
- `services/` — API client functions (all HTTP goes through `services/api.ts`)
- `types/` — API contract types mirroring the backend schemas
- `test/` — Vitest test files

**Backend** (`apps/backend/app/`):
- `main.py` — FastAPI application factory
- `config.py` — Pydantic settings (environment-driven)
- `database.py` — SQLAlchemy engine, session, Base, DB check
- `logging_config.py` — Structured logging setup
- `exceptions.py` — Global exception handlers
- `api/v1/router.py` — API v1 router aggregation
- `api/v1/routes/` — Individual route modules
- `api/v1/dependencies.py` — Shared dependencies (`get_owner`)
- `models/` — SQLAlchemy ORM models (`Dataset`, `AnalysisRecord`, conversation and LLM usage tables, `UTCDateTime` type)
- `schemas/` — Pydantic request/response models
- `services/` — ingestion, profiling, storage, analysis (DuckDB engine, records), llm (provider layer, token budget), conversation (persistence), `ownership.py`

**API versioning:** All endpoints are under `/api/v1`.

**CORS:** Configured via `CORS_ORIGINS` environment variable (comma-separated).

---

## Development Commands

### Backend

```bash
cd apps/backend
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"          # bounded ranges (local development)
# Reproducible (CI / Docker): pip install --require-hashes -r requirements-dev.lock
#                             pip install --no-deps -e .
# After changing dependencies: ../../scripts/lock-backend-deps.sh (needs Docker)

# Run dev server
uvicorn app.main:app --reload

# Tests
pytest tests/ -v

# Lint / format
ruff check app/ tests/
ruff format app/ tests/

# Migrations
alembic upgrade head
alembic revision --autogenerate -m "description"
```

### Frontend

```bash
cd apps/frontend
npm install

# Run dev server
npm run dev

# Tests
npm test

# TypeScript check
npx tsc --noEmit

# Production build
npm run build
```

### Docker Compose

```bash
# Copy and configure environment
cp .env.example .env

# Start everything
docker compose up --build

# Start in background
docker compose up --build -d

# View logs
docker compose logs -f backend

# Stop
docker compose down

# Stop and remove volumes (deletes database)
docker compose down -v
```

---

## Coding Conventions

### Python
- Type-annotated function signatures required.
- Use `from __future__ import annotations` only when needed.
- Prefer `collections.abc` over `typing` for generic types (Python 3.10+).
- Pydantic v2 models for all API request/response schemas.
- Never use `Any` without justification.
- One module = one concern.
- Ruff enforces formatting and import order — run before committing.

### TypeScript / React
- Strict mode — no `any`, no non-null assertions without justification.
- Named exports preferred over default exports (except pages).
- Component files: PascalCase. Utility files: camelCase.
- Use `cn()` from `@/lib/utils` for conditional class composition.
- Path alias `@/` resolves to `src/`.

### General
- Never commit secrets or `.env` files.
- Never hardcode credentials.
- Error handling must be explicit — no silent catches.
- Comments only when the WHY is non-obvious.

---

## Testing Requirements

### Backend
- Tests in `apps/backend/tests/`.
- Use `pytest` with `TestClient` (via `httpx2`).
- Mock external dependencies (e.g., database) in unit tests.
- Required: test all API endpoints, happy path and error cases.

### Frontend
- Tests in `apps/frontend/src/test/`.
- Use Vitest + React Testing Library.
- Required: test UI components and API service functions.

---

## Security Requirements

- Never expose secrets through API responses or logs.
- CORS origins must be explicitly configured — no wildcard `*` in production.
- All inputs validated via Pydantic before processing.
- SQL queries must go through SQLAlchemy ORM — never raw string interpolation.
- No `eval()`, `exec()`, or dynamic code execution.
- Dependencies use bounded version ranges in `pyproject.toml` / `package.json`
  (lower bound plus an upper bound below the next breaking release), and
  deployments install from reproducible lock files (`package-lock.json` via
  `npm ci`; backend `requirements.lock` / `requirements-dev.lock`, hashed,
  generated by `scripts/lock-backend-deps.sh`). Regenerate and commit the
  locks whenever `pyproject.toml` dependencies change.

---

## Phase Boundaries

**Implemented (Phase 0):**
- Monorepo structure
- FastAPI backend with health endpoints
- React frontend with backend connection status
- PostgreSQL + Docker Compose
- Alembic migration configuration
- CI pipeline

**Implemented (Phase 1):**
- CSV / XLSX upload with validation and local file storage
- Dataset profiling, preview, quality checks and metadata persistence

**Implemented (Phase 2 — Deterministic Analysis Engine, M1–M6):**
- Analysis request/response schemas and `analysis_records` table (M1)
- Secure parameterised query builder and column/type validation (M2–M3)
- DuckDB execution engine: filter, sort, aggregate, describe, correlate (M4)
- Analysis API: submit, list, get, delete with persisted results (M5)
- Frontend analysis panel: Data Explorer **Analysis** tab — operation forms,
  result tables and charts, analysis history (M6)

**Current phase — Phase 3 (Conversational Analysis & LLM Integration):**
- M1 (architecture) and M2 (LLM provider layer) are complete and merged:
  `docs/phases/PHASE_03.md` and `docs/PHASE_03_ARCHITECTURE_DECISIONS.md`
  (Q1–Q20). Implement milestones in order, one at a time, and only after the
  previous milestone is approved.
- M3.1 (database design, approved; provenance keys corrected) is in
  `docs/PHASE_03_M3_1_DESIGN.md`. M3.2 (database foundation), M3.3
  (persistence services) and M3.4 (conversation API) are implemented. M4
  (engine extensions, dataset context, tools) is in progress: M4.1 (engine
  extensions) is implemented. Next is M4.2 (value matching). Do not start it
  without approval.
- Handlers that use the database must be plain `def`, never `async def`: the
  connection pool is shared, and waiting for it must not block the event loop.
- Transactions that change more than one conversation table use the helpers in
  `services/conversation/locking.py`: dataset first, then conversation, then
  downwards (M3.1 design §6.5). Never keep a transaction open during an LLM
  request or a DuckDB run. Test locking in `tests/postgres`; SQLite cannot.
- Every LLM request is reserved in `llm_usage_daily` before it is sent. Never
  fall back to the in-memory ledger; only tests pass it in. Record unknown token
  usage as unknown, never as an estimate.
- Provenance between tool invocations, plans and analysis records is enforced by
  PostgreSQL composite keys. SQLite cannot enforce it fully, so test it in
  `tests/postgres` (M3.1 design §3.9).
- The application stays private until Phase 7. One fixed `LOCAL_GUEST_ID` owns
  all conversations until then, but ownership checks stay in place. Routes take
  the owner from `Depends(get_owner)` and return the same 404 for missing and
  inaccessible conversations.
- Conversation endpoints that do not need inference must never create a
  provider or write token usage; only sending messages and clarification
  answers (M5) check the provider.
- Key rules: Groq via the OpenAI Python SDK (`LLM_PROVIDER`, `GROQ_API_KEY`,
  `GROQ_MODEL`; no hard-coded model ids); scripted fake provider in tests and
  CI (no network LLM calls); application-owned tables (no LangGraph
  checkpointer); the graph never calculates — numbers come only from the
  deterministic engine and are verified by code; no raw categorical values or
  sample rows sent to the LLM by default; provider secrets never reach
  frontend code or logs.

**Implemented (Phase 3 M2 — complete; verified live against Groq `openai/gpt-oss-120b`):**
- `services/llm` provider layer (Groq via the OpenAI SDK, structured output,
  retries, typed errors, usage/budget, `FakeProvider`), LLM settings,
  `GET /api/v1/assistant/status`, opt-in `pytest -m llm_live` check, lock files

**Implemented (Phase 3 M3.2 — database foundation):**
- One shared engine and connection pool (`app/database.py`, `DB_POOL_*`
  settings); pool exhaustion returns 503 with `Retry-After`
- Conversation and LLM usage tables, `analysis_records.origin` and
  `conversation_id` (models and one migration)

**Implemented (Phase 3 M3.3 — persistence services):**
- `services/ownership.py` and `services/conversation`: conversations, messages,
  turn lifecycle with recovery, plans and steps, LLM call audit
- `submit_analysis(..., provenance=...)` for assistant analyses
- Token budget stored in PostgreSQL (`services/llm/ledger.py`)

**Implemented (Phase 3 M3.4 — conversation API; works with the provider disabled):**
- `POST`/`GET /datasets/{id}/conversations`, `GET`/`DELETE /conversations/{id}`,
  `GET /conversations/{id}/messages` (`routes/conversations.py`,
  `schemas/conversation.py`); 409 `{detail, turn_id}` while a turn runs
- `origin` and `conversation_id` in analysis responses (frontend types follow in M6)

**Implemented (Phase 3 M4.1 — engine extensions; M4 is not complete):**
- Optional `filters` (AND, same conditions and builder as `filter`) on
  `aggregate`, `describe` and `correlate`; correlate's diagonal uses the same filters
- Optional `time_bucket` (`month` | `quarter`) on `aggregate` for a datetime
  `group_by` column; outputs ISO bucket-start dates as `<column>_<unit>`
- Unset new fields are omitted from stored `parameters`; no migration, no
  frontend change

**NOT implemented yet — do not add prematurely:**
- Natural-language analysis: nothing calls the provider yet (Phase 3, M5)
- Sending messages, turn status, cancellation and plan endpoints (Phase 3, M5)
- LangGraph workflows and turn processing (Phase 3, M5)
- Background job infrastructure (no Redis/Celery)
- Authentication, guest sessions and BYOK (Phase 7)
- Cloud deployment (Phase 7)

Before starting any new feature, verify which phase it belongs to and confirm
earlier phases' acceptance criteria are still met.

---

## Rules for Claude Code Sessions

1. Read this file at the start of every session.
2. Inspect existing code before writing new code.
3. Run tests before declaring any task complete.
4. Run `ruff check` and `ruff format --check` before committing backend changes.
5. Run `tsc --noEmit` before committing frontend changes.
6. Never implement features beyond the current phase boundary.
7. Document any architectural deviations in `docs/ARCHITECTURE.md`.
8. Update `docs/API_SPECIFICATION.md` when adding or changing endpoints.
9. Create Alembic migrations for all database schema changes.
10. Verify Docker Compose starts cleanly after infrastructure changes.
