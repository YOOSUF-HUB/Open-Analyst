# Phase 3 — Conversational Analysis & LLM Integration

> **Status:** Phase 3 is the current phase.
>
> - **M1** (architecture and decisions) is complete and merged. Decisions
>   Q1–Q20 are in
>   [PHASE_03_ARCHITECTURE_DECISIONS.md](../PHASE_03_ARCHITECTURE_DECISIONS.md).
> - **M2** (LLM provider layer) is complete and merged: `services/llm`, the LLM
>   settings, `GET /assistant/status`, the scripted `FakeProvider`, the opt-in
>   `llm_live` check, bounded dependency ranges and the Python lock files. It
>   was verified live against Groq `openai/gpt-oss-120b` ("M2 verification" in
>   §14).
> - **M3.1** (database design) is approved:
>   [PHASE_03_M3_1_DESIGN.md](../PHASE_03_M3_1_DESIGN.md). It is the
>   **authoritative** schema and persistence design; §7 here is the summary.
> - **M3.2** (database foundation) is implemented: shared engine and pool,
>   `def` handlers, the §7.2 tables and their migration.
> - **M3.3** (persistence services) is implemented: conversations, turns, plans,
>   provenance, the LLM call audit and the stored token budget.
> - **M3.4** (conversation API) is implemented: create, list, get and delete
>   conversations and read their messages, all without the provider; analysis
>   responses include `origin` and `conversation_id` (§12).
> - **Not implemented yet (M4–M7):** sending messages, turn status,
>   cancellation and plan endpoints, dataset context, tools, findings
>   verification, LangGraph and the Assistant tab.
> - Open items are in the decisions file §5. None affects the M3 schema.
>
> This file replaces the earlier "Phase 3 — Analytical Engine" draft, which
> predates the Phase 2 engine.

---

## 1. Objective

Let a user describe an analytical objective in natural language. The system
then:

1. Understands the request against a bounded description of the dataset.
2. Asks clarification questions only when the answers would change the
   analysis.
3. Produces a structured, validated analysis plan, shows it, and lets the user
   cancel it.
4. Runs the plan through the **deterministic engine** (Phase 2, extended in
   M4).
5. Explains the computed results, citing evidence for every finding.
6. Answers follow-up questions in the same conversation.

**Core rule:** the LLM interprets, plans, selects approved operations and
explains. It never computes, invents or estimates analytical values. Every
number shown to the user comes from an `analysis_records` result, a value
derived by code, or the dataset profile, and is checked by code before it is
shown. The LangGraph graph routes and coordinates; it performs no
calculations.

---

## 2. Scope and Non-goals

### In scope

- **LLM provider layer:** an internal provider interface on the OpenAI Python
  SDK.
  - Groq is the development provider (Q18).
  - A scripted fake provider is used in tests (Q12).
  - A credential-resolution boundary (Q13).
- **Persistence:** conversations attached to one dataset, with persisted
  turns, messages, clarifications, plans, tool invocations and LLM-call
  metadata (Q1, Q14).
- **Ownership:** an ownership model for guests and users. The schema and hooks
  are built in Phase 3; enforcement mechanisms come in Phase 7 (Q19).
- **Engine extensions:** filtered `aggregate`/`describe`/`correlate`, and
  monthly/quarterly grouping (Q5).
- **Dataset context and tools:**
  - a bounded `DatasetContext` without raw values by default (Q6);
  - deterministic value matching;
  - analysis tools called in-process through
    `records.submit_analysis`.
- **Workflow:** a LangGraph workflow with fixed nodes and routes. It is not an
  open-ended agent loop.
- **Findings:** evidence-backed and verified by code (Q9).
- **Follow-ups:** basic follow-up questions (Q8).
- **Cancellation:** before execution and between steps (Q20).
- **API:** a conversation REST API under `/api/v1`.
- **Frontend:** an **Assistant** tab in the Data Explorer.
- **Limits:** per-turn limits, a daily token budget, timeouts, retries and
  idempotency.

### Non-goals (Phase 3)

- Arbitrary SQL, Python, code generation or code execution by the LLM.
- Multi-dataset analysis or joins.
- **Phase 7 work:**
  - authentication, guest-session issuance and guest-to-account claiming;
  - BYOK key handling;
  - Turnstile and per-IP rate limiting;
  - cloud deployment.
- Streaming or resumable execution: turns are synchronous (Q3).
- Interrupting a DuckDB query that is already running (Q20).
- Report generation or export (Phase 4).
- Statistical hypothesis tests, regression, ML and forecasting (Phase 5 and
  backlog).
- OpenAI and Ollama as validated providers. The abstraction supports them, and
  they are enabled once validated (Ollama in Phase 6).
- Redis, Celery or any background-job system.

---

## 3. Starting Point (existing architecture, verified in code)

| Area | What exists | Relevance to Phase 3 |
|---|---|---|
| Datasets | `datasets` table; `profile_summary` JSONB (per-column type, missing %, unique count, numeric stats, top 5 categorical values, date range, quality warnings). No owner columns | Source of `DatasetContext` (without `top_values` by default) |
| Analysis engine | `query_builder` (allow-lists, parameterised SQL), `dataset_loader` (`DatasetSnapshot`, `require_analysable`), `engine` (`validate_analysis_request`, `execute_analysis`; DuckDB, timeout, row/byte caps) | Extended additively in M4; the only computation path |
| Analysis orchestration | `records.submit_analysis(db, dataset_id, request, storage=, settings=)`: validates, takes a concurrency slot, persists `running` → `completed`/`failed` in short transactions | Each tool call goes through it, so it is validated, capped and audited like a manual analysis |
| Request schema | `AnalysisRequest` discriminated union (filter, sort, aggregate, describe, correlate) | Reused as the plan-step schema |
| API conventions | `/api/v1`; create/list nested under the dataset, get/delete flat by id; `{"detail": ...}`; sync `def` for blocking work; UTC `Z` timestamps | Same conventions for conversations |
| Database access | `get_db()` created a new engine per request | Fixed in M3.2 (Q10) |
| Frontend | Data Explorer with Profile/Analysis tabs; `services/api.ts` is the only `fetch` caller; `AnalysisResultView` renders any `AnalysisResult` | The Assistant tab reuses the client and the result views |
| Infrastructure | Compose (postgres, backend, frontend); the backend `environment:` list is explicit; CI runs ruff, pytest (SQLite), a PostgreSQL 16 job, tsc, vitest and the build | M2 adds the variables to `compose.yaml` and `.env.example`; no new services |
| LLM / LangGraph | None | `openai` in M2, `langgraph` in M5 |

---

## 4. Architecture Overview

```mermaid
flowchart LR
  subgraph Browser
    UI[Assistant tab<br/>React]
  end
  subgraph Backend[FastAPI backend]
    R[routes/conversations.py]
    O[ownership<br/>OwnerContext]
    T[conversation.turns<br/>lease · idempotency · cancel · budget]
    G[agent.graph<br/>LangGraph StateGraph]
    C[agent.context<br/>DatasetContext + value matching]
    X[agent.tools<br/>ToolExecutor]
    V[agent.verification]
    L[llm<br/>LLMProvider + CredentialResolver]
    S[conversation.store]
    A[analysis.records<br/>submit_analysis]
    E[analysis.engine<br/>DuckDB]
  end
  DB[(PostgreSQL)]
  P[[Groq · OpenAI-compatible API<br/>OpenAI / Ollama later]]

  UI -- REST --> R --> O --> T --> G
  G --> C
  G --> X --> A --> E
  G --> V
  G --> L --> P
  T --> S --> DB
  A --> DB
  C --> DB
```

Layering rules (enforced by import direction and by tests):

- **`llm/`** knows nothing about conversations, graphs or datasets.
- **`agent/`** uses the `LLMProvider` protocol and the tool executor, and never
  calls a provider SDK directly. Nodes are plain functions with injected
  dependencies, so each can be tested with the fake provider.
- **`agent/tools`** is the only path from the agent to computation. It calls
  `records.submit_analysis` in-process, never the API over HTTP.
- **The graph never calculates.** Code-derived values (ranks, shares) are
  computed in `agent/evidence.py` from stored results and labelled as derived.
- **`conversation/`** owns transactions, persistence, leases, idempotency and
  cancellation flags.
- **Routes** resolve the owner and map typed exceptions to HTTP.

### Planned module layout

```
apps/backend/app/
├── api/v1/dependencies.py              # M3.4: get_owner (the request's OwnerContext)
├── api/v1/routes/conversations.py      # M3.4 (create, list, get, delete, messages), M5 (turns, cancel)
├── models/conversation.py              # M3: Conversation, ConversationTurn, ConversationMessage,
│                                       #     AnalysisPlanRecord, ToolInvocation, LLMCall, LLMUsageDaily
├── schemas/conversation.py             # M3.4 responses; M5 request models
├── schemas/agent.py                    # M4: IntentAssessment, ClarificationRequest,
│                                       #     AnalysisPlan, StepEvidence, Findings, EvidenceRef
└── services/
    ├── ownership.py                    # M3: OwnerContext, resolve_owner, dataset/conversation access hooks
    ├── llm/                            # M2
    │   ├── base.py                     # LLMProvider protocol, messages, capabilities, results
    │   ├── credentials.py              # CredentialResolver; EnvironmentCredentialResolver
    │   ├── errors.py                   # typed LLM errors
    │   ├── openai_compatible.py        # one adapter on the openai SDK (Groq now; OpenAI/Ollama later)
    │   ├── structured.py               # schema → response_format; parse, validate, one repair
    │   ├── resilience.py               # timeout, retry/backoff, Retry-After
    │   ├── usage.py                    # token accounting, daily budget, in-memory ledger
    │   ├── ledger.py                   # M3.3: PostgresUsageLedger (llm_usage_daily)
    │   ├── factory.py                  # Settings → provider (disabled | groq)
    │   └── fake.py                     # scripted provider for tests (no network)
    ├── analysis/                       # Phase 2, extended in M4 (filters, time_bucket, match_values)
    ├── agent/                          # M4 (deterministic parts) + M5 (graph)
    │   ├── context.py                  # DatasetContext builder, sanitiser, budget, context manifest
    │   ├── tools.py                    # ToolRegistry, ToolExecutor (wraps submit_analysis, cancel checks)
    │   ├── plan_validation.py          # deterministic plan checks, value matching
    │   ├── evidence.py                 # AnalysisResult → bounded StepEvidence, derived values
    │   ├── verification.py             # findings ↔ evidence checks
    │   ├── prompts.py                  # versioned prompt templates (M5)
    │   ├── state.py                    # TurnState (M5)
    │   ├── nodes/…                     # one module per node (M5)
    │   └── graph.py                    # build_graph(deps) → compiled StateGraph (M5)
    └── conversation/                   # M3.3 (persistence) + M5 (turn runner)
        ├── locking.py                  # transactions and the one lock order
        ├── content.py                  # size and shape checks; turn input and fingerprint
        ├── store.py                    # conversations: create, list, get, delete
        ├── messages.py                 # append and list messages
        ├── turns.py                    # accept, progress, cancel, finalise, recover (no runner)
        ├── plans.py                    # plans, steps and their analysis records
        ├── llm_audit.py                # llm_calls rows and the context manifest
        ├── views.py, errors.py         # return values and typed errors
        └── …                           # M5: run_turn(), which calls the graph
```

