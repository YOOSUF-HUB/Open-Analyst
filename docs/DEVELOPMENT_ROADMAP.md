# Development Roadmap

## Phase Overview

| Phase | Name | Focus | Status |
|---|---|---|---|
| 0 | Project Foundation | Infrastructure, CI, health endpoints | Complete |
| 1 | Data Ingestion | File upload, storage, schema detection | Complete |
| 2 | Deterministic Analysis Engine | Filtering, sorting, aggregation, statistics, correlation | Complete |
| 3 | Conversational Analysis | LLM integration, conversations, clarification, verified findings | **Current** (M1, M2 and M3.1–M3.4 done; see below) |
| 4 | Reports and Export | AI report narratives, export, session timelines | Planned |
| 5 | Advanced Analytics | ML, forecasting, feature analysis | Planned |
| 6 | Self-Hosted Support | Ollama, full self-hosting | Planned |
| 7 | Public Release | Cloud deployment, auth, guest sessions, demo, BYOK | Planned |

---

## Phase 0 — Project Foundation

**Goal:** Establish a clean, production-minded foundation. No analytical features.

**Deliverables:**
- Monorepo structure
- FastAPI backend with health and readiness endpoints
- React + TypeScript + Vite frontend
- PostgreSQL + Docker Compose
- Alembic migration configuration
- GitHub Actions CI

See [phases/PHASE_00.md](phases/PHASE_00.md) for full details.

---

## Phase 1 — Data Ingestion

**Goal:** Allow users to upload CSV and Excel files and persist them.

**Delivered:**
- File upload endpoint (CSV, XLSX), with sheet selection for multi-sheet workbooks
- File validation (size limits, format detection)
- Dataset metadata and profile storage in PostgreSQL
- Column type detection, profiling, preview and data-quality warnings
- Dataset deletion
- Local file storage

**Not delivered in Phase 1:** a dataset listing endpoint (`GET /datasets`) and
legacy `.xls` support. Cloudflare R2 storage is Phase 7.

See [phases/PHASE_01.md](phases/PHASE_01.md) for full details.

---

## Phase 2 — Deterministic Analysis Engine

**Goal:** Build a deterministic, SQL-backed analytical engine. No LLM required.
Users submit structured JSON requests; the engine executes them against the
uploaded dataset using DuckDB in-process and persists results in PostgreSQL.

**Status:** Complete (M1–M6 merged; PR #4, CI green on `main`).

**Deliverables:**
- Pydantic v2 request/response schemas (discriminated union on `operation`)
- `analysis_records` PostgreSQL table (JSONB result payload)
- DuckDB in-process execution engine (filtering, sorting, aggregation, statistics, correlation)
- Security-first query builder (column allowlist from profile, parameterised values)
- FastAPI routes: submit/list nested under `/api/v1/datasets/{dataset_id}/analyses`, get/delete at `/api/v1/analyses/{analysis_id}`
- Frontend analysis panel (Data Explorer **Analysis** tab)
- Documentation updates

See [phases/PHASE_02.md](phases/PHASE_02.md) for full details.

---

## Phase 3 — Conversational Analysis & LLM Integration (current)

**Goal:** Let users describe analytical objectives in natural language. The LLM
interprets, asks clarification questions, plans and explains; every number
comes from the deterministic engine and is verified by code.

**Status:** M1 (architecture and technical decisions) and M2 (LLM provider
layer, verified against Groq `openai/gpt-oss-120b`) are complete and merged.
M3.1 (database design) is approved; M3.2 (database foundation), M3.3
(persistence services) and M3.4 (conversation API) are implemented. M4–M7 not
started.

**Milestones:**

| # | Scope |
|---|---|
| M1 | Architecture design and technical decisions |
| M2 | LLM provider abstraction and configuration (Groq via the OpenAI Python SDK; scripted fake for tests) |
| M3 | Conversation persistence and database foundation: M3.1 design, M3.2 database (incl. the application-level connection pool), M3.3 services, M3.4 conversation API |
| M4 | Deterministic engine extensions (filtered operations, month/quarter grouping), dataset context, tool layer and validation — testable without an LLM |
| M5 | LangGraph workflow and conversation API (clarification, plans, cancellation, follow-ups) |
| M6 | Conversational frontend integration (Assistant tab) |
| M7 | Evaluation, security and final verification |

See [phases/PHASE_03.md](phases/PHASE_03.md) and
[PHASE_03_ARCHITECTURE_DECISIONS.md](PHASE_03_ARCHITECTURE_DECISIONS.md) and
[PHASE_03_M3_1_DESIGN.md](PHASE_03_M3_1_DESIGN.md).

---

## Phase 4 — Reports and Export

**Goal:** Produce readable reports from conversations and analyses.
(Basic follow-up questions moved to Phase 3.)

**Deliverables:**
- AI-generated report narratives (verified against stored results)
- Full analysis session timelines
- Result and report export (Markdown, PDF)

See [phases/PHASE_04.md](phases/PHASE_04.md) for full details.

---

## Phase 5 — Advanced Analytics

**Goal:** Machine learning and forecasting capabilities.

**Deliverables:**
- Classification and regression (Scikit-learn)
- Time-series forecasting
- Feature importance and model explanation
- Clustering

See [phases/PHASE_05.md](phases/PHASE_05.md) for full details.

---

## Phase 6 — Self-Hosted Support

**Goal:** Make Open Analyst fully runnable on local hardware with Ollama.

**Deliverables:**
- Ollama as a validated provider through the Phase 3 provider abstraction
  (OpenAI-compatible `/v1` endpoint)
- Offline-capable Docker Compose configuration
- Self-hosting documentation

See [phases/PHASE_06.md](phases/PHASE_06.md) for full details.

---

## Phase 7 — Public Release

**Goal:** Cloud deployment, authentication, and public demo.

The application stays private and local until this phase. Isolated guest
credentials, authorization and account claiming must be in place **before** it
is made public.

**Deliverables:**
- Vercel frontend deployment
- Render backend deployment
- Supabase database + authentication, guest sessions and guest-to-account claiming
- Cloudflare R2 file storage
- Public demo with rate limiting and a shared inference budget
- Optional bring-your-own API key (through the Phase 3 credential-resolver boundary)

See [phases/PHASE_07.md](phases/PHASE_07.md) for full details.
