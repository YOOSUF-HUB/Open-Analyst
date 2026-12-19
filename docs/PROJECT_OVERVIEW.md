# Project Overview

## What is Open Analyst?

Open Analyst is an open-source AI Data Analyst. It lets users upload datasets, describe their
analytical objectives in natural language, and receive statistics, visualizations, insights,
and reports — without writing code.

All numerical calculations are performed by deterministic tools (implemented in
Phase 2). An LLM-based orchestration layer (Phase 3, the current phase; in progress) will plan and
explain analyses without computing values itself.

---

## Target Users

- **Data analysts** who want to accelerate exploratory analysis.
- **Business intelligence teams** who need fast answers from operational data.
- **Researchers** working with structured datasets.
- **Non-technical stakeholders** who need insights from data without engineering support.

---

## Product Capabilities

| Capability | Phase | Status |
|---|---|---|
| CSV and Excel upload | 1 | Implemented |
| Dataset profiling, schema inference, data-quality checks | 1 | Implemented |
| Deterministic analysis: filter, sort, aggregate, describe, correlate | 2 | Implemented |
| Interactive analysis tables and charts (ECharts) | 2 | Implemented |
| Conversational analysis objectives and clarification questions | 3 | Planned (current phase) |
| Evidence-backed explanations of results | 3 | Planned (current phase) |
| Basic follow-up questions | 3 | Planned (current phase) |
| Natural language reports and export | 4 | Planned |
| Statistical tests, machine learning (classification, regression) | 5 / backlog | Planned |
| Forecasting | 5 | Planned |
| Self-hosted inference (Ollama) | 6 | Planned |
| Cloud-hosted demo, authentication, optional bring-your-own-key | 7 | Planned |

---

## Version Roadmap

Phase numbering follows [DEVELOPMENT_ROADMAP.md](DEVELOPMENT_ROADMAP.md).

### v0.1 — Project Foundation (Phase 0) — complete
Monorepo, FastAPI backend, React frontend, PostgreSQL, Docker Compose, CI pipeline.

### v0.2 — Data Ingestion (Phase 1) — complete
CSV and Excel upload, local file storage, schema detection, profiling, preview,
data-quality warnings.

### v0.3 — Deterministic Analysis Engine (Phase 2) — complete
DuckDB-backed filter, sort, aggregate, describe and correlate; persisted
analysis history; Analysis tab with tables and charts. No LLM.

### v0.4 — Conversational Analysis (Phase 3) — current
LLM provider layer (Groq for development), LangGraph workflow, clarification
questions, validated analysis plans run by the deterministic engine, verified
findings, basic follow-ups. In progress: the provider
layer and database schema are implemented.

### v0.5 — Reports and Export (Phase 4)
AI-generated report narratives, export, full session timelines.

### v0.6 — Advanced Analytics (Phase 5)
Machine learning, regression, classification, forecasting, feature importance.

### v0.7 — Self-Hosted Support (Phase 6)
Ollama local inference, self-hosted Docker Compose deployment.

### v1.0 — Public Release (Phase 7)
Cloud deployment (Vercel + Render + Supabase + Cloudflare R2), public demo with
a shared inference budget, authentication and guest sessions, optional
bring-your-own API key.

---

## Open Source

Open Analyst is released under the Apache License 2.0.
Contributions are welcome — see [CONTRIBUTING.md](../CONTRIBUTING.md).
