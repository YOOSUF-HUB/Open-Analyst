# Open Analyst

Open-source AI Data Analyst — turn raw data into meaningful insights using conversational AI.

## What is Open Analyst?

Open Analyst lets you upload datasets, describe what you want to understand, and receive
statistics, visualizations, and plain-language insights — all without writing code.

All numbers come from deterministic analytical tools. An LLM-based
orchestration layer (planned for Phase 3) will interpret requests and explain
results, but never computes the values itself.

## Status

| Phase | Name | Status |
|---|---|---|
| 0 | Project Foundation | Complete |
| 1 | Data Ingestion (CSV/XLSX upload, profiling, preview) | Complete |
| 2 | Deterministic Analysis Engine (filter, sort, aggregate, describe, correlate; Analysis tab) | Complete |
| 3 | Conversational Analysis & LLM Integration | **Current** — architecture (M1) and LLM provider layer (M2, verified with Groq) complete; conversation database (M3.2), persistence services with a stored token budget (M3.3) and the conversation API (M3.4: create, list, get, delete, message history) implemented; sending messages and the assistant not implemented yet |

What works today: upload a CSV or Excel file, review its profile and data
quality, and run deterministic analyses with tables and charts. Natural-language
analysis (the LLM assistant) is planned for Phase 3 and is **not** available yet.

See [docs/DEVELOPMENT_ROADMAP.md](docs/DEVELOPMENT_ROADMAP.md) for the full roadmap.

## Quick Start

### Prerequisites

- [Docker](https://docs.docker.com/get-docker/) and Docker Compose
- Git

### Run with Docker Compose

```bash
# Clone the repository
git clone https://github.com/YOOSUF-HUB/Open-Analyst.git
cd Open-Analyst

# Configure environment
cp .env.example .env
# Edit .env if you want to change default credentials

# Start the full development environment
docker compose up --build
```

The application will be available at:
- **Frontend:** http://localhost:5173
- **Backend API:** http://localhost:8000
- **API docs (dev):** http://localhost:8000/api/docs

### Run Without Docker

See [CONTRIBUTING.md](CONTRIBUTING.md) for local development setup instructions.

## Project Structure

```
open-analyst/
├── apps/
│   ├── frontend/   # React + TypeScript + Vite
│   └── backend/    # Python + FastAPI
├── docs/           # Architecture and design documentation
├── infrastructure/ # Docker and infrastructure configs
├── scripts/        # Developer helper scripts
└── compose.yaml    # Docker Compose development environment
```

## Documentation

| Document | Description |
|---|---|
| [PROJECT_OVERVIEW.md](docs/PROJECT_OVERVIEW.md) | Product vision and roadmap summary |
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | System architecture |
| [DATABASE_DESIGN.md](docs/DATABASE_DESIGN.md) | Database design |
| [API_SPECIFICATION.md](docs/API_SPECIFICATION.md) | API reference |
| [DEVELOPMENT_ROADMAP.md](docs/DEVELOPMENT_ROADMAP.md) | Development phases |
| [phases/PHASE_03.md](docs/phases/PHASE_03.md) | Current phase design (Phase 3) |
| [PHASE_03_ARCHITECTURE_DECISIONS.md](docs/PHASE_03_ARCHITECTURE_DECISIONS.md) | Phase 3 approved decisions |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Contribution guide |
| [CLAUDE.md](CLAUDE.md) | AI assistant context (for Claude Code) |

## Technology Stack

| Layer | Technology |
|---|---|
| Frontend | React, TypeScript, Vite, Tailwind CSS, shadcn/ui, Apache ECharts |
| Backend | Python, FastAPI, Pydantic, SQLAlchemy, DuckDB (analysis engine) |
| Database | PostgreSQL |
| AI (planned, Phase 3) | LangGraph, OpenAI Python SDK with Groq's OpenAI-compatible API |
| Infrastructure | Docker, Docker Compose |
| CI | GitHub Actions |

## License

Licensed under the [Apache License 2.0](LICENSE).
