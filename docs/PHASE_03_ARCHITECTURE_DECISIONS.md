# Phase 3 — Architecture Decisions

Companion to [phases/PHASE_03.md](phases/PHASE_03.md), which holds the full
design. This file records **why**: what was decided, the alternatives, and what
each decision means for the implementation milestones.

**Status:** Q1–Q20 were **approved** at the M1 architecture review. M1 and M2
are complete and merged into `main`. The M3.1 review (2026-12-19) approved
revisions to some of them: they are listed in §3.1 and marked "Revised in M3.1"
where they apply. The database design is in
[PHASE_03_M3_1_DESIGN.md](PHASE_03_M3_1_DESIGN.md). M3.2 (database
foundation), M3.3 (persistence services) and M3.4 (conversation API) are
implemented; M4 onwards is not.
§5 lists what is still open.

---

## 1. Inputs reviewed

- **Documents:** `CLAUDE.md`, `README.md`, all of `docs/`, `docs/phases/PHASE_00–07.md`.
- **Backend:**
  - config (`Settings`), database (`get_db`), app factory, exception handler,
    logging;
  - models: `Dataset`, `AnalysisRecord`, `UTCDateTime`;
  - schemas;
  - services: ingestion, profiling, storage, analysis (`query_builder`,
    `dataset_loader`, `engine`, `records`, `exceptions`);
  - routes: health, datasets, analyses;
  - both Alembic migrations;
  - the test layout (SQLite suite plus the `-m postgres` suite);
  - `pyproject.toml` (lower-bound ranges; only `duckdb` has an upper bound; no
    Python lock file).
- **Frontend:** `DataExplorer`, `AnalysisWorkspace` and its children,
  `services/api.ts`, `types/`, tests, `package.json` (caret ranges) and
  `package-lock.json` (used by `npm ci` in CI and the Dockerfile).
- **Infrastructure:** `compose.yaml` (the backend receives an explicit
  `environment:` list, so new variables must be added there), `.env.example`,
  the backend `Dockerfile`, `.github/workflows/ci.yml`.