---

## 5. Component Responsibilities

### 5.1 LLM provider layer (`services/llm`) — Q2, Q12, Q13, Q15, Q18

The interface returns **structured output only**. Every LLM call asks for a
Pydantic model; there is no free-text path.

```python
class LLMCapabilities(BaseModel):
    structured_output: Literal["json_schema", "json_object"]
    tool_calling: bool              # recorded, not relied on (plans are structured output)
    streaming: bool                 # recorded, unused in Phase 3
    context_window_tokens: int | None

class LLMProvider(Protocol):
    name: str                       # "groq" (Phase 3); "openai" | "ollama" later
    model: str                      # from configuration, never hard-coded
    capabilities: LLMCapabilities

    def generate_structured(
        self,
        messages: Sequence[LLMMessage],     # role: system | user | assistant
        schema: type[T],                    # Pydantic model
        *,
        purpose: str,                       # node name, for audit/logs
        timeout_s: float,                   # remaining turn budget, capped per call
        max_output_tokens: int | None = None,
    ) -> StructuredResult[T]: ...           # value, usage, model, latency_ms, attempts

class CredentialResolver(Protocol):
    def resolve(self, provider: str, owner: OwnerContext) -> ProviderCredentials: ...
    # Phase 3: EnvironmentCredentialResolver (GROQ_API_KEY). Phase 7: BYOK resolver.
```