- **Git:**
  - `main` = `origin/main` = `751f114` (merge of PR #4, Phase 2 M6);
  - CI on `main` passed (GitHub Actions run 47539158357);
  - M1 work is on `feature/phase-3-m1-architecture`. That branch exists on
    `origin` at `751f114`; the M1 documents are uncommitted.

---

## 2. Discrepancies and gaps found

### 2.1 Documentation drift — resolved in M1 finalisation (Q11)

| # | Where | Problem | Resolution |
|---|---|---|---|
| G1 | `README.md` | "Status" said Phase 0 was current | Phases 0–2 complete; Phase 3 current (design only) |
| G2 | `docs/PROJECT_OVERVIEW.md` | Old numbering (Conversational = Phase 2, Engine = Phase 3); follow-ups in Phase 4 | Renumbered to the roadmap; basic follow-ups in Phase 3 (Q8) |
| G3 | `docs/DEVELOPMENT_ROADMAP.md` | Phase 2 "In Progress"; Phase 1 listed dataset listing and R2, which do not exist | Phase 2 complete; Phase 3 current; listing and R2 marked as not delivered / Phase 7 |
| G4 | `docs/phases/PHASE_03.md` (old) | Described an "Analytical Engine" that Phase 2 delivered | Replaced in M1 by the conversational design |
| G5 | `docs/phases/PHASE_02.md` | M6 "not yet merged"; CI item unchecked | Records the PR #4 merge and the passing CI run |
| G6 | `docs/API_SPECIFICATION.md` | Planned `/sessions` endpoints | Replaced by the planned conversation API (marked *planned*) |
| G7 | `docs/ARCHITECTURE.md` | Old AI diagram (Pandas/Polars/SciPy executors, `analysis_sessions`) | Replaced by the Phase 3 design summary |
| G8 | `CLAUDE.md` | `models/` marked "future"; "Dependencies must be pinned" did not match the repo | Fixed; wording follows Q16 |
| G9 | `CLAUDE.md`, `ARCHITECTURE.md` | Authentication "Phase 4+" | Phase 7 everywhere |
| G10 | `README.md` | Clone URL `github.com/yoosufahamed/Open-Analyst` | `github.com/YOOSUF-HUB/Open-Analyst` (the `origin` remote) |
| G11 | `docs/phases/PHASE_04.md` | Follow-ups were Phase 4 scope | Basic follow-ups moved to Phase 3 (Q8); Phase 4 keeps reports, export and timelines |

### 2.2 Implementation gaps relevant to Phase 3

| # | Gap | Impact on Phase 3 | Resolution |
|---|---|---|---|
| I1 | `get_db()` → `create_engine()` on **every request** | Turns make many short transactions | **Q10:** one application-level engine and pool, in M3 |
| I2 | Phase 1 dataset routes are `async def` with blocking work | They block the event loop while turns run in the threadpool | ~~Out of scope~~ **M3.1-D5:** the handlers become `def` in M3.2, because a shared pool would turn this into failed requests |
| I3 | `aggregate`, `describe` and `correlate` take no filter | Segment questions cannot be answered | **Q5:** filtered operations in M4 |
| I4 | No time bucketing | Trend questions cannot be answered | **Q5:** month and quarter grouping in M4 |
| I5 | `ProfileSummary.top_values` holds raw cell values | Privacy and prompt-injection exposure | **Q6:** excluded from LLM context by default |
| I6 | No `GET /datasets`, no router: a reload loses the dataset | Older conversations unreachable after reload | Out of scope; reconsider in M6 (§5, U8) |
| I7 | Stale `running` analysis records are never reconciled | A crashed turn could leave one | **Q14:** stale-turn recovery fails the assistant-owned records of that turn; manual records keep the Phase 2 limitation |
| I8 | No ownership anywhere | Conversations would be as open as analyses | **Q19:** ownership model designed; fixed local guest until Phase 7 (M3.1-D8) |
| I9 | Backend uses psycopg2 only | LangGraph's Postgres checkpointer needs psycopg 3 | Avoided by **Q1** |

---

## 3. Approved decisions

Each entry gives the final decision, the reasoning, the alternatives that were
considered, the consequences for implementation, and the milestone that
delivers it. Earlier draft identifiers (D1–D15) are cross-referenced in §4.

### Q1 — Persistence: application-owned tables, no LangGraph checkpointer

**Decision.** Conversations, turns, messages, plans, tool invocations and
LLM-call metadata live in application tables created by Alembic. Each turn
runs the LangGraph graph from `START` to `END` with no durable checkpointer.
A pending clarification is stored in the conversation's working state, and the
graph ends the turn rather than using `interrupt()`.

**Reasoning.** One source of truth; all schema in Alembic; deletion is an
ordinary foreign-key cascade; state is queryable and auditable; no second
database driver. Turns are short and their operations read-only, so mid-turn
resume adds little.

**Alternatives considered.**

| Option | Why not chosen |
|---|---|
| `langgraph-checkpoint-postgres` (`PostgresSaver`) with `interrupt()` | Needs psycopg 3 next to psycopg2; tables created by `saver.setup()` outside Alembic; checkpoint blobs duplicate messages and plans and need pruning; deletion needs `delete_thread`; Supabase's transaction pooler needs prepared statements disabled; opaque state is hard to audit |
| Custom checkpointer on SQLAlchemy | Maintains a LangGraph-internal contract; still duplicates state |
| `InMemorySaver` | Lost on restart and across workers |

**Consequences.** `conversation/store.py` and `conversation/turns.py` load and
save state explicitly. A crashed turn is recovered (Q14), not resumed.
**Upgrade path:** if a later phase adds long-running work, a checkpointer can
be added behind `turns.run_turn` in a separate `langgraph` schema with
`thread_id = conversation_id`, and the application tables stay the source of
truth for everything a user sees.

**Milestone.** M3 (tables), M5 (turn runner).

### Q2 — Provider library: small internal interface on the OpenAI Python SDK

**Decision.** An internal `LLMProvider` protocol whose only operation is
"return a validated Pydantic object" (`generate_structured`). One adapter,
built on the `openai` SDK, talks to OpenAI-compatible endpoints.

**Reasoning.** Phase 3 needs one operation plus strict control of secrets,
logging, retries and timeouts. One small dependency gives that, and a scripted
fake is trivial to write.

**Alternatives considered.**

| Option | Why not chosen |
|---|---|
| LangChain chat models (`langchain-openai`, `-groq`, `-ollama`) | One package per provider; behaviour varies by version; harder to control retries, logging and redaction |
| LiteLLM | Large, fast-moving dependency with its own retry, logging and caching to override |
| Native SDK per provider | Several dependencies and code paths, no shared behaviour |

**Consequences.** We maintain the adapter (about 300 lines). Agent nodes
depend only on the protocol, so another adapter (e.g. a native Ollama client)
can be added later without changing nodes.

**Milestone.** M2.

### Q3 — Turn execution: synchronous turns for the MVP

**Decision.** `POST …/messages` runs the turn and returns when it ends, within
`CONVERSATION_TURN_TIMEOUT_SECONDS` (default 120). Handlers are sync `def`,
and a per-process cap limits concurrent turns. Progress and the plan can be
read while the turn runs (`GET …/turns/{turn_id}`), which also enables
cancellation (Q20).

**Reasoning.** Same model as Phase 2; no job infrastructure; simple client.

**Alternatives considered.** `202 Accepted` with an in-process background
thread and polling (threads die with the worker); SSE streaming of node
progress (better UX, more plumbing). Both are deferred.

**Consequences.** This holds **only if the hosting platform's request timeout
allows it**. Render's and any proxy's limits are not yet verified (§5, U4).
If they are too short, or if workflows grow longer, move to resumable
execution: `202` plus polling, or SSE. Persisted turn state (Q14) makes that
switch possible without changing the schema.

**Revised in M3.1:** the deadline rules are defined in the M3.1 design §5.1.
The environment must allow a 150 s request (deadline plus lease grace) before
the M5 runner is built.

**Milestone.** M5; verification in Phase 7.

### Q4 — Analysis plans: auto-execute validated read-only plans, show them, allow cancellation

**Decision.** A plan that passes deterministic validation runs without asking
for approval. The plan is persisted and committed **before** execution, so the
client can display it while the turn runs, and the user can cancel (Q20). The
final answer always shows the plan ("Operations run").

**Reasoning.** All operations are read-only, bounded and cheap; an approval
round trip on every question is tiresome.

**Alternatives considered.** Always pause for approval; pause only above a
threshold (e.g. > 3 steps).

**Consequences.** Because turns are synchronous and steps are often
sub-second, the plan is sometimes seen only after it has run. This is
accepted; SSE would improve it (§5, U7). A later approval gate can be added as
a graph node without a schema change.

**Milestone.** M5 (persist, cancel), M6 (plan card and cancel button).

### Q5 — Engine extensions before the conversational graph

**Decision.** M4 adds two deterministic, additive engine extensions before the
graph is built in M5:

- optional `filters` (the existing `FilterCondition` list) on `aggregate`,
  `describe` and `correlate`;
- monthly and quarterly date grouping for `aggregate` group-by on datetime
  columns (`time_bucket: "month" | "quarter"`).

**Reasoning.** Without them, segment questions ("revenue by region in 2024")
and trend questions cannot be answered, and the assistant would decline most
natural questions.

**Alternatives considered.** No engine change (Phase 2 stays frozen, but the
assistant is much less useful); a wider set of buckets (day/week/year), which
was not approved for Phase 3.

**Consequences.**

- Same allow-list and parameter-binding rules as Phase 2.
- The API changes are additive.
- `API_SPECIFICATION.md` is updated in M4.
- Whether the manual Analysis tab exposes the new options is an M6 decision.
- `analysisBackendSync.test.ts` must stay green.

**Milestone.** M4.

### Q6 — Dataset context: metadata and profile only by default

**Decision.** By default the LLM receives:

- dataset metadata: row and column counts, column names and logical types;
- profile statistics: missing %, unique counts, numeric summaries, date
  ranges;
- quality warnings.

**Raw categorical values (`top_values`) and sample/preview rows are excluded
by default.** Any optional sample must come from an explicit, justified and
bounded context-building decision:

- an operator setting allows it (default off);
- a deterministic rule states why it is needed, recorded as a reason code;
- strict size bounds apply;
- the turn records which items were included (the context manifest).

**Reasoning.** Minimises data leaving the server and the prompt-injection
surface; the profile is enough to plan most analyses.

**Alternatives considered.** Send truncated `top_values` by default (the
earlier draft, D9-B); also send preview rows (rejected).

**Consequences.** The LLM cannot know category spellings. Filter values come
from the user's own words, and code checks them against the data:

- `match_values` is a deterministic, parameterised lookup.
- When a value does not match, a code-built clarification offers the actual
  values to the **user**, not to the LLM.
- A value the user types or selects is user input, not dataset context.

**Milestone.** M4 (context builder, value matching), M5 (clarification
route).

### Q7 — Analysis provenance: origin plus explicit associations

**Decision.**

- `analysis_records` gains `origin` (`manual` | `assistant`, not null,
  default `manual`) and a nullable `conversation_id` (FK → `conversations`,
  `ON DELETE CASCADE`).
- A check constraint requires `origin = 'assistant'` exactly when
  `conversation_id` is set.
- The chain conversation → turn → plan → tool invocation → analysis record is
  held by foreign keys: `tool_invocations.analysis_record_id`, unique, with
  `ON DELETE SET NULL`.
- **Revised in M3.1 (D6):** the foreign key is
  `(conversation_id, dataset_id)` → `conversations (id, dataset_id)`, so an
  assistant record always matches its conversation's dataset.
- **Corrected in M3.1 (D6):** `tool_invocations` also stores
  `conversation_id`, and refers to its plan and its analysis record by
  composite foreign keys that include it. An invocation cannot point at another
  conversation's or dataset's record, or at a manual one. Deleting a record
  clears only `analysis_record_id`. PostgreSQL enforces all of this; SQLite
  keeps a simpler record link (M3.1 design §3.9).
- Results are stored once, in `analysis_records`, and referenced everywhere
  else.

**Reasoning.** One result store and one result API. Assistant runs are
labelled in the Analysis tab, and ownership and deletion follow the
conversation.

**Alternatives considered.** No `origin` column (assistant runs unlabelled in
the manual history); results copied into `tool_invocations` (duplicates the
result model, its caps and API).

**Consequences.**

- One additive migration on an existing table; existing rows become `manual`.
- `records.submit_analysis` gains optional provenance arguments (origin and
  conversation).
- The analysis list response gains `origin` and `conversation_id` (additive).

**Milestone.** M3 (schema, service arguments).

### Q8 — Follow-up questions in Phase 3

**Decision.** Phase 3 supports in-conversation follow-ups:

- refine;
- drill down;
- compare;
- "explain that" (answered from existing evidence, with no new computation).

**Reasoning.** A conversation without follow-ups is not conversational.

**Alternatives considered.** Keep follow-ups in Phase 4 (the old roadmap).

**Consequences.** History is built by code as bounded summaries (objective,
plan steps, verified findings); earlier prompts are never replayed. Phase 4
keeps reports, export and full session timelines; PHASE_04 and
PROJECT_OVERVIEW were updated.

**Milestone.** M5 (routing, history), M6 (UI).

### Q9 — Finding verification

**Decision.** The LLM returns structured `Findings`, and every finding must
cite evidence references to stored result cells, code-derived values or
profile fields. Code checks:

- each reference resolves to an existing cell, derived value or profile field;
- each quoted value equals the stored one;
- every number in the text traces to a cited value;
- comparison direction;
- causal wording on correlation and association findings.

Unsupported findings are not shown. The final message is assembled by code.

**Reasoning.** Numbers must be checkable; the LLM must never be the source of
a number.

**Alternatives considered.** Free-text LLM narrative (cannot be verified).

**Consequences.** One regeneration with the issues listed; findings that
still fail are dropped, and the answer says how many. Each delivered finding
stores its provenance (PHASE_03 §11.4).

**Milestone.** M4 (verifier), M5 (graph loop).

### Q10 — Connection pool fixed in M3

**Decision.** Replace engine-per-request with one application-level engine and
one session factory, created lazily once per process and disposed at shutdown
(lifespan). The pool size is configurable.

**Reasoning.** Turns make many short transactions. Managed Postgres (Supabase)
limits connections.

**Alternatives considered.** Leave as is (a known Phase 1 limitation).

**Consequences.** A small change to `database.py` and the lifespan; tests keep
using `dependency_overrides`. Add pool settings (`DB_POOL_SIZE`,
`DB_MAX_OVERFLOW`) if needed.

**Revised in M3.1 (D5):** the dataset and readiness handlers become `def` in the
same milestone, and `DB_POOL_TIMEOUT_SECONDS` (5) is added.

**Milestone.** M3.

### Q11 — Documentation drift corrected in M1 finalisation

**Decision.** G1–G11 (§2.1) are fixed now, documentation only.
**Consequences.** Existing and planned functionality are now clearly separated
across `README`, `PROJECT_OVERVIEW`, `ARCHITECTURE`, `DATABASE_DESIGN`,
`API_SPECIFICATION`, `DEVELOPMENT_ROADMAP`, `PHASE_02`, `PHASE_03`, `PHASE_04`
and `CLAUDE.md`. **Milestone.** M1.

### Q12 — Live provider for development, scripted fake for tests

**Decision.**

- **Development:** a live provider configured through environment variables
  (Q18).
- **Automated tests and CI:** a scripted `FakeProvider` that returns or raises
  pre-scripted results, with no network access.
- **Live tests:** opt-in only, marked `llm_live`; they are skipped without
  credentials and never run in CI.

**Reasoning.** Deterministic, free, offline CI; real quality measured
separately (M7).

**Consequences.** Every graph edge is tested with the fake (M5); the opt-in
suite checks structured-output compatibility (M2) and quality (M7).

**Milestone.** M2 (fake and live marker), M5, M7.

### Q13 — Provider credentials stay server-side; BYOK-ready boundary

**Decision.**

- Provider secrets live only in backend environment variables (`SecretStr`).
- They are never sent to, bundled into, or read by frontend code: no `VITE_*`
  variables.
- They are never returned by any endpoint, logged, or stored in the database.
- Providers obtain credentials through a `CredentialResolver` interface:
  `resolve(provider, owner) -> ProviderCredentials`.
  - Phase 3 ships `EnvironmentCredentialResolver`.
  - A future BYOK resolver (Phase 7) plugs in behind the same interface.

**Reasoning.** Keeps the BYOK change local to one boundary and prevents key
exposure by design.

**Alternatives considered.** Reading keys directly in the adapter (BYOK would
touch provider code); client-side provider calls (exposes keys; rejected).

**Consequences.** The base URL always comes from server configuration, never
from a client (prevents SSRF). BYOK design constraints for Phase 7:

- a user key reaches the backend only over HTTPS;
- it is never echoed back;
- it is held in memory per turn, or encrypted at rest when tied to an
  authenticated user;
- it is never logged.

**Milestone.** M2 (interface and environment resolver); Phase 7 (BYOK).

### Q14 — Recovery: persisted turn state, leases, idempotency, stale-turn recovery

**Decision.** Every turn is a row in `conversation_turns`:

- `status`: `pending` · `running` · `completed` · `failed` · `cancelled`
  (`pending` added in M3.1, D1);
- `lease_expires_at` and `cancel_requested_at`;
- `client_message_id` and a request fingerprint;
- progress fields.

The database enforces at most one active (`pending` or `running`) turn per
conversation (partial unique index) and unique `(conversation_id, client_message_id)`. A turn whose
lease has expired is recovered by the next request that touches the
conversation:

- the turn and its open tool invocations are marked failed (`interrupted`) or
  cancelled;
- the conversation's assistant-owned `running` analysis records are marked
  failed;
- a notice message is added;
- the conversation becomes usable again.

**Reasoning.** In-memory graph state dies with the process. The database
lease works across processes and instances (e.g. several Render instances).

**Alternatives considered.** Lease on the conversation row (earlier draft;
no per-turn history or cancellation state); in-memory locks (single-process
only).

**Consequences.** The lease duration is the turn deadline plus a grace period.
The runner never starts an operation that cannot finish before the deadline.
Retries with the same `client_message_id`:

- return the stored result if the turn finished;
- return 409 while it runs;
- return 422 if the content differs.

**Milestone.** M3 (tables and constraints), M5 (runner, recovery).

### Q15 — LLM output: structured, validated, one repair, fail safely

**Decision.** Every LLM call requests a Pydantic schema. The mode is
`json_schema` (strict) where the model supports it, otherwise `json_object`
with the schema in the prompt. A prompt-only mode is not used in Phase 3.

- The output is always validated with Pydantic.
- On failure, **one** controlled repair attempt sends the validation errors
  back.
- A second failure raises `LLMOutputValidationError`; the turn ends with a
  user-safe message and the conversation stays usable.

**Reasoning.** Free-form output cannot be trusted to drive routing or
execution.

**Consequences.** The repair attempt counts toward the per-turn LLM-call
limit. Plan **semantic** repair (validator issues fed back, up to 2) is
separate from schema repair, and is also bounded.

**Milestone.** M2 (structured layer), M5 (graph use).

### Q16 — Dependency policy: bounded ranges and lock files for deployments

**Decision.**

- Manifests (`pyproject.toml`, `package.json`) declare bounded ranges, with a
  lower bound and an upper bound below the next breaking release.
- Deployments install from reproducible lock files:
  - the frontend already uses `package-lock.json` with `npm ci`;
  - the backend gains a Python lock file, tool chosen in M2 (§5, U3).
- New Phase 3 dependencies (`openai`, `langgraph`) are added with bounded
  ranges.

**Reasoning.** Ranges stay installable for contributors; locks make builds
reproducible.

**Alternatives considered.** Exact pins in the manifest (churn); ranges
without a lock (non-reproducible builds, the current backend state).

**Consequences.** `CLAUDE.md` wording updated. Adding upper bounds to existing
backend dependencies, and the lock file, are M2 configuration changes (Docker
and CI install steps may change).

**Milestone.** M2.

### Q17 — Deleting a conversation removes its assistant analyses only

**Decision.** `DELETE /conversations/{id}` deletes in one transaction:

- its turns, messages, plans, tool invocations and LLM-call metadata;
- **its assistant-owned analysis records**, through
  `analysis_records.conversation_id ON DELETE CASCADE`.

Manual analysis records (`origin = 'manual'`, `conversation_id IS NULL`) are
never touched. Deleting a dataset deletes its conversations and all its
analysis records.

**Reasoning.** Results the user never ran manually should not outlive the
conversation that created them.

**Consequences.**

- Daily budget counters (`llm_usage_daily`) are not conversation artefacts.
  They hold no content and survive deletion, so deleting a conversation cannot
  reset the demo budget. **Revised in M3.1 (D3, D4):** they are updated by
  atomic reservations, in their own transaction, separate from `llm_calls`.
- Deleting a conversation with a live running turn returns 409.
- Deleting a single assistant analysis record through `DELETE /analyses/{id}`
  stays allowed: the invocation's link becomes NULL, and the stored finding
  text stays readable (confirmed in M3.1, D9).

**Milestone.** M3.

### Q18 — Development provider: Groq

**Decision.** Groq is the primary live provider for development and
integration testing, through the OpenAI Python SDK and Groq's
OpenAI-compatible endpoint.

- `LLM_PROVIDER=groq` selects it.
- `GROQ_API_KEY` holds the key and `GROQ_MODEL` the model, both read from the
  environment; `GROQ_BASE_URL` defaults to Groq's OpenAI-compatible URL.
- No model identifier is hard-coded or defaulted.
- Provider configuration lives in `services/llm` and `Settings`, separate from
  agent logic.
- OpenAI and Ollama remain future providers behind the same abstraction:
  `OPENAI_*` and `OLLAMA_*` settings, enabled once validated.
- CI uses the scripted fake.

**Reasoning.** Low latency and cost for development; OpenAI-compatible API.

**Alternatives considered.** OpenAI as the primary provider; Ollama as the
primary provider (local hardware variance, weaker structured output on small
models).

**Consequences.** M2 selects the exact model after checking:

- availability on Groq;
- `json_schema` structured-output support;
- latency;
- cost.

The selection uses the opt-in live check. The model is recorded in
`.env.example` documentation only as an example, not as a code default.
`compose.yaml` and `.env.example` must pass the new variables through (M2).

**Milestone.** M2.

### Q19 — Conversation ownership: guests and authenticated users

**Decision.**

- **Columns:** every conversation has exactly one owner, held in
  `owner_guest_id` or `owner_user_id`.
- **Constraint:** a check requires exactly one of them to be non-null, so a
  conversation can never belong to a guest and a user at once.
- **Access checks:** each request resolves an `OwnerContext`. Dataset access
  and conversation access are checked independently:
  - creating a conversation needs dataset access;
  - reading or acting on a conversation needs conversation ownership **and**
    dataset access.
- **Mismatches:** an owner mismatch returns 404, which avoids revealing that
  the resource exists.
- **Claiming (future):** guest-to-account claiming moves a guest's datasets
  and conversations to the user in one transaction. It requires proof of the
  guest token, is idempotent for the same user, and returns 409 for a
  different user.
- **Dataset deletion** cascades to its conversations.
- **Out of scope for M1:** no authentication or guest-session functionality is
  implemented.

**Reasoning.** The public demo (Phase 7) needs guests, and accounts need to
keep their guest history.

**Alternatives considered.**

| Option | Why not chosen |
|---|---|
| A single nullable `owner_id` | Cannot tell guest from user apart |
| Two owner columns with no constraint | Allows dual ownership or no owner |

**Consequences.**

- M3 adds the owner columns and the constraint to `conversations`.
- `datasets` has no owner columns yet. Until it does, dataset access is a
  documented pass-through hook.
- **Decided in M3.1 (D8):** Phases 3–6 use one fixed `LOCAL_GUEST_ID`. This is
  acceptable only because the application stays private until Phase 7.
  Ownership is still checked on every request.

**Milestone.** M3 (schema, hooks); Phase 7 (auth, guest sessions, dataset
ownership, claiming).

### Q20 — Cancellation semantics

**Decision.** `POST /conversations/{id}/turns/{turn_id}/cancel` sets
`cancel_requested_at`. The runner checks the flag:

- before the graph starts;
- before each LLM call;
- after plan validation and before execution;
- between analysis steps;
- before interpretation.

The effect depends on when the flag is seen:

- **Before execution:** no step runs.
- **Between steps:** no further step starts; steps not yet started become
  `cancelled`.
- **During a running DuckDB operation:** the operation is **not** interrupted.
  It finishes or hits `ANALYSIS_QUERY_TIMEOUT_SECONDS`, and then the runner
  stops.
- **During an LLM call:** the call is not aborted. Its result is discarded and
  no further LLM call is made.

The turn ends with the distinct status `cancelled`. Completed analysis records
are kept; they are assistant-owned and deleted with the conversation (Q17).

Cancellation is idempotent: repeated requests give the same response, and
cancelling a finished turn changes nothing and reports its final status.

**Clarified in M3.1 (D10):** the runner checks the flag again when it saves the
result. A cancel accepted before that always ends the turn as `cancelled`, and
the answer is discarded.

**Reasoning.** Cancellation must be predictable. Immediate interruption of
DuckDB is not implemented, so it is not promised.

**Alternatives considered.** Cancelling the conversation rather than a turn
(could cancel the wrong, later turn); interrupting DuckDB
(`connection.interrupt()`; not implemented or verified — possible later
work).

**Consequences.** The client needs the turn id while the synchronous `POST`
is in flight. `GET /conversations/{id}` returns `active_turn`, and
`GET …/turns/{turn_id}` gives progress. A cancelled turn makes no
interpretation call; its message lists completed steps with links to their
results.

**Milestone.** M3 (status and columns), M5 (endpoint, checkpoints), M6
(button).

### 3.1 Revisions approved in M3.1

Numbered M3.1-D1 to M3.1-D13 here, because §4 uses D1–D15 for the old M1
drafts. Details are in [PHASE_03_M3_1_DESIGN.md](PHASE_03_M3_1_DESIGN.md) §13.

| # | Revision | Status | Affects |
|---|---|---|---|
| M3.1-D1 | Turn status `pending`, before `running` | Approved | Q14 |
| M3.1-D2 | `llm_calls` is kept | Approved | Confirms Q1 |
| M3.1-D3 | `llm_usage_daily` key is `(usage_date, scope, scope_id)`, never NULL | Approved | Q17 |
| M3.1-D4 | Budget: reserve, then settle, release or retain. HTTP errors are not assumed free | Approved, revised | Q17 |
| M3.1-D5 | Dataset and readiness handlers become `def` | Approved | Q10, I2 |
| M3.1-D6 | Composite foreign keys keep conversation, turn and dataset consistent, including each tool invocation with its plan and analysis record | Approved, corrected | Q7 |
| M3.1-D7 | Bounded dataset values in messages, with concrete size limits | Approved, revised | Q6, Q9 |
| M3.1-D8 | Fixed `LOCAL_GUEST_ID` while the application is private; isolation in Phase 7 before public deployment | Approved, revised | Q19, U1 |
| M3.1-D9 | A single assistant record can be deleted | Approved | Q17, U6 |
| M3.1-D10 | An accepted cancellation wins over a late answer | Approved | Q20 |
| M3.1-D11 | Only submitting messages and clarification answers needs the provider | Approved, revised | Q3, API |
| M3.1-D12 | Migration downgrade is refused while conversation data exists | Approved, revised | Q7 |
| M3.1-D13 | M3 is split into M3.2, M3.3 and M3.4 | Approved | Milestones |

Q1–Q20 otherwise stand. In particular Q1 (no checkpointer) and Q3
(synchronous turns) are unchanged.

### 3.2 Decisions approved for M3.3

Details are in the M3.1 design, §3.6, §6 and §7.

| # | Decision | Why |
|---|---|---|
| M3.3-1 | One lock order, starting with the dataset | Locking the conversation first deadlocked with dataset deletion |
| M3.3-2 | Recover an interrupted turn before looking for a duplicate request | A retry of the interrupted turn gets its result instead of a conflict |
| M3.3-3 | An assistant record and its invocation are created together and closed together | No half-linked or half-closed step |
| M3.3-4 | Finalising, cancelling and recovering close all open work through one routine | Nothing stays `running` after a turn |
| M3.3-5 | The PostgreSQL budget is the default; no LLM request is sent when it cannot record, even if the budget is unlimited | Unrecorded spending is worse than a failed request |
| M3.3-6 | Unknown usage is recorded as unknown, in the versioned manifest | An estimate must never look like a measurement |
| M3.3-7 | A failed closing is repeated only if it certainly changed nothing | Never charge twice, never lose a charge silently |
| M3.3-8 | `LOCAL_GUEST_ID` is `00000000-0000-4000-8000-000000000001` | Fixed for the private phases; not the nil UUID, which marks the global budget |
| M3.3-9 | No conversation renaming; the title comes from the first message | Not needed in Phase 3 |
| M3.3-10 | Stored plan: objective up to 500 characters, 10 steps and 128 KiB; structure only | Dataset checks belong to the M4 validator and run again before each step |

### 3.3 Decisions approved for M3.4

Details are in the M3.1 design, §15, and the final contracts in
[API_SPECIFICATION.md](API_SPECIFICATION.md).

| # | Decision | Why |
|---|---|---|
| M3.4-1 | Only create, list, get, delete and the message list. Sending messages, turn status, cancellation, plans and clarification answers stay in M5 | A turn accepted without the runner would block the conversation until its lease expired |
| M3.4-2 | Frontend types are updated in the frontend milestone (M6), not in M3.4 | No frontend changes in M3.4; the new analysis fields are additive |
| M3.4-3 | A deletion refused by a running turn returns 409 `{"detail": "...", "turn_id": "..."}` | The client can poll or cancel that turn; `detail` stays a string as everywhere else |
| M3.4-4 | Responses leave out the raw state, leases, owner ids, fingerprints, client message ids, provider and model; the pending clarification and last-plan summary come in M5 | Internal columns are not part of the contract |

---

## 4. Mapping from the M1 draft

| Draft | Final | Change at approval |
|---|---|---|
| D1 | Q2, Q18 | Groq chosen; provider-specific variables (`GROQ_*`) replace `LLM_API_KEY`/`LLM_MODEL`; prompt-only mode dropped (Q15) |
| D2, D3 | Unchanged | Fixed `StateGraph`; structured `AnalysisPlan` instead of native tool calling |
| D4 | Q1, Q14 | Added `conversation_turns`; lease moved from the conversation row to the turn row |
| D5 | Unchanged | In-process `submit_analysis` |
| D6 | Q3 | Unchanged, plus progress polling and the hosting-timeout condition |
| D7 | Q4, Q20 | Plan committed before execution; cancellation added |
| D8 (optional M4b) | Q5 | Now part of M4; buckets limited to month and quarter |
| D9 (send `top_values`) | Q6 | **Reversed:** values excluded by default |
| D10 | Q7, Q17 | Added `analysis_records.conversation_id` with cascade and a check constraint |
| D11 | Q9 | Evidence types and provenance specified |
| D12 | Q10 | Unchanged |
| D13 | Q18 | Ollama is a future provider through the same abstraction (Phase 6) |
| D14 | Q8 | Unchanged |
| D15 | — | Kept: `LLM_PROVIDER=disabled` by default; Phases 0–2 unaffected when disabled |

---

## 5. Remaining items

Struck-through items are decided. None of the open ones affects the M3 schema.

| # | Item | Needed before | Recommendation |
|---|---|---|---|
| U1 | ~~Owner identity in Phase 3~~ **Decided in M3.1 (D8):** one fixed `LOCAL_GUEST_ID` for all requests while the application is private. Isolated guest credentials, dataset owners, authentication and claiming are required in Phase 7 before public deployment | M3 | — |
| U2 | ~~Exact Groq model~~ **Decided in M2:** `openai/gpt-oss-120b`, set through `GROQ_MODEL` only (no code default, Q18). Live check (`pytest -m llm_live tests/live -s`, 3 runs per schema): IntentProbe 3/3 and PlanProbe 3/3, all in strict `json_schema` mode, no repairs, retries or fallbacks; median latency 1.3–1.7 s per call across three runs (details in PHASE_03 §14, "M2 verification"). Cost was not measured; revisit in M7 with the golden scenarios | M2 | — |
| U3 | ~~Python lock tool and upper bounds~~ **Decided in M2:** `pip-tools`, hashed `requirements.lock` / `requirements-dev.lock` generated in `python:3.12-slim` by `scripts/lock-backend-deps.sh`; CI and the backend Dockerfile install from `requirements-dev.lock`; all backend ranges bounded | M2 | — |
| U4 | Request duration: synchronous turns need at least 150 s. (a) The local stack; (b) the Phase 7 host and any proxy | (a) start of M5; (b) Phase 7 | Test with a slow request. If it is too short, lower the deadline or switch to `202` + polling or SSE (Q3); no migration is needed |
| U5 | Default limits (120 s turn, 5 plan steps, 8 LLM calls, 2 × 3 clarification questions, 4 concurrent turns) and M7 pass thresholds (e.g. ≥ 90% valid plans, 100% no unverified numbers) | M5 / M6 | Accept the defaults; agree the thresholds in M6 |
| U6 | ~~Deleting an assistant record through `DELETE /analyses/{id}`~~ **Decided in M3.1 (D9):** allowed; the invocation link becomes NULL and the finding text stays | M3 | — |
| U7 | Plan visibility before execution under synchronous turns (often too fast to see) | M6 | Accept; revisit with SSE |
| U8 | Dataset list endpoint and router so conversations survive a reload | M6 | Keep out of Phase 3 unless M6 usability testing shows it is needed |
| U10 | Whether Groq charges for error responses (M3.1-D4 assumes it may) | M7 | Check its documentation or billing data; release only statuses proven free |
| U9 | Items from the old PHASE_03 draft (SciPy/Statsmodels tests, Polars) | — | Backlog; hypothesis tests later as deterministic tools |

---

## 6. Deferred and explicitly rejected

- **Rejected:**
  - arbitrary SQL or code generation by the LLM;
  - HTTP self-calls from the agent;
  - unverified LLM-written prose;
  - Redis/Celery;
  - sending preview rows;
  - client-supplied provider URLs;
  - provider keys in frontend code.
- **Deferred:**
  - SSE streaming and resumable execution (Q3);
  - LangGraph checkpointer (Q1 upgrade path);
  - plan approval gate (Q4);
  - DuckDB interruption on cancel (Q20);
  - per-purpose models;
  - day/week/year buckets.
- **Deferred to Phase 7:**
  - BYOK, authentication, guest sessions and claiming;
  - IP rate limiting;
  - retention.
- **Deferred to other phases:**
  - Ollama Compose service and model detection (Phase 6);
  - reports and export (Phase 4).