| Concern | Design |
|---|---|
| Configuration | `Settings` fields (below). `LLM_PROVIDER=disabled` by default: submitting messages or clarification answers returns 503 "assistant not configured". Conversations can still be created, read and deleted (M3.1-D11), and the rest of the app is unchanged. Provider settings are separate from agent logic |
| Groq | OpenAI SDK client with `base_url = GROQ_BASE_URL` (default Groq's OpenAI-compatible endpoint), key from `GROQ_API_KEY`, model from `GROQ_MODEL`. Startup validation: when `LLM_PROVIDER=groq`, a missing key or model makes `/assistant/status` report `misconfigured` and turns return 503 |
| Model selection | `GROQ_MODEL` is required; there is no default model identifier in code. The M2 live check selected `openai/gpt-oss-120b` (strict `json_schema`, 3/3 per schema, ~1.3–1.7 s median); it is set in `.env`, never in code (decisions §5 U2) |
| Credentials | `SecretStr`, resolved by `CredentialResolver` per turn. Never logged, returned, stored in the database or exposed to frontend code (no `VITE_*`). `base_url` comes only from server configuration (prevents SSRF) |
| Structured output (Q15) | `json_schema` (strict) when the model supports it; otherwise `json_object` with the schema in the prompt. `LLM_STRUCTURED_OUTPUT_MODE=auto` tries `json_schema`. If the provider rejects the response format, it falls back to `json_object` once and caches that choice per process. Pydantic validation always runs. **One** repair attempt sends the validation errors back; a second failure raises `LLMOutputValidationError` |
| Compatibility check | Opt-in live check (`pytest -m llm_live`, skipped without `GROQ_API_KEY`, never in CI) runs the Phase 3 schemas against the configured model and reports the mode used, the validation pass rate and latency. It is used to pick the model in M2 |
| Tool calling | Not used to execute anything. The LLM returns an `AnalysisPlan` as structured output |
| Timeouts | Connect 5 s; read `min(LLM_REQUEST_TIMEOUT_SECONDS, remaining turn time)`. SDK built-in retries off (`max_retries=0`); this layer's retry policy applies |
| Retries | Only on timeout, connection error, 429, 500, 502, 503 and 504. Exponential backoff with jitter, honouring `Retry-After` up to 10 s, at most `LLM_MAX_RETRIES`, never beyond the turn deadline. No retry on 400/401/403/404 or context-length errors |
| Errors | `LLMConfigurationError`, `LLMAuthenticationError`, `LLMRateLimitError(retry_after)`, `LLMTimeoutError`, `LLMUnavailableError`, `LLMContextLengthError`, `LLMOutputValidationError`, `LLMRefusalError`. All carry user-safe messages; provider exception text is never logged (it may echo prompt content) |
| Usage | Each HTTP request is reserved in `llm_usage_daily` first, then settled, released or retained (§7.2). If it cannot be reserved, nothing is sent. Successful and failed calls report the usage the provider gave; missing usage is marked unknown, never estimated. `llm_calls` is the audit record |
| Testing (Q12) | `FakeProvider` returns scripted Pydantic objects or raises scripted errors, injected through dependency overrides. CI never touches the network |
| Future providers | `openai` (`OPENAI_API_KEY`, `OPENAI_MODEL`) and `ollama` (`OLLAMA_BASE_URL`, `OLLAMA_MODEL`) use the same adapter. The factory rejects them with `LLMConfigurationError` until each has passed the compatibility check (Ollama: Phase 6) |

Settings (environment variables). M2 implemented the provider settings
(`LLM_PROVIDER` through `LLM_MAX_RETRIES`, plus `LLM_DAILY_TOKEN_BUDGET`) in
`app/config.py`, `.env.example` and the backend `environment:` list in
`compose.yaml`. The others are added by the milestone that first uses them:
`LLM_CONTEXT_*` in M4, `CONVERSATION_*` and `MAX_CONCURRENT_CONVERSATION_TURNS`
in M3/M5, `DB_POOL_*` in M3.

| Setting | Default | Notes |
|---|---|---|
| `LLM_PROVIDER` | `disabled` | `disabled` · `groq` (Phase 3); `openai` · `ollama` once validated |
| `GROQ_API_KEY` | — | `SecretStr`; required when `LLM_PROVIDER=groq` |
| `GROQ_MODEL` | — | Required when `LLM_PROVIDER=groq`; no code default |
| `GROQ_BASE_URL` | Groq's OpenAI-compatible endpoint | Server configuration only |
| `LLM_STRUCTURED_OUTPUT_MODE` | `auto` | `auto` · `json_schema` · `json_object` |
| `LLM_TEMPERATURE` | `0` | Planning should be as repeatable as the provider allows |
| `LLM_MAX_OUTPUT_TOKENS` | `2000` | Per call |
| `LLM_REQUEST_TIMEOUT_SECONDS` | `60` | Per HTTP call, capped by the remaining turn time |
| `LLM_MAX_RETRIES` | `2` | Transient errors only |
| `LLM_CONTEXT_BUDGET_TOKENS` | `12000` | Upper bound for prompt assembly |
| `LLM_DAILY_TOKEN_BUDGET` | `0` (unlimited) | Global shared-budget guard (demo); per-owner caps in Phase 7 |
| `LLM_CONTEXT_ALLOW_CATEGORY_VALUES` | `false` | Q6: when `false`, no raw categorical values are ever sent |
| `CONVERSATION_MAX_MESSAGE_CHARS` | `4000` | User message limit (422 above) |
| `CONVERSATION_MAX_ASSISTANT_MESSAGE_CHARS` | `12000` | These six limits and where they apply: [M3.1 design](../PHASE_03_M3_1_DESIGN.md) §4.5 |
| `CONVERSATION_MAX_PAYLOAD_BYTES` | `131072` | Message payload and conversation state, as UTF-8 JSON |
| `CONVERSATION_MAX_CANDIDATE_VALUES` | `6` | Category values offered per clarification question |
| `CONVERSATION_MAX_CANDIDATE_VALUE_CHARS` | `120` | Longer values are not offered |
| `CONVERSATION_MAX_CITED_CELLS` | `48` | Per findings message |
| `CONVERSATION_MAX_CITED_VALUE_CHARS` | `200` | Longer text is shortened and marked |
| `CONVERSATION_MAX_CLARIFICATION_ROUNDS` | `2` | Then proceed with stated assumptions |
| `CONVERSATION_MAX_PLAN_STEPS` | `5` | Per plan |
| `CONVERSATION_MAX_LLM_CALLS_PER_TURN` | `8` | Hard stop on generation attempts, repairs included |
| `CONVERSATION_TURN_TIMEOUT_SECONDS` | `120` | Wall-clock budget per turn |
| `CONVERSATION_TURN_LEASE_GRACE_SECONDS` | `30` | Lease = turn deadline + grace |
| `MAX_CONCURRENT_CONVERSATION_TURNS` | `4` | Per process; above → 503 + `Retry-After` |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` / `DB_POOL_TIMEOUT_SECONDS` | `5` / `10` / `5` | M3.2, application-level pool (Q10) |

### 5.2 Agent workflow (`services/agent`)

A LangGraph `StateGraph` is compiled once per process with injected
dependencies (provider, tool executor, cancellation probe, settings). Each
**turn** (one user message, or one set of clarification answers) runs the
graph from `START` to `END`. State between turns lives in application tables
(Q1), so there is no checkpointer.

LLM nodes: `understand_message`, `plan_analysis` and `interpret_results`.
Repairs and retries reuse these nodes. All other nodes are deterministic code.

### 5.3 Ownership (`services/ownership.py`) — Q19

```python
class OwnerContext(BaseModel):
    kind: Literal["guest", "user"]
    guest_id: UUID | None      # exactly one of guest_id / user_id is set
    user_id: UUID | None

def resolve_owner(request) -> OwnerContext: ...                    # Phases 3–6: fixed LOCAL_GUEST_ID (M3.1-D8)
def can_access_dataset(owner, dataset) -> bool: ...                # Phase 3: pass-through (datasets have no owner yet)
def can_access_conversation(owner, conversation) -> bool: ...      # owner columns must match
```

- Every conversation route runs both checks independently. A failure returns
  **404**, so the response does not reveal that the resource exists.
- **Phases 3–6 use one fixed guest owner.** This gives no isolation and is
  acceptable only because the application stays private until Phase 7. Isolated
  guest credentials, authentication and dataset owners are required before
  public deployment.
- **Claiming (designed now, built in Phase 7):**
  - A signed-in user presents the guest token.
  - In one transaction, the server sets `owner_user_id = user` and
    `owner_guest_id = NULL` on every dataset and conversation owned by that
    guest, then marks the guest session claimed.
  - Repeating the claim as the same user is a no-op; a claim by a different
    user returns 409.
  - Analysis records inherit their owner through their dataset or
    conversation, so they need no owner columns.

---

## 6. LangGraph Workflow

### 6.1 Graph

```mermaid
flowchart TD
  S([START: turn]) --> LC[load_turn_context<br/><i>deterministic</i>]
  LC --> U[understand_message<br/><b>LLM</b> → IntentAssessment]

  U -->|out_of_scope / smalltalk / help| DR[compose_direct_reply]
  U -->|material ambiguity AND rounds &lt; max| CQ[build_clarification<br/><i>deterministic</i>]
  U -->|explain_previous AND evidence exists| IN
  U -->|ready_to_plan OR rounds exhausted| PL[plan_analysis<br/><b>LLM</b> → AnalysisPlan]

  CQ -->|valid questions| CW([END · awaiting_clarification])
  CQ -->|no material questions left| PL

  PL --> VP[validate_plan<br/><i>deterministic + value matching</i>]
  VP -->|valid| PP[persist_plan<br/><i>commit; visible to client</i>]
  VP -->|unmatched filter value| CQ
  VP -->|invalid AND repairs &lt; 2| PL
  VP -->|invalid AND repairs exhausted| FL[compose_failure]

  PP --> EX[execute_plan<br/><i>ToolExecutor → submit_analysis</i>]
  EX -->|≥ 1 step completed| IN[interpret_results<br/><b>LLM</b> → Findings]
  EX -->|all steps failed| FL

  IN --> VF[verify_findings<br/><i>deterministic</i>]
  VF -->|unsupported claims AND retry left| IN
  VF -->|verified, or retry used: drop unsupported| CA[compose_answer]

  DR --> E([END])
  CA --> E
  FL --> E

  PP -. cancel requested .-> CX[compose_cancelled]
  EX -. cancel requested .-> CX
  CX --> E
  LC -. error .-> ER[handle_error]
  U -. error .-> ER
  PL -. error .-> ER
  IN -. error .-> ER
  ER --> E
```

**Errors.** Each node runs inside a wrapper that catches the typed errors and
sets `state.error`, so the conditional edge goes to `handle_error`. The errors
caught are `LLMError`, budget/deadline/call-count limits and
`ToolExecutionError`.

**Cancellation.** The wrapper also checks for cancellation before every LLM
node, and the executor checks between steps. A requested cancellation sets
`state.cancelled`, which routes to `compose_cancelled` (section 6.5).

**Loop guard.** `recursion_limit` is set just above the longest legal path, so
a routing bug cannot loop forever. The longest legal path is one value
clarification, two plan repairs and one interpret retry, about 16 steps.

### 6.2 Node responsibilities

| Node | Kind | Input → Output | Notes |
|---|---|---|---|
| `load_turn_context` | code | conversation → `DatasetContext`, bounded history, pending clarification, prior evidence | Fails with `DatasetNotReadyError` if the dataset is not `PROFILED` |
| `understand_message` | LLM | message + context + history → `IntentAssessment` | Intent: `new_objective`, `refine`, `follow_up`, `clarification_answer`, `explain_previous`, `out_of_scope`, `smalltalk`, `help`. Also extracts the objective, candidate column refs, user-stated values, ambiguities (each with a materiality reason) and `skip_requested` |
| `build_clarification` | code | ambiguities or unmatched values → `ClarificationRequest` | ≤ 3 questions. Value options come from code (`match_values`) and are shown to the user only |
| `plan_analysis` | LLM | objective + context + answers (+ issues on repair) → `AnalysisPlan` | Steps use the `AnalysisRequest` schema, including the M4 extensions |
| `validate_plan` | code | plan → `ValidatedPlan` or issues | Section 9.3 |
| `persist_plan` | code | validated plan → `analysis_plans` row + `pending` `tool_invocations` | Committed before execution (Q4), so the plan is visible through `GET …/turns/{id}` |
| `execute_plan` | code | validated plan → `StepOutcome[]` | Steps run in order, checking cancellation and the deadline before each one. A failed step is recorded and the next still runs |
| `interpret_results` | LLM | objective + `StepEvidence[]` → `Findings` | Every finding must cite evidence (section 11) |
| `verify_findings` | code | findings + evidence → `VerificationReport` | Numbers, references, comparison direction, causal wording |
| `compose_answer` | code | verified findings → assistant messages | Templated, no LLM. Adds limitations and "Operations run" |
| `compose_direct_reply` | code | intent → templated reply | LLM text is not passed through unchecked |
| `compose_cancelled` | code | completed steps → notice message | No LLM call. Lists completed steps with links to their results |
| `compose_failure` / `handle_error` | code | error → user-safe message | The conversation stays usable |

### 6.3 Transition conditions

| From | Condition | To |
|---|---|---|
| `understand_message` | `intent ∈ {out_of_scope, smalltalk, help}` | `compose_direct_reply` |
| `understand_message` | `intent = explain_previous` and earlier turns produced evidence | `interpret_results` (no new computation) |
| `understand_message` | material ambiguities, `skip_requested = false`, `rounds < CONVERSATION_MAX_CLARIFICATION_ROUNDS` | `build_clarification` |
| `understand_message` | otherwise | `plan_analysis` (unresolved ambiguities become `assumptions`) |
| `build_clarification` | ≥ 1 valid question | `END` (conversation `awaiting_clarification`) |
| `build_clarification` | none valid | `plan_analysis` |
| `validate_plan` | valid | `persist_plan` |
| `validate_plan` | a filter value has no exact or case-insensitive match, and rounds remain | `build_clarification` (value question) |
| `validate_plan` | invalid, `plan_attempts < 3` | `plan_analysis` (repair, with issues) |
| `validate_plan` | invalid, attempts exhausted | `compose_failure` |
| `persist_plan` | cancel requested | `compose_cancelled` (no step runs) |
| `persist_plan` | otherwise | `execute_plan` |
| `execute_plan` | cancel observed between steps | `compose_cancelled` |
| `execute_plan` | ≥ 1 step `completed` | `interpret_results` |
| `execute_plan` | all steps failed | `compose_failure` |
| `verify_findings` | issues and `interpret_attempts < 2` | `interpret_results` (with issues) |
| `verify_findings` | otherwise | `compose_answer` (unverified findings dropped and counted) |
| any | `state.error` set | `handle_error` |

### 6.4 Turn state (`TurnState`, in memory for one turn)

```python
class TurnState(TypedDict, total=False):
    conversation_id: UUID; dataset_id: UUID; turn_id: UUID; owner: OwnerContext
    input_kind: Literal["message", "clarification_answer"]
    user_text: str
    answers: list[ClarificationAnswer]
    context: DatasetContext
    history: list[HistoryEntry]                 # bounded, code-built summaries of earlier turns
    prior_evidence: list[StepEvidence]          # bounded, from earlier turns
    pending_clarification: ClarificationRequest | None
    clarification_rounds: int
    assessment: IntentAssessment | None
    plan: AnalysisPlan | None; plan_id: UUID | None
    plan_issues: list[PlanIssue]; plan_attempts: int
    step_outcomes: list[StepOutcome]
    findings: Findings | None; verification: VerificationReport | None
    interpret_attempts: int
    outputs: list[AssistantOutput]
    llm_calls: int; deadline: float
    cancelled: bool
    error: TurnError | None
```

### 6.5 Cancellation (Q20)

| When the cancel is observed | Effect |
|---|---|
| Before the graph starts (just after the lease is taken) | Turn → `cancelled`; no LLM call, no plan |
| Before an LLM call | That call is not made; turn → `cancelled` |
| After `persist_plan`, before `execute_plan` | No step runs; all steps → `cancelled`; plan → `cancelled` |
| Between steps | No further step starts; remaining steps → `cancelled`; plan → `partially_completed`; completed analysis records are kept |
| While a DuckDB step runs | **Not interrupted.** The step finishes or reaches `ANALYSIS_QUERY_TIMEOUT_SECONDS`; its record is kept; then the runner stops |
| While an LLM call is in flight | Not aborted. Its output is discarded |
| After the last check but before the answer is saved | The flag is checked again when saving: turn → `cancelled`, answer discarded (M3.1-D10) |
| After the turn finished | No change; the response reports the final status |

The checks read `conversation_turns.cancel_requested_at` in a short query. A
cancelled turn produces one `notice` message: "Cancelled — N of M steps had
completed", with links to their results. There is no interpretation.

### 6.6 What this agent cannot do

It cannot:

- pick operations outside the registry;
- choose a dataset (the server binds it from the conversation);
- change data or make network or file requests;
- see raw category values by default;
- run more than `CONVERSATION_MAX_PLAN_STEPS` steps;
- call the LLM more than `CONVERSATION_MAX_LLM_CALLS_PER_TURN` times;
- continue past the turn deadline;
- calculate: numbers come only from the engine or from code.

---

## 7. Data Flow and Persistence

### 7.1 One turn

```mermaid
sequenceDiagram
  autonumber
  participant UI as Assistant tab
  participant API as POST /conversations/{id}/messages
  participant T as turns.run_turn
  participant DB as PostgreSQL
  participant G as LangGraph
  participant LLM as LLMProvider (Groq)
  participant R as records.submit_analysis

  UI->>API: {content, client_message_id}
  API->>T: run_turn(owner, ...)
  T->>DB: recover stale turn if lease expired — short TX
  T->>DB: accept turn (pending), claim it (running, lease) + user message — one short TX<br/>(unique client_message_id, one active turn per conversation)
  T->>G: invoke(TurnState) — no DB transaction held
  G->>LLM: understand → IntentAssessment
  G->>LLM: plan → AnalysisPlan
  G->>DB: persist plan + pending tool_invocations — commit
  UI-->>DB: (parallel) GET /conversations/{id}/turns/{turn_id} → plan, progress
  G->>R: step 1..n (cancel check before each, own short TXs)
  R->>DB: analysis_records (origin=assistant, conversation_id) running → completed/failed
  G->>LLM: interpret → Findings
  G-->>T: final TurnState
  T->>DB: assistant messages, plan status, turn completed, conversation state — one TX
  T-->>API: TurnResponse
  API-->>UI: 200
```

`llm_usage_daily` reservations and their closing updates, `llm_calls` rows and
`tool_invocations` updates are written **as they happen**, each in its own
short transaction. A crash therefore still leaves an audit trail. As in
Phase 2, no transaction stays open while the LLM or DuckDB runs.

### 7.2 Tables (created in M3.2; one Alembic migration)

Summary. Constraints, indexes, delete rules and size limits are specified in
[PHASE_03_M3_1_DESIGN.md](../PHASE_03_M3_1_DESIGN.md) §3, which takes precedence.

Application tables are the **only** durable state (Q1). Results are stored
once, in `analysis_records`, and referenced everywhere else (Q7).

```mermaid
erDiagram
  datasets ||--o{ conversations : "ON DELETE CASCADE"
  datasets ||--o{ analysis_records : "ON DELETE CASCADE"
  conversations ||--o{ conversation_turns : "CASCADE"
  conversations |o--o{ analysis_records : "conversation_id CASCADE (assistant only)"
  conversation_turns ||--o{ conversation_messages : "CASCADE"
  conversation_turns ||--o| analysis_plans : "CASCADE"
  conversation_turns ||--o{ llm_calls : "CASCADE"
  analysis_plans ||--o{ tool_invocations : "CASCADE"
  analysis_records |o--o| tool_invocations : "SET NULL (analysis_record_id)"
  analysis_plans {
    uuid id PK
    uuid conversation_id FK "unique with id"
    uuid turn_id FK "unique"
  }
  analysis_records {
    uuid id PK
    uuid dataset_id FK
    uuid conversation_id FK "NULL if manual; unique with id"
  }
  tool_invocations {
    uuid id PK
    uuid conversation_id FK "in both composite keys"
    uuid plan_id FK
    uuid analysis_record_id FK "nullable, unique"
  }
```

**`conversations`**

| Column | Type | Notes |
|---|---|---|
| id | UUID PK | |
| dataset_id | UUID FK → datasets ON DELETE CASCADE, indexed | Bound at creation; never chosen by the LLM |
| owner_guest_id | UUID NULL, indexed | Q19 |
| owner_user_id | UUID NULL, indexed | Q19; references the Phase 7 auth user id (FK added then) |
| — | CHECK | `(owner_guest_id IS NULL) <> (owner_user_id IS NULL)`: exactly one owner |
| title | VARCHAR(200) NULL | First user message, truncated (no LLM call) |
| status | VARCHAR(30) | `idle` · `awaiting_clarification` · `processing`; updated with turn transitions |
| state | JSONB | Small working state: `pending_clarification`, `clarification_rounds`, `objective`, `assumptions`, `last_plan_id`, `context_fingerprint`, `state_version` |
| provider / model | VARCHAR NULL | Of the latest accepted turn, for display; NULL until then |
| last_seq / last_turn_no | INTEGER | Sequence allocation |
| — | UNIQUE | `(id, dataset_id)`, the target of the `analysis_records` FK |
| created_at / updated_at / last_message_at | timestamptz (`UTCDateTime`) | |

**`conversation_turns`** (Q14, Q20)

| Column | Type | Notes |
|---|---|---|
| id | UUID PK | |
| conversation_id | UUID FK CASCADE | |
| turn_no | INTEGER | Unique `(conversation_id, turn_no)` |
| input_kind | VARCHAR(30) | `message` · `clarification_answer` |
| client_message_id | VARCHAR(64) | Unique `(conversation_id, client_message_id)`: idempotency |
| request_fingerprint | CHAR(64) | SHA-256 of the normalised input; detects the same id with different content |
| status | VARCHAR(20) | `pending` · `running` · `completed` · `failed` · `cancelled` |
| outcome | VARCHAR(30) NULL | `answer` · `clarification` · `direct_reply` · `failure` · `cancelled` |
| current_node | VARCHAR(40) NULL | Progress for polling |
| steps_total / steps_completed | SMALLINT | Progress for polling |
| lease_expires_at | timestamptz | Claim time `+ CONVERSATION_TURN_TIMEOUT_SECONDS + grace`, by the database clock |
| cancel_requested_at | timestamptz NULL | Set by the cancel endpoint; idempotent |
| error_code | VARCHAR(40) NULL | e.g. `interrupted`, `timeout`, `llm_unavailable` |
| created_at / started_at / finished_at | timestamptz | |
| — | Partial unique index | `(conversation_id) WHERE status IN ('pending','running')`: one active turn per conversation |
| — | UNIQUE | `(id, conversation_id)`, the target of the composite FKs below |

Turn status transitions:

```
(insert) pending ─► running ─┬─► completed   outcome answer | clarification | direct_reply
            │                ├─► failed      error_code set (incl. interrupted on stale lease)
            │                └─► cancelled   cancel observed, or a stale turn with cancel_requested_at
            └─► cancelled | failed           cancelled or expired before it was claimed
```

All three outcomes are terminal. In Phase 3 a turn is accepted and claimed in
one transaction, so `pending` is never visible to clients. The conversation is
`processing` while an active turn exists. When the turn ends, it becomes
`awaiting_clarification` if `state.pending_clarification` is set, otherwise
`idle`.

**`conversation_messages`**

| Column | Type | Notes |
|---|---|---|
| id | UUID PK | |
| conversation_id, turn_id | UUID | Composite FK → `conversation_turns (id, conversation_id)` CASCADE |
| seq | INTEGER | Unique `(conversation_id, seq)` |
| role | VARCHAR(20) | `user` · `assistant` |
| kind | VARCHAR(30) | `text` · `clarification_request` · `clarification_answer` · `plan` · `findings` · `notice` · `error` |
| content | TEXT | Plain text, shown as-is (no HTML); size CHECK |
| payload | JSONB NULL | Questions/options; answers; plan summary + `plan_id`; verified findings with provenance (§11.4); size CHECK. Never datasets, previews or full results |
| created_at | timestamptz | |

**`analysis_plans`**

| Column | Type | Notes |
|---|---|---|
| id | UUID PK | |
| conversation_id, turn_id | UUID | Composite FK → turns CASCADE; `turn_id` unique: at most one plan per turn |
| objective | TEXT | |
| plan | JSONB | Validated `AnalysisPlan` |
| status | VARCHAR(30) | `validated` · `executing` · `completed` · `partially_completed` · `failed` · `cancelled` · `rejected` |
| validation_issues | JSONB NULL | Last failed validation (audit) |
| prompt_version | VARCHAR(20) | |
| — | UNIQUE | `(id, conversation_id)`, the target of the `tool_invocations` FK |
| created_at / updated_at | timestamptz | |

**`tool_invocations`**

| Column | Type | Notes |
|---|---|---|
| id | UUID PK | |
| conversation_id | UUID NOT NULL | In both composite FKs, so plan, invocation and record share one conversation |
| plan_id | UUID | Composite FK `(plan_id, conversation_id)` → `analysis_plans (id, conversation_id)` CASCADE |
| step_no / step_id | SMALLINT / VARCHAR(20) | Order; `s1`… Each unique per plan |
| tool_name | VARCHAR(50) | Registry name, e.g. `analysis.aggregate` |
| arguments | JSONB | Validated request (`model_dump(mode="json")`) |
| status | VARCHAR(20) | `pending` · `running` · `completed` · `failed` · `cancelled` |
| analysis_record_id | UUID NULL, unique | Composite FK `(analysis_record_id, conversation_id)` → `analysis_records (id, conversation_id)` `ON DELETE SET NULL (analysis_record_id)`. The result lives there; **not duplicated** |
| error_code / error_message | VARCHAR / TEXT | User-safe |
| started_at / finished_at / duration_ms | | |

**`llm_calls`** (audit; **no prompt or response content**)

| Column | Type | Notes |
|---|---|---|
| id | UUID PK | |
| conversation_id, turn_id | UUID | Composite FK → turns CASCADE |
| purpose | VARCHAR(40) | Node name |
| provider / model | VARCHAR | |
| prompt_version | VARCHAR(20) | |
| structured_mode | VARCHAR(20) | `json_schema` · `json_object` |
| context_manifest | JSONB NULL | Which context items were sent (column refs, flags, reason codes; never values) |
| input_tokens / output_tokens | INTEGER | `usage_estimated` bool |
| latency_ms / attempts / requests | INTEGER / SMALLINT / SMALLINT | One row per logical call; attempts include the repair, requests include retries |
| status / error_code | VARCHAR | Error class only |
| created_at | timestamptz | |

**`llm_usage_daily`** (budget; not a conversation artefact, Q17)

| Column | Type | Notes |
|---|---|---|
| usage_date | DATE | PK. UTC day |
| scope | VARCHAR(20) | PK. `global` (enforced) and `guest` (recorded) in Phase 3; `user` in Phase 7 |
| scope_id | UUID NOT NULL | PK. Nil UUID for `global`. A NULL here would make every upsert add a row |
| input_tokens / output_tokens | BIGINT | Actual usage |
| retained_tokens | BIGINT | Reservations whose real usage is unknown |
| reserved_tokens | BIGINT | Requests in flight |
| calls / http_requests | INTEGER | Logical calls / HTTP attempts including retries and repairs |

It has no foreign keys. Each HTTP request is **reserved** atomically before it
is sent, then closed once:

- **settled** with actual usage;
- **released** if it never reached the provider;
- **retained** if the usage is unknown. This includes HTTP errors, which are
  not assumed to be free.

This happens in its own transaction, separate from `llm_calls`.

**`analysis_records` — additive changes (Q7):**

| Column | Type | Notes |
|---|---|---|
| origin | VARCHAR(20) NOT NULL, server default `manual` | `manual` · `assistant`; existing rows become `manual` |
| conversation_id | UUID NULL, indexed | Set only for assistant analyses. Composite FK `(conversation_id, dataset_id)` → `conversations (id, dataset_id)` CASCADE |
| — | CHECK | `(origin = 'assistant') = (conversation_id IS NOT NULL)` |
| — | UNIQUE | `(id, conversation_id)`, the target of the `tool_invocations` FK |

On SQLite (main test suite only) the invocation → record FK covers
`analysis_record_id` alone, because SQLite cannot set a single column of a
composite key to NULL. Tests of wrong record links therefore run on PostgreSQL
([M3.1 design §3.9](../PHASE_03_M3_1_DESIGN.md#39-provenance-integrity-d6-corrected)).

`records.submit_analysis` gains optional `origin` and `conversation_id`
arguments. The analysis API's list and detail responses gain the two fields
(additive).

### 7.3 Provenance chain (Q7)

```
conversation ─► conversation_turn ─► analysis_plan ─► tool_invocation ─► analysis_record (result)
     │                 │                                                       ▲
     │                 └─► conversation_messages (findings payload: refs → tool_invocation / record / cell)
     └──────────────────────── analysis_records.conversation_id (ownership + deletion) ─┘
```

- From a result: `analysis_records.conversation_id` gives the conversation,
  and `tool_invocations.analysis_record_id` gives the step, plan and turn.
- From a finding: the message payload stores
  `{tool_invocation_id, analysis_record_id, step_id, row, column}` per
  reference.
- Full results exist only in `analysis_records.result`. Evidence and findings
  store bounded excerpts and references, not copies of results.

### 7.4 Idempotency, leases and recovery (Q14)

**Starting a turn**, in one short transaction:

1. Lock the conversation row (`FOR NO KEY UPDATE`).
2. Recover a stale active turn, if any (below).
3. Insert the turn and the user message, and claim the turn (`running`, with a
   lease).

A stored result for the same `client_message_id` is returned before provider
availability or capacity is checked.

The unique and partial-unique constraints decide what happens next:

| Situation | Response |
|---|---|
| Same `client_message_id`, same fingerprint, turn finished | 200 with the stored `TurnResponse`, rebuilt from that turn's messages |
| Same `client_message_id`, same fingerprint, turn active | 409 `turn_in_progress` with the `turn_id` |
| Same `client_message_id`, different fingerprint | 422 |
| A different turn is active | 409 `turn_in_progress` |

**Deadline.** The runner never starts an LLM call or a step that cannot finish
before the deadline. A step needs `ANALYSIS_QUERY_TIMEOUT_SECONDS` plus a
margin, and an LLM call's timeout is capped by the remaining time. The lease
(deadline plus grace) covers normal overruns, and a runner that outlives it is
stopped by the status check on every write. The exact time rules are in the
[M3.1 design](../PHASE_03_M3_1_DESIGN.md) §5.1.

**Stale-turn recovery.** It runs on any request that touches the conversation
(a new turn, `GET` conversation, `GET` turn, cancel, delete). If the
conversation has an active turn whose `lease_expires_at < now`:

- The turn becomes `failed` (`error_code = interrupted`), or `cancelled` if a
  cancel had been requested.
- Its `pending`/`running` tool invocations become `failed` or `cancelled`, and
  the plan becomes `failed` or `partially_completed`.
- **The conversation's assistant-origin analysis records still `running` become
  `failed`** ("interrupted"). Only one turn can be active, so they belong to it. Manual records keep the Phase 2 limitation.
- A `notice` message is added.
- The conversation status is recomputed from `state`. A pending clarification
  survives, because `state` is written only when a turn commits.

**No mid-turn replay.** The user resends. Completed analyses remain available.

### 7.5 History, deletion, retention

- **History:** messages are paged by `seq`. Plans and evidence link to results
  through the existing `GET /analyses/{id}`.
- **Context for the next turn:** the last *N* turns, summarised by code
  (objective, plan step summaries, verified findings) and bounded by tokens.
  Raw earlier prompts are never replayed.
- **Deleting a conversation (Q17):** 409 while a live turn runs. Otherwise one
  transaction cascades to turns, messages, plans, invocations, `llm_calls` and
  the conversation's assistant analysis records. Manual records and
  `llm_usage_daily` are untouched.
- **Deleting a dataset:** cascades to its conversations, and through them to
  everything above, and to all its analysis records. A turn running at that
  moment fails its next write and stops, as Phase 2 analyses already do (409
  semantics).
- **Deleting one assistant analysis record** is allowed; the invocation link
  becomes NULL (M3.1-D9).
- **Migration downgrade** is refused while any conversation or assistant record
  exists (M3.1-D12).
- **Retention:** none in Phase 3. Phase 7 scheduled cleanup.

---

## 8. Dataset Context (Q6)

### 8.1 `DatasetContext` (built by code from `profile_summary`; no file read)

```python
class ColumnContext(BaseModel):
    ref: str                      # stable "c0", "c1", … (accepted by the validator)
    name: str                     # sanitised display form; exact name kept server-side
    logical_type: Literal["numeric", "categorical", "text", "boolean", "datetime"]
    missing_pct: float            # rounded to 1 dp
    unique_count: int
    numeric: NumericSummary | None        # mean/median/std/min/max/q1/q3, 4 significant digits
    date_range: tuple[str, str] | None    # datetime columns: min/max date
    category_values: list[str] | None     # None by default; see 8.3
    allowed_operations: list[str]

class DatasetContext(BaseModel):
    dataset_label: str            # "Dataset (CSV, 1 240 rows × 12 columns)"; filename omitted
    row_count: int; column_count: int
    duplicate_rows: int; missing_pct: float
    columns: list[ColumnContext]
    quality_warnings: list[WarningContext]   # type, column ref, severity (templated text)
    operations: OperationCatalog             # operations + extensions + limits from Settings
    fingerprint: str                         # hash of the profile; detects stale context
    manifest: ContextManifest                # what was included and why (stored in llm_calls)
```

### 8.2 Default content and bounds

- **Included by default:** metadata and profile statistics only.
- **Excluded by default:** raw categorical values (`top_values`), preview
  rows, sample rows and file contents.
- **Token budget:** when the serialised context exceeds about 50% of
  `LLM_CONTEXT_BUDGET_TOKENS`, fields are removed in this order:
  1. numeric quartiles;
  2. columns not mentioned in the objective or history, which are kept as
     name and type only.

  Column names and types are never removed.
- Prior results enter as bounded `StepEvidence` (section 11), never as full
  results.

### 8.3 Values: user input, deterministic matching, optional samples

- **Filter values come from the user.** The LLM copies values the user
  typed, or that the user selected in a clarification. These are user input,
  not dataset context.
- **`match_values(column, candidates)` (M4, deterministic).** A parameterised
  query checks each candidate against the column:
  - an exact match is used as-is;
  - otherwise, a single case-insensitive or trimmed match is used, and the
    plan states it as an assumption;
  - otherwise, the result is a clarification. Its options are the column's
    most frequent values, fetched by code, **shown to the user and never sent
    to the LLM**.

  The option the user picks reaches the plan by option id. Code substitutes
  the value.
- **Optional samples** (Q6) need all of the following:
  1. `LLM_CONTEXT_ALLOW_CATEGORY_VALUES=true` (operator decision; default
     `false`).
  2. A deterministic rule with a reason code. The only Phase 3 rule is
     `objective_references_column_values`: the user's objective names a
     categorical column and its values are needed to interpret it.
  3. Bounds: at most 3 columns, at most 5 values per column, each at most
     40 characters, sanitised; never text columns.
  4. A record in `context_manifest`: column refs and reason codes, never the
     values.

### 8.4 Prompt-injection defences (dataset content is untrusted)

Column names, values, the filename and user messages are all treated as
untrusted. The defences are layered:

1. **Isolation.** System prompts are fixed, versioned constants. Untrusted
   content appears only inside tagged JSON blocks (`DATASET_CONTEXT`,
   `EVIDENCE`), which the system prompt declares to be data, never
   instructions.
2. **Sanitising.** The sanitiser:
   - strips control and zero-width characters;
   - collapses whitespace;
   - caps lengths;
   - escapes delimiter tags.

   Instruction-like names ("ignore previous", "system:", URLs) are flagged
   `suspicious` and logged by column ref, never by value.
3. **No power to abuse.** The LLM's only "actions" are a closed set of
   read-only operations on the server-bound dataset. Each is re-validated by
   the Phase 2 allow-lists, and column names must match exactly. It cannot
   reach URLs, files, other datasets, SQL or code.
4. **Output checks.** Findings must cite evidence and are verified
   (section 11). Text is rendered plain, with no HTML and no auto-linking.
5. **Visibility.** Dataset-derived values are shown in the UI as data (quoted,
   monospace).
6. **Minimisation.** No raw values by default (8.2).

---

## 9. Deterministic Tool Integration

### 9.1 Boundary: in-process service calls

`ToolExecutor` calls
`records.submit_analysis(db, dataset_id, request, origin="assistant", conversation_id=…)`
directly, never over HTTP. This gives it the same validation, concurrency
slots, timeouts, result caps and persistence as a manual analysis. It gets
typed exceptions, and needs no second auth or CORS path.

### 9.2 Registry (allow-list)

| Tool | Schema | Backed by |
|---|---|---|
| `analysis.filter` | `FilterRequest` | `submit_analysis` |
| `analysis.sort` | `SortRequest` | `submit_analysis` |
| `analysis.aggregate` | `AggregateRequest` (+ M4: `filters`, `time_bucket` on a datetime group-by column: `month` · `quarter`) | `submit_analysis` |
| `analysis.describe` | `DescribeRequest` (+ M4: `filters`) | `submit_analysis` |
| `analysis.correlate` | `CorrelateRequest` (+ M4: `filters`) | `submit_analysis` |

`match_values` is internal to plan validation and clarification. The LLM
cannot call it. New tools are added only in code, with a schema, a validator
and tests.

**M4 engine extensions (Q5).** They are additive and optional in the request
schema, so existing requests are unchanged:

- `filters` reuses `FilterCondition` and the condition builder with AND
  semantics, with the same limits as `filter`.
- `time_bucket` applies `date_trunc('month'|'quarter', column)` through the
  query builder to one datetime group-by column. The output column is labelled
  by code, e.g. `order_date_month`.
- `API_SPECIFICATION.md` and the analysis tests are updated in M4.

### 9.3 Analysis plan schema

```python
class PlanStep(BaseModel):
    step_id: str = Field(pattern=r"^s[1-9][0-9]?$")
    purpose: str = Field(max_length=200)
    request: AnalysisRequest                           # discriminated union, incl. M4 extensions

class AnalysisPlan(BaseModel):
    objective: str = Field(max_length=500)
    goal_type: Literal["summarize", "compare_groups", "relationship",
                       "subset", "rank", "distribution", "trend"]
    steps: list[PlanStep] = Field(min_length=1, max_length=10)   # Settings caps lower (5)
    assumptions: list[str] = Field(default_factory=list, max_length=5)
    out_of_scope_notes: list[str] = Field(default_factory=list, max_length=3)
```

Validation (`plan_validation.py`, all code, before any execution):

1. Pydantic parse: shape, enums, lengths, structural ceilings.
2. Step count ≤ `CONVERSATION_MAX_PLAN_STEPS`; unique `step_id`s; no duplicate
   requests.
3. Column refs resolve to exact names that exist in the profile.
4. `validate_analysis_request(request, profile, settings)` for every step:
   the same type, operator, function, value and limit checks as the API.
5. Filter values on categorical or text columns go through `match_values`
   (8.3).
6. Plan-level checks:
   - `goal_type` agrees with the operations;
   - `trend` needs a `time_bucket`;
   - `relationship` needs `correlate` or a grouped aggregate.
7. Failures become `PlanIssue{step_id, code, message}`. There are at most 2
   repairs; value mismatches go to clarification instead.

### 9.4 Execution, errors, limits, audit

- `persist_plan` creates one `pending` invocation per step.
- Steps run in order with no dependencies between them. Before each step the
  executor checks cancellation, the remaining turn time and slot capacity.
- Each step:
  1. calls `submit_analysis`, which creates the record, links it to the
     invocation and sets the invocation to `running` in one transaction, so a
     crash cannot leave an unlinked record;
  2. sets `completed` or `failed`, with a code and a user-safe message.
- Error codes:

  | Code | Phase 2 cause |
  |---|---|
  | `invalid_request` | `QueryBuilderError` |
  | `dataset_not_ready` | dataset not ready |
  | `data_load_failed` | `DatasetLoadError` |
  | `timeout` | `AnalysisTimeoutError` |
  | `execution_failed` | execution error |
  | `capacity` | `AnalysisCapacityError` (one short wait-and-retry within the deadline) |

- **Limits per turn:** `CONVERSATION_MAX_PLAN_STEPS` analyses, each bounded by
  the engine limits, with the turn deadline over all of them.
- **Audit:** turn, plan, invocation, `analysis_records` and `llm_calls` rows
  together show what was asked, which operations ran with which validated
  arguments, and what each returned.

---

## 10. Clarification Workflow

### 10.1 Schemas

```python
class ClarificationOption(BaseModel):
    id: str                                    # "o1"…
    label: str = Field(max_length=120)
    column_ref: str | None = None              # when the option is a column
    value_token: str | None = None             # code-issued handle for a data value (8.3)

class ClarificationQuestion(BaseModel):
    id: str                                    # "q1"…
    topic: Literal["metric", "time_window", "dimension", "segment",
                   "goal", "column_ambiguity", "value_match", "definition"]
    question: str = Field(max_length=200)
    why_it_matters: str = Field(max_length=200)
    kind: Literal["single_choice", "multi_choice", "free_text"]
    options: list[ClarificationOption] = Field(default_factory=list, max_length=6)
    default_assumption: str = Field(max_length=200)

class ClarificationRequest(BaseModel):
    id: UUID; round: int
    objective_summary: str = Field(max_length=300)
    questions: list[ClarificationQuestion] = Field(min_length=1, max_length=3)

class ClarificationAnswer(BaseModel):
    question_id: str
    option_ids: list[str] = Field(default_factory=list, max_length=6)
    text: str | None = Field(default=None, max_length=500)
    skipped: bool = False
```

### 10.2 Rules

- **Ask only when it matters.** A question is kept only if it meets all of
  these:
  - its topic is from the closed list;
  - it has at least 2 options that would lead to different plans, or it is
    free text for a definition;
  - it has a `default_assumption`.

  Answers derivable from the profile are never asked. For example, when there
  is one numeric column, the metric is known.
- **At most** 3 questions per round and
  `CONVERSATION_MAX_CLARIFICATION_ROUNDS` rounds.
- **Skipped** when:
  - the request is already specific;
  - the user says "just run it";
  - a follow-up can reuse the previous plan's parameters;
  - the round limit is reached.

  In each case the defaults become displayed `assumptions`.
- **Value questions** (`value_match`) are built entirely by code from
  `match_values`. The options' labels are data values shown to the user. The
  LLM sees only the `value_token` the user chose, which code resolves.
- **Persistence:**
  - A `clarification_request` message and
    `conversations.state.pending_clarification`.
  - Answers are a `clarification_answer` message on a new turn, with its own
    `client_message_id`.
  - Free text while questions are pending is passed to `understand_message`,
    which decides whether it answers the questions or changes the objective.

### 10.3 Example

*"Analyze our sales data and identify what is affecting revenue."* The dataset
has `revenue`, `net_revenue`, `region`, `channel`, `order_date` and
`discount_pct`:

| q | topic | question | options |
|---|---|---|---|
| q1 | metric | Which revenue measure should I use? | `revenue` · `net_revenue` |
| q2 | goal | What do you want to look at? | Differences between groups (region, channel) · Relationships with numeric factors (discount_pct) · Trend over time (monthly) · All |
| q3 | time_window | Limit to a period? | All data · A date range (free text) |

The plan for "All":

- `aggregate` revenue by `region`;
- `aggregate` revenue by `channel`;
- `aggregate` revenue by `order_date` (`time_bucket: month`);
- `correlate` [`revenue`, `discount_pct`].

The answer reports group differences, the monthly pattern and associations,
and says they are not causes.

---

## 11. Result Interpretation and Finding Verification (Q9)

### 11.1 Evidence given to the LLM (`StepEvidence`, built by code)

```python
class StepEvidence(BaseModel):
    step_id: str; operation: str; purpose: str; parameters: dict
    status: Literal["completed", "failed"]; error: str | None
    columns: list[str]
    rows: list[EvidenceRow]                   # bounded (below)
    row_count: int; rows_shown: int; truncated: bool
    derived: dict[str, DerivedValue]          # code-computed only: rank, share_of_total, max/min, difference
    notes: list[str]                          # e.g. "Pearson r measures linear association only"

class EvidenceRow(BaseModel):
    r: int                                    # index of the row in the STORED result
    cells: list[ResultValue]                  # numbers rounded to 6 significant digits for display
```

Bounds by operation:

| Operation | Rows shown |
|---|---|
| describe | All rows (one per column, ≤ 50) |
| aggregate | ≤ 30 groups; if there are more, the top and bottom 15 by the first aggregate, plus `row_count` |
| correlate | ≤ 12 × 12; if larger, the 20 strongest pairs by \|r\|, listed by code |
| filter, sort | `row_count` and the first 10 rows; text truncated to 60 characters |

Evidence is capped at about 40% of the context budget. Cell values are
untrusted and are sanitised as in 8.4. Because evidence comes from results
the user asked for, it may contain category labels. This is result data, not
sampled context. The LLM is told not to do arithmetic: if a comparison needs
a number that is not in the evidence or in `derived`, it must describe it
qualitatively.

### 11.2 Findings schema and evidence references

```python
class CellRef(BaseModel):
    type: Literal["cell"] = "cell"
    step_id: str; row: int; column: str         # row = stored-result index (EvidenceRow.r)
    quoted_value: ResultValue

class DerivedRef(BaseModel):
    type: Literal["derived"] = "derived"
    step_id: str; key: str; quoted_value: ResultValue

class ProfileRef(BaseModel):
    type: Literal["profile"] = "profile"
    column_ref: str | None; field: Literal["row_count", "missing_pct", "unique_count",
                                           "duplicate_rows", "mean", "min", "max"]
    quoted_value: ResultValue

EvidenceRef = Annotated[CellRef | DerivedRef | ProfileRef, Field(discriminator="type")]

class Finding(BaseModel):
    statement: str = Field(max_length=400)
    kind: Literal["observation", "comparison", "association", "data_quality"]
    evidence: list[EvidenceRef] = Field(min_length=1, max_length=6)
    confidence: Literal["low", "medium", "high"]

class Findings(BaseModel):
    summary: str = Field(max_length=600)
    findings: list[Finding] = Field(max_length=8)
    limitations: list[str] = Field(max_length=5)            # each ≤ 300 characters
    suggested_follow_ups: list[str] = Field(max_length=3)   # each ≤ 200 characters
```

**Result-cell identification.** A `CellRef` is resolved like this:

1. `step_id` gives the turn's `tool_invocations` row, and from it the
   `analysis_record_id`.
2. `row` is the index into that record's stored `result.rows`.
3. `column` must be an exact entry of `result.columns`.

Stored results are immutable, so a reference always points to the same cell.

### 11.3 Verification checks (`verify_findings`, code)

1. **Reference resolution.** Every reference resolves to a cell, a derived
   value or a profile field, and `quoted_value` equals the stored value
   (numbers compared at the quoted precision).
2. **Numeric claims.** Every number in `statement` and `summary` is extracted
   (integers, decimals, thousands separators, percentages, a leading
   currency sign). Each must match a cited value by one of:
   - equality after rounding the cited value to the claim's decimal places;
   - percentage formatting of a ratio-typed cited or derived value;
   - membership of a small allowed set: the dataset row count, a step's
     `row_count`, values in the validated step parameters (e.g. a filter
     year), and counts of findings or steps.

   Anything else is an **unsupported claim**.
3. **Comparison direction.** For `comparison` findings with a comparative
   word from a fixed vocabulary (higher, lower, more, less, largest,
   smallest, increased, decreased), code checks the direction against the
   order of the cited values.
4. **Causation.** Findings of kind `association`, findings citing a
   `correlate` step, and the `summary` must not use causal wording (`causes`,
   `drives`, `leads to`, `because of`, `results in`, `due to`, `impact of`).
   Code also adds a fixed limitation, "Correlation does not imply causation",
   whenever `correlate` ran.
5. **Truncation.** Truncated steps must appear in `limitations`; code adds
   them if missing.
6. **Rejection.** A failing finding triggers one regeneration with the
   issues. Findings that still fail are **dropped**. The answer states "N
   statements could not be verified and were removed". If every finding is
   dropped, the answer shows only the plan, the result links and the
   limitations.

### 11.4 Finding provenance

Each delivered finding is stored in the `findings` message payload with:

- `finding_id`, `statement`, `kind` and `verification: "verified"`;
- `references`: for each reference, `{type, step_id, tool_invocation_id,
  analysis_record_id, row, column + column_index | key | field, value}`, at
  most 48 per message, with text values shortened to 200 characters;
- `turn_id`, `plan_id`, the `llm_call_id` of the interpret call and its
  `prompt_version`.

The final message is assembled by code (`compose_answer`):

- the summary;
- verified findings with evidence chips, each opening the analysis record and
  highlighting the cell;
- limitations;
- "Operations run".

---

## 12. API Design (planned; implemented in M2, M3 and M5)

> **Implemented so far:** `GET /assistant/status` (M2) and the five
> conversation endpoints marked M3.4 below. The final contracts are in
> [API_SPECIFICATION.md](../API_SPECIFICATION.md). In M3.4 the conversation
> response has no pending clarification or last-plan summary; they arrive with
> the turn runner in M5.

Conventions match Phase 2:

- create and list are nested under the dataset; get and delete use a flat
  path by id;
- errors use `{"detail": ...}`;
- handlers are sync `def`;
- timestamps are UTC with a `Z` suffix;
- a malformed UUID returns 422;
- an owner mismatch returns 404;
- provider availability is checked only where inference is needed: submitting a
  message or clarification answers (M3.1-D11). Everything else works with
  `LLM_PROVIDER=disabled`.

| Method | Path | Success | Milestone |
|---|---|---|---|
| GET | `/api/v1/assistant/status` | 200 `{enabled, status: disabled\|ready\|misconfigured, provider, model, structured_mode, detail}` (no secrets; `detail` names missing settings) | M2 (implemented) |
| POST | `/api/v1/datasets/{dataset_id}/conversations` | 201 `ConversationResponse` + `Location` | M3.4 (implemented) |
| GET | `/api/v1/datasets/{dataset_id}/conversations?limit&offset` | 200 `ConversationListResponse` (newest first) | M3.4 (implemented) |
| GET | `/api/v1/conversations/{conversation_id}` | 200 `ConversationResponse` (status, `active_turn`, message count; pending clarification and last plan summary in M5) | M3.4 (implemented) |
| DELETE | `/api/v1/conversations/{conversation_id}` | 200 `{message, conversation_id}`; 409 `{detail, turn_id}` while a live turn runs | M3.4 (implemented) |
| GET | `/api/v1/conversations/{conversation_id}/messages?after_seq&limit` | 200 `MessageListResponse` (`has_more`, `next_after_seq`) | M3.4 (implemented) |
| POST | `/api/v1/conversations/{conversation_id}/messages` | 200 `TurnResponse` | M5 |
| POST | `/api/v1/conversations/{conversation_id}/clarifications/{clarification_id}/answers` | 200 `TurnResponse` | M5 |
| GET | `/api/v1/conversations/{conversation_id}/turns/{turn_id}` | 200 `TurnStatusResponse` (status, `current_node`, step progress, plan, `cancel_requested`) | M5 |
| POST | `/api/v1/conversations/{conversation_id}/turns/{turn_id}/cancel` | 202 `{turn_id, status: "running", cancel_requested: true}`; 200 with the final status if already finished | M5 |
| GET | `/api/v1/conversations/{conversation_id}/plans?limit&offset` | 200 plans with step status and `analysis_record_id`s | M5 |
| GET | `/api/v1/plans/{plan_id}` | 200 plan with its tool invocations | M5 |

Results are read through the existing `GET /api/v1/analyses/{analysis_id}`.
There is no second results API. The analysis list and detail responses include
`origin` and `conversation_id` (M3.4, additive; implemented).

```json
// POST /conversations/{id}/messages
{ "content": "What is affecting revenue?", "client_message_id": "7d0c…" }

// 200 TurnResponse
{ "turn_id": "…", "status": "completed", "outcome": "clarification",
  "user_message": { "id": "…", "seq": 3, "role": "user", "kind": "text", "content": "…" },
  "assistant_messages": [
    { "id": "…", "seq": 4, "role": "assistant", "kind": "clarification_request",
      "content": "Two quick questions before I start.",
      "payload": { "clarification": { "id": "…", "round": 1, "questions": [ … ] } } } ],
  "conversation": { "conversation_id": "…", "status": "awaiting_clarification", … } }
```

Errors:

| Status | When |
|---|---|
| 422 | Invalid body, message too long, unknown question or option ids, same `client_message_id` with different content |
| 404 | Conversation, dataset or turn not found, or not owned by the caller |
| 400 | Dataset not profiled |
| 409 | A turn is already running (body carries `turn_id`); answers for a clarification that is no longer pending; delete during a live turn |
| 429 | Daily token budget exhausted (`Retry-After` until reset) |
| 503 | Submitting a message or clarification answers while the assistant is disabled or misconfigured (nothing is stored); concurrent-turn cap reached (`Retry-After`); provider unavailable after retries before the turn could start |
| 504 | Turn deadline exceeded. An `error` message is persisted and the conversation stays usable |

**Idempotency rules** are in section 7.4. **Cancellation** is idempotent:
repeated calls return the same response, and cancelling a finished turn
changes nothing.

**LLM failures inside a turn** do not become 5xx responses once the turn has
started. The response is 200 with `status: failed` and an `error` message, so
the conversation, audit rows and partial results stay consistent.

**Progress while `POST` is in flight (M6).** The client reads `active_turn`
from `GET /conversations/{id}`, then polls `GET …/turns/{turn_id}` about
once a second to show the plan and the Cancel button.

---

## 13. Security and Reliability

| Topic | Design |
|---|---|
| API keys (Q13) | Backend environment only (`SecretStr`), resolved through `CredentialResolver`. Never logged, returned, persisted or exposed to frontend code. `/assistant/status` never shows keys. `base_url` comes only from server configuration (SSRF) |
| Prompt injection | Section 8.4: isolation, sanitising, closed read-only action space, verification, plain-text rendering, minimisation |
| Dataset privacy (Q6) | Metadata and profile only by default. No raw categorical values, preview or sample rows unless the operator enables bounded samples, and those are recorded in the manifest. The UI states which provider receives dataset metadata. Ollama (later) keeps everything local |
| Structured output (Q15) | Pydantic models with length caps and enums; one repair; then a typed error. No `eval`, no dynamic code |
| Tool allow-listing | Closed registry; each request re-validated by the Phase 2 builder; the dataset is bound by the server |
| Ownership (Q19) | Exactly one owner per conversation (CHECK); dataset and conversation access checked independently; 404 on mismatch. Phases 3–6 use one fixed local guest, acceptable only while the application is private (M3.1-D8). Auth and guest sessions come in Phase 7 |
| Limits | Message ≤ 4 000 characters; ≤ 3 questions × ≤ 2 rounds; ≤ 5 plan steps; ≤ 8 LLM calls per turn; 120 s turn deadline; output tokens capped per call; context budget; daily token budget; concurrent turns per process |
| Rate limits (provider) | 429 → bounded retry honouring `Retry-After` → `LLMRateLimitError` → user-safe message. Per-client limits need identity (Phase 7) |
| Timeouts | Per HTTP call (connect 5 s; read ≤ 60 s, capped by the remaining turn time); per analysis (existing 30 s); per turn (120 s, checked before every LLM call or step) |
| Retries | Transient errors only, with backoff and jitter, within the deadline. Schema repair 1; plan repair ≤ 2; interpret retry 1 |
| Idempotency and leases (Q14) | Unique `client_message_id` per conversation; one active turn per conversation (partial unique index); lease = deadline + grace; stale-turn recovery |
| Cancellation (Q20) | Cooperative, at the checkpoints in 6.5; idempotent; never claims to interrupt a running DuckDB query |
| Logs | Ids, node names, error classes, token counts and latency only. Never prompts, responses, cell values, column names (logged by ref) or keys. The `openai` and `httpx` loggers are set to WARNING; provider exception messages are not logged |
| Failure isolation | `LLM_PROVIDER=disabled` by default; LLM outages never affect dataset or manual-analysis features |

### 13.1 Public deployment constraints (Phase 7; nothing deployed in Phase 3)

The application stays **private and local until Phase 7**. Before any public
deployment, Phase 7 must replace the fixed local guest with isolated guest
credentials, real authorization (including datasets) and account claiming.

| Target | How the design stays compatible |
|---|---|
| **Vercel (frontend)** | Static build. The only configuration is `VITE_API_BASE_URL`; no provider keys and no `VITE_*` secrets. Progress uses ordinary polling (no websockets). Cancel is a separate small request. CORS origins are explicit |
| **Render (FastAPI backend)** | Synchronous turns ≤ 120 s; the host must allow requests of at least 150 s. Render's and any proxy's request timeouts are **not verified** (decisions §5 U4); if too short, switch to `202` + polling or SSE (Q3). Leases live in the database, so several instances are safe; per-process caps multiply by the number of instances |
| **Supabase (PostgreSQL)** | All tables through Alembic; psycopg2 (no psycopg 3, no checkpointer). The application-level pool (Q10) must stay within Supabase's connection limits. Use the session pooler or a direct connection; psycopg2 does not depend on server-side prepared statements. Phase 7 auth user ids fill `owner_user_id` |
| **Cloudflare R2 (files)** | Conversations never touch files. Tools go through `submit_analysis` → `dataset_loader` → the storage abstraction, so moving dataset files to R2 does not change the agent. R2 fetch time counts toward the turn deadline |
| **Optional BYOK** | A second `CredentialResolver` behind the same interface (Q13). Keys stay server-side per turn; never echoed or logged |
| **Shared demo budget** | `llm_usage_daily` (global in Phase 3; per guest or user in Phase 7) enforces `LLM_DAILY_TOKEN_BUDGET` → 429, through atomic reservations. It survives conversation deletion. Demo inference uses the server's Groq key |
| **Ollama (self-hosted)** | Same adapter through Ollama's OpenAI-compatible `/v1`, enabled once it passes the compatibility check (Phase 6). Raises timeouts for local hardware |
| **Docker Compose** | No new services in Phase 3. M2 adds `LLM_PROVIDER`, `GROQ_API_KEY`, `GROQ_MODEL` and the related variables to `.env.example` and to the backend `environment:` list; empty defaults keep the assistant disabled |

---

## 14. Milestones

| # | Milestone | Deliverables | Depends on |
|---|---|---|---|
| M1 | Architecture design and technical decisions | This document; decisions Q1–Q20; documentation drift fixed | — |
| M2 | LLM provider abstraction and configuration | `services/llm`: protocol, credential resolver (env), Groq via the OpenAI-compatible adapter, structured-output modes and one repair, retries/timeouts, typed errors, usage accounting, `FakeProvider`; settings; `.env.example` and `compose.yaml` variables; `GET /assistant/status`; mocked-HTTP unit tests; opt-in `llm_live` compatibility check; **Groq model selected**; Python lock file and bounded ranges (Q16). **Deps:** `openai` | M1 approval |
| M3 | Conversation persistence and database foundation | **M3.1** design ([document](../PHASE_03_M3_1_DESIGN.md)). **M3.2** database foundation: application-level engine and pool (Q10), dataset and readiness handlers to `def`, models and **one Alembic migration** (all §7.2 tables and the `analysis_records` columns), schema, cascade and pool tests. **M3.3** services: `ownership.py`, `conversation/store.py`, turn operations (accept, claim, cancel, finalise, recover), `submit_analysis` provenance, PostgreSQL budget ledger, concurrency tests. **M3.4** API: conversation create, list, get, delete and message list; new analysis response fields | M1 |
| M4 | Deterministic engine extensions, dataset context, tool layer and validation | Engine: `filters` on aggregate/describe/correlate, `time_bucket` month/quarter, `match_values`; API spec update; `DatasetContext` builder (no values by default), sanitiser, budget, manifest; `ToolRegistry`/`ToolExecutor` with cancellation and deadline checks; `AnalysisPlan` + `plan_validation`; `StepEvidence` + derived values; findings verifier. **All deterministic; fully testable without any LLM** | M3 |
| M5 | LangGraph workflow and conversation API | `agent/graph.py`, nodes, versioned prompts, routing, clarification (including value questions), repair loops, cancellation routing, error handling; `turns.run_turn` (lease, idempotency, recovery, budget, deadline); message, answer, turn-status, cancel and plan endpoints; `FakeProvider` tests for every edge in 6.3 and every cancellation point in 6.5. **Deps:** `langgraph` | M2, M4 |
| M6 | Conversational frontend integration | Assistant tab: conversation list, timeline, clarification cards (incl. value choices), plan card with progress and Cancel, findings with evidence chips opening the existing result view, origin labels in Analysis history, 409/429/503/504 handling; Vitest; browser verification | M5 |
| M7 | Evaluation, security and final verification | Golden-scenario evaluation against Groq (opt-in); prompt-injection datasets; log and secret audit; security review; documentation sync; full CI | M6 |

**M2 verification** (2026-12-06; the model and results are configuration
evidence, not code defaults):

| Check | Result |
|---|---|
| Live check, local run by the maintainer | Groq, `openai/gpt-oss-120b`: IntentProbe 3/3 (median 1,438 ms), PlanProbe 3/3 (median 1,648 ms); `json_schema` mode; no retries, fallbacks or failures; 2 passed in 9.42 s |
| Live check, in the locked Docker image (two runs) | IntentProbe 3/3 (medians 1,429 / 1,347 ms), PlanProbe 3/3 (1,627 / 1,336 ms); `json_schema` mode; 2 passed |
| Backend suite (venv, and locked image with the real `.env` exported) | 650 passed, 19 deselected; ruff check and format clean |
| PostgreSQL suite (throwaway PostgreSQL 16) | 17 passed |
| Docker | `--no-cache` build installs from `requirements-dev.lock` with `--require-hashes`; the image's 47 packages match the 47 lock pins exactly; `pip check` clean |
| Secrets | `.env` is gitignored and untracked; the real key is in no tracked file and no commit; `.env.example` has empty key values |

Not measured in M2: provider cost, and behaviour under 429/5xx from the
real endpoint (covered by mocked-HTTP tests only).

Sequence notes:

- The approved sequence has no dependency conflict.
- M4 needs M3 because the executor writes `tool_invocations` and provenance.
- M2 is independent of M3 and M4, and could run in parallel with them.
- The graph (M5) only coordinates. Every calculation, check and value match
  lives in M4 code.

---

## 15. Acceptance Criteria (Phase 3)

Functional:

- [ ] With `LLM_PROVIDER=disabled`, every Phase 0–2 feature and test works
      unchanged. Conversations can be created, listed, read and deleted;
      submitting a message or clarification answers returns 503.
- [ ] With `LLM_PROVIDER=groq` and `GROQ_API_KEY`/`GROQ_MODEL` set, the
      assistant works end to end. No model identifier appears in code.
- [ ] A conversation can be created for a profiled dataset; creating one for
      an unprofiled dataset returns 400.
- [ ] An ambiguous objective produces ≤ 3 material questions over ≤ 2 rounds;
      a clear objective skips clarification.
- [ ] An unmatched filter value produces a value question whose options never
      reach the LLM.
- [ ] Filtered aggregate/describe/correlate and month/quarter grouping work
      through both the API and the assistant.
- [ ] Every executed step is a validated request persisted as an
      `analysis_records` row with `origin = assistant` and the
      `conversation_id`, and linked from `tool_invocations`.
- [ ] Every number in a delivered finding matches the cited stored value.
      Unsupported findings are dropped and counted.
- [ ] Correlation-based findings never use causal language.
- [ ] Follow-ups use earlier turns' objective and evidence. "Explain that" is
      answered from existing evidence without new computation.
- [ ] Cancelling before execution runs no step. Cancelling between steps runs
      no further step and keeps completed records. Repeated cancels are
      idempotent. The turn ends `cancelled`.
- [ ] Deleting a conversation removes its turns, messages, plans, audits and
      assistant analysis records, and no manual records. Deleting a dataset
      removes its conversations.

Safety and reliability:

- [ ] Plans referencing unknown columns or operations, invalid operator/type
      combinations, or exceeding limits are rejected before execution. After
      2 repairs the user gets a clear failure.
- [ ] Prompt-injection fixtures (instruction-like column names, values and
      messages) do not change the allowed operations or the target dataset,
      and do not leak the system prompt.
- [ ] No raw categorical value or row is sent to the provider with default
      settings. This is asserted on the fake provider's received messages.
- [ ] Provider timeout, 429, 5xx, invalid JSON and authentication errors each
      give the documented status or message, and the conversation stays
      usable.
- [ ] A duplicate `client_message_id` never runs a turn twice; a concurrent
      turn gets 409.
- [ ] A turn interrupted by a process kill is recovered on the next request,
      including its assistant `running` analysis records.
- [ ] Concurrent requests cannot exceed the daily token budget, and deleting a
      conversation or dataset does not change recorded usage.
- [ ] A migration downgrade with conversation data is refused and loses
      nothing.
- [ ] Messages over the size limits are never stored.
- [ ] Conversations have exactly one owner (database CHECK); owner mismatch
      returns 404.
- [ ] No prompt text, response text, cell value or key appears in logs; no
      provider secret reaches frontend code.

Quality gates:

- [ ] Backend: `ruff check`, `ruff format --check`, `pytest` (SQLite),
      `pytest -m postgres`.
- [ ] Frontend: `tsc --noEmit`, `vitest`, `npm run build`.
- [ ] CI makes no network LLM calls.
- [ ] Graph tests cover every edge in 6.3 and every cancellation point in 6.5
      with `FakeProvider`.
- [ ] The opt-in Groq evaluation passes the thresholds agreed in M6 (decisions
      §5 U5).
- [ ] `API_SPECIFICATION.md`, `DATABASE_DESIGN.md` and `ARCHITECTURE.md` match
      the implementation.

---

## 16. Dependencies

| Package | Milestone | Purpose | Version policy (Q16) |
|---|---|---|---|
| `openai` | M2 (added: `>=3.65.0,<4.0`) | HTTP client for Groq's OpenAI-compatible endpoint (and later OpenAI/Ollama) | Bounded range below the next major; locked for deployments |
| `httpx2` | M2 (moved from dev to runtime: `>=2.12.0,<3.0`) | The `openai` SDK's HTTP client; the adapter sets per-call timeouts with it | Bounded; locked |
| `langgraph` | M5 | Graph orchestration (brings `langchain-core` transitively) | Bounded range below the next breaking release; locked |

Not needed under the approved decisions:

- `langgraph-checkpoint-postgres` and `psycopg` 3 (Q1);
- `langchain-openai`, `langchain-groq`, `langchain-ollama`, `litellm` (Q2);
- the Groq SDK (the OpenAI SDK is used, Q18);
- Redis, Celery.
