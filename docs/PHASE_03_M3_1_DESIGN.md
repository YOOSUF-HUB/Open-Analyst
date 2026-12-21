# Phase 3 M3.1 — Conversation Persistence: Architecture and Database Design

> **Status: approved; D6 corrected and verified on 2026-12-19.** D1–D13 are
> decided (§13). The correction closes a provenance gap in `tool_invocations`
> (§3.9). **M3.2 is implemented** (§12): engine, handlers, models and migration
> `d5e6f7a8b9c0`. **M3.3 is implemented** (§14): the persistence services and the
> stored budget, with no migration. §3.6, §6 and §7 describe them as built.
> **M3.4 is implemented** (§15): the five conversation endpoints and the
> analysis response fields, with no migration. §1 describes the code as it was
> before M3.2.

Builds on [phases/PHASE_03.md](phases/PHASE_03.md) §7 and
[PHASE_03_ARCHITECTURE_DECISIONS.md](PHASE_03_ARCHITECTURE_DECISIONS.md)
(Q1–Q20). "Tested" below means run against a throwaway PostgreSQL 16 with
scratch scripts that are not in the repository.

---

## 1. Existing architecture findings

### 1.1 What exists

| Area | Finding |
|---|---|
| Migrations | Linear: `a100747e3090` → `c3d4e5f60781` (head). `alembic check` reports no drift between models and migrations, so autogenerate starts clean |
| Models | `Dataset`, `AnalysisRecord`. No ORM relationships: cascades are done by the database. JSON is `JSONB` on PostgreSQL and `JSON` on SQLite. New timestamps should use `UTCDateTime` |
| Analysis persistence | `records.submit_analysis` commits `running`, executes with no open transaction, then commits the outcome. Conversation code follows the same rule |
| Tests | The main suite builds the schema on SQLite with `create_all`. `tests/postgres` uses the real migrations and truncates `analysis_records, datasets CASCADE` |
| API | Nested create/list, flat get/delete, `{"detail": …}`, sync `def` handlers (Phase 1 dataset routes are the exception) |
| Alembic | `env.py` uses its own `NullPool` engine, so the engine change does not affect it |

### 1.2 Problems to fix in M3

| # | Finding | Evidence |
|---|---|---|
| F1 | `get_db()` and `check_db_connection()` build an engine and pool on every call and never dispose of them. Connections close only when Python garbage-collects the engine | 200 strictly sequential uses: up to 19 connections open, 11 still open at the end |
| F2 | The LLM budget checks first and records after the response, so concurrent calls all pass. It is also per process and resets on restart | The same pattern on a table: limit 9,000, 20 concurrent calls of 3,000 → 60,000 recorded |
| F3 | The budget misses some usage: read timeouts and Groq's `json_validate_failed` responses record nothing, though tokens may have been used | `openai_compatible.py`, `_request` and `_map_status_error` |
| F4 | One shared pool introduces a stall that does not exist today. The Phase 1 dataset routes are `async def` with blocking DB calls. If the pool is full, such a route blocks the event loop, and the sync handlers holding the connections need that loop to release them | Reproduced with a 2-connection pool: a dataset request returned 500 after 3 s (the pool timeout) and two 0.2 s requests took 3.1 s. With a plain `def` route: all 200, 0.25 s in total |

### 1.3 Corrections to the M1 design

| # | Original M1 text | Problem | Approved correction |
|---|---|---|---|
| C1 | Turn status has no `pending` (Q14) | The M3 brief requires it | Add it (§5) |
| C2 | `llm_usage_daily` is unique on `(usage_date, scope, scope_id, provider)`, with `scope_id` NULL for `global` | PostgreSQL treats NULLs as distinct, so the upsert never matches. **Tested: 3 upserts made 3 rows**, so the budget would never be enforced | `scope_id NOT NULL`, with the nil UUID for `global` |
| C3 | `provider` is part of that key | One global budget spread over several rows cannot be enforced by one atomic update | Remove it; `llm_calls` records the provider |
| C4 | Usage is updated in the same transaction as the `llm_calls` insert | If the dataset is deleted mid-turn, the insert fails its foreign key and the rollback loses the usage | Settle usage first, in its own transaction |
| C5 | Recovery fails the "linked" analysis records | The link is written after the analysis returns, so a crash during execution leaves a record with no link | Find them by `conversation_id`, and write the link when the record is created (§6.4) |
| C6 | `conversation_id` is stored next to `turn_id` in three tables | Nothing stops the two from disagreeing | Composite foreign keys (§3) |
| C7 | `tool_invocations` refers to its plan and analysis record by id alone. The first version of this document kept that | **Tested:** PostgreSQL accepted links to a record of another conversation, of another dataset, and to a manual record | `tool_invocations.conversation_id` and two composite foreign keys (§3.9) |

The M3 brief's table list also omits **`llm_calls`**, which M1 approved. This
design keeps it: it is the only per-call audit, and findings refer to it
(PHASE_03 §11.4).

---

## 2. Proposed ER diagram

```mermaid
erDiagram
  datasets ||--o{ conversations : "CASCADE"
  datasets ||--o{ analysis_records : "CASCADE"
  conversations ||--o{ conversation_turns : "CASCADE"
  conversations |o--o{ analysis_records : "CASCADE, assistant only"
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
  llm_usage_daily {
    date usage_date PK
    varchar scope PK
    uuid scope_id PK
  }
```

`llm_usage_daily` has no foreign keys on purpose: no deletion can reach it.

---

## 3. Table-by-table schema

Conventions:

- Primary keys are application-generated `uuid`, except `llm_usage_daily`.
- `timestamptz` columns use `UTCDateTime`; `created_at` defaults to `now()`.
- Statuses are `varchar` with a CHECK, not PostgreSQL enums, so adding a value
  later is a simple migration and SQLite tests work.
- Every constraint is named explicitly.

This schema was created on top of the current migrations, with an existing
analysis record in place, and its constraints and cascades were tested.

### 3.1 `conversations`

| Column | Type | Null | Notes |
|---|---|---|---|
| id | uuid | no | PK |
| dataset_id | uuid | no | FK → `datasets` CASCADE |
| owner_guest_id, owner_user_id | uuid | yes | Exactly one set. No FK until Phase 7 |
| title | varchar(200) | yes | First user message, truncated |
| status | varchar(30) | no | `idle` · `awaiting_clarification` · `processing` |
| state | jsonb | no | Default `{}`. Small working state (PHASE_03 §7.2) |
| provider, model | varchar(30), varchar(100) | yes | Those of the latest accepted turn, for display. NULL until then, because a conversation can be created while the provider is disabled. `llm_calls` holds the actual values per call |
| last_seq, last_turn_no | integer | no | Default 0. Counters, changed under the row lock |
| created_at, updated_at | timestamptz | no | |
| last_message_at | timestamptz | yes | |

- **Unique:** `(id, dataset_id)`, the target of the `analysis_records` FK.
- **Check:** one owner, `(owner_guest_id IS NULL) <> (owner_user_id IS NULL)`;
  status values; counters ≥ 0.
- **Indexes:** `(dataset_id, created_at, id)` for the newest-first list and
  the cascade; partial indexes on each owner column where not null.

### 3.2 `conversation_turns`

| Column | Type | Null | Notes |
|---|---|---|---|
| id | uuid | no | PK |
| conversation_id | uuid | no | FK → `conversations` CASCADE |
| turn_no | integer | no | |
| input_kind | varchar(30) | no | `message` · `clarification_answer` |
| client_message_id | varchar(64) | no | Idempotency key from the client |
| request_fingerprint | char(64) | no | SHA-256 |
| status | varchar(20) | no | `pending` · `running` · `completed` · `failed` · `cancelled` |
| outcome | varchar(30) | yes | `answer` · `clarification` · `direct_reply` · `failure` · `cancelled` |
| current_node | varchar(40) | yes | Progress |
| steps_total, steps_completed | smallint | no | Default 0 |
| lease_expires_at | timestamptz | no | Set at insert and reset at claim |
| cancel_requested_at | timestamptz | yes | |
| error_code | varchar(40) | yes | |
| created_at | timestamptz | no | |
| started_at, finished_at | timestamptz | yes | |

- **Unique:** `(id, conversation_id)`; `(conversation_id, turn_no)`;
  `(conversation_id, client_message_id)`.
- **Partial unique:** `(conversation_id) WHERE status IN ('pending','running')`,
  which allows one active turn per conversation.
- **Check:** status and input kind values; `running` and `completed` need
  `started_at`; `finished_at` is set exactly for terminal statuses; `failed`
  needs `error_code`; `0 ≤ steps_completed ≤ steps_total`.

### 3.3 `conversation_messages`

| Column | Type | Null | Notes |
|---|---|---|---|
| id | uuid | no | PK |
| conversation_id, turn_id | uuid | no | Composite FK → turns `(id, conversation_id)` CASCADE |
| seq | integer | no | > 0 |
| role | varchar(20) | no | `user` · `assistant` |
| kind | varchar(30) | no | `text` · `clarification_request` · `clarification_answer` · `plan` · `findings` · `notice` · `error` |
| content | text | no | Plain text |
| payload | jsonb | yes | Structured part; content limits in §4.4 |
| created_at | timestamptz | no | |

- **Unique:** `(conversation_id, seq)`, which also serves paging.
- **Check:** role, kind, `seq > 0`; size ceilings (§4.5):
  `length(content) <= 20000`, and on PostgreSQL only
  `octet_length(payload::text) <= 262144`.
- **Index:** `(turn_id)`.

### 3.4 `analysis_plans`

| Column | Type | Null | Notes |
|---|---|---|---|
| id | uuid | no | PK |
| conversation_id, turn_id | uuid | no | Composite FK → turns CASCADE |
| objective | text | no | |
| plan | jsonb | no | Validated `AnalysisPlan` |
| status | varchar(30) | no | `validated` · `executing` · `completed` · `partially_completed` · `failed` · `cancelled` · `rejected` |
| validation_issues | jsonb | yes | |
| prompt_version | varchar(20) | no | |
| created_at, updated_at | timestamptz | no | |

- **Unique:** `(turn_id)`, at most one plan per turn; `(id, conversation_id)`,
  the target of the `tool_invocations` FK. **Check:** status.
- **Index:** `(conversation_id, created_at)`.

### 3.5 `tool_invocations`

| Column | Type | Null | Notes |
|---|---|---|---|
| id | uuid | no | PK |
| conversation_id | uuid | no | Part of both composite FKs below |
| plan_id | uuid | no | Composite FK → `analysis_plans` CASCADE |
| step_no | smallint | no | Order; added because `s10` sorts before `s2` |
| step_id | varchar(20) | no | `s1`… |
| tool_name | varchar(50) | no | Registry name |
| arguments | jsonb | no | Validated request |
| status | varchar(20) | no | `pending` · `running` · `completed` · `failed` · `cancelled` |
| analysis_record_id | uuid | yes | Composite FK → `analysis_records`; only this column is set to NULL |
| error_code, error_message | varchar(40), text | yes | User-safe |
| started_at, finished_at | timestamptz | yes | |
| duration_ms | integer | yes | |

- **FK:** `(plan_id, conversation_id)` → `analysis_plans (id, conversation_id)`
  `ON DELETE CASCADE`.
- **FK:** `(analysis_record_id, conversation_id)` →
  `analysis_records (id, conversation_id)`
  `ON DELETE SET NULL (analysis_record_id)`. PostgreSQL only; see §3.9 for
  SQLite.
- **Unique:** `(plan_id, step_no)`; `(plan_id, step_id)`;
  `(analysis_record_id)`.
- **Check:** status; `step_no > 0`; `finished_at` set exactly for terminal
  statuses.
- **Do not add** a check that `completed` needs `analysis_record_id`. It would
  block deletion of the analysis record.

### 3.6 `llm_calls`

Metadata only; **no prompt or response content**.

| Column | Type | Null | Notes |
|---|---|---|---|
| id | uuid | no | PK |
| conversation_id, turn_id | uuid | no | Composite FK → turns CASCADE |
| purpose | varchar(40) | no | Node name |
| provider, model | varchar(30), varchar(100) | no | |
| prompt_version | varchar(20) | no | |
| structured_mode | varchar(20) | yes | |
| context_manifest | jsonb | yes | Versioned structure, below: references, reason codes and usage counts, never values |
| input_tokens, output_tokens | integer | no | ≥ 0 |
| usage_estimated | boolean | no | |
| latency_ms | integer | yes | |
| attempts, requests | smallint | no | |
| status | varchar(20) | no | `completed` · `failed` |
| error_code | varchar(40) | yes | |
| created_at | timestamptz | no | |

- **Check:** status; tokens ≥ 0. **Index:** `(turn_id)`.

**`context_manifest`, version 1** (M3.3). Two separate sections, validated
before they are stored:

```json
{
  "version": 1,
  "context": {"items": [{"kind": "column", "ref": "c0", "reason": "in_profile"}]},
  "usage": {"reported_requests": 1, "unknown_requests": 1, "retained_tokens": 2700}
}
```

- `context` says what was sent to the model. It is filled in from M4 on. `kind`
  and `reason` are short codes and `ref` is an internal reference such as `c0`.
  Their patterns allow no spaces, so free text is refused. The code that builds
  the context must still never use a column name or value as a reference.
- `usage` says how many requests reported their usage, how many did not, and how
  many tokens were retained in the budget for those that did not.
- **Unknown usage is not estimated usage.** `input_tokens` and `output_tokens`
  hold only what the provider reported, so they are a lower bound when
  `unknown_requests` is above zero. `usage_estimated` stays `false`; it is
  reserved for a real estimate, which nothing stores today.
- `llm_usage_daily` is authoritative. Never correct the budget from this table.

A different structure gets a new `version`; stored rows are not rewritten.

### 3.7 `llm_usage_daily`

| Column | Type | Null | Notes |
|---|---|---|---|
| usage_date | date | no | UTC day |
| scope | varchar(20) | no | `global` · `guest` · `user` |
| scope_id | uuid | no | Nil UUID for `global`, otherwise the owner id |
| input_tokens, output_tokens | bigint | no | Actual usage reported by the provider |
| retained_tokens | bigint | no | Reservations kept because the real usage is unknown (§7.2) |
| reserved_tokens | bigint | no | Reservations of requests in flight |
| calls | integer | no | Logical generation calls (§7.3) |
| http_requests | integer | no | HTTP attempts, including retries and repairs (§7.3) |
| created_at, updated_at | timestamptz | no | |

- **Primary key:** `(usage_date, scope, scope_id)`. **No foreign keys.**
- **Check:** scope values; all counters ≥ 0; `scope = 'global'` exactly when
  `scope_id` is the nil UUID. This last check is PostgreSQL only
  (`ddl_if(dialect="postgresql")`), because SQLite stores UUIDs without
  dashes and the literal would not match.

### 3.8 `analysis_records` (additive)

| Column | Type | Null | Notes |
|---|---|---|---|
| origin | varchar(20) | no | Server default `manual`; `manual` · `assistant` |
| conversation_id | uuid | yes | Set only for assistant analyses |

- **FK:** `(conversation_id, dataset_id)` → `conversations (id, dataset_id)`
  CASCADE. An assistant analysis therefore cannot point at a dataset other
  than its conversation's. Manual rows skip it because `conversation_id` is
  NULL.
- **Unique:** `(id, conversation_id)`, the target of the `tool_invocations` FK.
- **Check:** origin values;
  `(origin = 'assistant') = (conversation_id IS NOT NULL)`.
- **Index:** partial, `(conversation_id) WHERE conversation_id IS NOT NULL`.

### 3.9 Provenance integrity (D6, corrected)

An invocation, its plan and its analysis record always belong to the same
conversation, and therefore to the same dataset:

```
tool_invocations (plan_id, conversation_id)            → analysis_plans   (id, conversation_id)
tool_invocations (analysis_record_id, conversation_id) → analysis_records (id, conversation_id)
analysis_records (conversation_id, dataset_id)         → conversations    (id, dataset_id)
```

- A **manual** record has no `conversation_id`, so an invocation can never
  match it.
- A NULL `analysis_record_id` skips the second key. That is the normal state of
  a step that has not run, has failed, or whose record was deleted.
- `SET NULL` must name the column. A plain `SET NULL` would also clear
  `conversation_id`, which is NOT NULL, so deleting a record would fail. The
  column list needs PostgreSQL 15+ (we use 16) and **SQLAlchemy 2.0.40+**.
  Versions 2.0.36 and 2.0.39 refuse to compile it, so M3.2 raised the lower
  bound in `pyproject.toml` to 2.0.40.

**PostgreSQL and SQLite.** PostgreSQL is authoritative. SQLite, used only by
the main test suite, has no column list for `SET NULL`:

| Constraint | PostgreSQL | SQLite |
|---|---|---|
| Invocation → plan, composite | Yes | Yes |
| Invocation → record | Composite, `fk_invocations_record` | `analysis_record_id` only, `fk_invocations_record_sqlite`, plain `SET NULL` |
| Link to another conversation's record or a manual one | Rejected | **Accepted** |

Both versions are declared on the model with `ddl_if(dialect=…)`. Tests of
rejected record links must therefore run in `tests/postgres`; a SQLite test
cannot prove them.

**Alembic.** Alembic ignores `ddl_if` when comparing, so `alembic check` would
report the SQLite-only key as missing from PostgreSQL. M3.2 adds one
`include_object` filter in `env.py`. It skips only a model-side foreign key
with exactly that name; no comparison is turned off. Tested with the filter: a
matching schema is clean, and these are still reported: a missing plan or
record key, a record key with plain `SET NULL` or a single column, a missing
unique constraint, an extra column, and a changed type.

One case stays hidden: the SQLite-only key actually existing in PostgreSQL. It
would be redundant rather than harmful. A PostgreSQL test must compare the
exact list of foreign keys on `tool_invocations`.

**Tested** on PostgreSQL 16, over the real migrations, with every step
committed:

| Case | Result |
|---|---|
| Plan and record of the same conversation; step without a record | Accepted |
| Plan of another conversation | Rejected by the plan key |
| Record of another conversation or dataset, or a manual record (insert or update) | Rejected by the record key |
| Moving an invocation to another conversation | Rejected by the plan key |
| Delete one record | Invocation unchanged except for its NULL link |
| Delete a conversation or dataset | Cascades fully; other conversations, and manual records of a kept dataset, remain |
| Records that existed before the change | Unchanged, `manual` |

---

## 4. Relationship and ownership model

### 4.1 Provenance

`conversation → turn → analysis_plan → tool_invocation → analysis_record`.
Results live only in `analysis_records.result`. Everything else refers to them.
Composite foreign keys keep the whole chain within one conversation and one
dataset (§3.9).

### 4.2 Deletion

| Action | Removed | Kept |
|---|---|---|
| Delete a conversation (409 while a live turn exists) | Its turns, messages, plans, invocations, `llm_calls` and assistant records | Manual records, `llm_usage_daily` |
| Delete a dataset (Phase 1 behaviour unchanged) | Its conversations with all of the above, and all its analysis records | `llm_usage_daily` |
| Delete one analysis record | That record; the invocation's link becomes NULL | Invocation, plan, findings text |

All three were tested. Deleting a dataset during a turn makes the runner's next
write fail, and the turn stops.

### 4.3 Ownership

**Open Analyst stays private and local until Phase 7. Public deployment is
deferred until then.** The fixed guest owner below is acceptable **only**
because of this: it gives no isolation between callers.

Phases 3–6:

- Every conversation has exactly one owner, enforced by the database.
- `resolve_owner()` returns one documented constant, `LOCAL_GUEST_ID`, as
  `owner_guest_id` for every request. It is stored like a real guest id, so
  Phase 7 changes the resolver, not the schema.
- Conversation ownership is still checked on every request, even though there
  is only one owner. Queries filter by owner in SQL.
- Dataset and conversation authorization are separate functions:
  - `can_access_dataset` allows everything until datasets have owners;
  - `can_access_conversation` compares the owner columns.
- A failure of either returns 404.
- No Supabase authentication and no real guest credentials.

**Required in Phase 7, before any public deployment:**

1. Isolated guest credentials, issued and verified by the server.
2. Authentication, with owners on datasets and real dataset authorization.
3. The conversation check on `GET /datasets/{id}/analyses` and
   `GET`/`DELETE /analyses/{id}`, which also return assistant records.
4. Guest-to-account claiming.
5. A decision on existing `LOCAL_GUEST_ID` data. It must not be reachable by
   public guests, and it cannot be claimed.

### 4.4 Dataset content in conversation history

Messages never store datasets, previews, `filter` or `sort` result sets, or
copies of analysis results. They hold only what is needed to redraw what the
user saw. Two kinds of dataset value are allowed, within §4.5:

| Where | What |
|---|---|
| `clarification_request` payload, and `conversations.state` while it is pending | Candidate category values offered to the user (PHASE_03 §8.3) |
| `findings` payload | The result cells a finding cites, such as "North: 40.5" |

Opening a result loads it through `GET /analyses/{id}`. Filter values in plans
and tool arguments come from the user's own input or selection.

### 4.5 Message and payload limits

| Limit | Setting | Default | Maximum | When exceeded |
|---|---|---|---|---|
| User message | `CONVERSATION_MAX_MESSAGE_CHARS` | 4,000 characters | 10,000 | 422 |
| Assistant message | `CONVERSATION_MAX_ASSISTANT_MESSAGE_CHARS` | 12,000 characters | 20,000 | Optional parts are dropped in a fixed order and the message says so |
| Message payload, and `conversations.state` | `CONVERSATION_MAX_PAYLOAD_BYTES` | 131,072 bytes of UTF-8 JSON | 131,072 | Same as above |
| Candidate values per question | `CONVERSATION_MAX_CANDIDATE_VALUES` | 6 | 6 | Only the most frequent are offered |
| Length of a candidate value | `CONVERSATION_MAX_CANDIDATE_VALUE_CHARS` | 120 characters | 120 | The value is **not offered**. A shortened value would no longer match the data |
| Cited cells per findings message | `CONVERSATION_MAX_CITED_CELLS` | 48 | 48 | The last findings are dropped and counted |
| Size of a cited value | `CONVERSATION_MAX_CITED_VALUE_CHARS` | 200 characters | 200 | Shortened and marked `truncated`. Numbers are always stored in full |

**Why these fit the workflow:**

- A findings message has at most 8 findings with 6 references each, so 48
  cells never cuts off a valid one.
- Its text is about 7,000 characters at most: a 600-character summary, 8 × 400
  for findings, plus limitations and operations.
- Tested: the largest findings payload, using only 4-byte characters, is
  113 KB. The same payload in plain ASCII is 38 KB.
- The candidate limits equal M1's option limits (6 options, 120-character
  labels, at most 3 questions). A user can type a value that is not offered.

Related bounds: a limitation is at most 300 characters and a follow-up 200. A
cited column is stored as its index plus a label of at most 200 characters, so
a very long header cannot inflate the payload.

**Where limits are enforced,** in order:

| Layer | What it does | Milestone |
|---|---|---|
| Request schema and route | Rejects oversized user input with 422 before a turn exists. Schemas hold the maximum; settings can only tighten it, as for analysis limits | M5 |
| Clarification and findings builders | Select and shorten values as in the table | M4, M5 |
| `services/conversation` | The only write path for messages and state. Checks the final sizes and refuses; it never shortens silently | M3.3 |
| Database CHECKs | Fixed ceilings of 20,000 characters and 256 KiB, as a last guard. The payload ceiling is higher because PostgreSQL formats JSON with extra spaces | M3.2 |

If the store refuses a message, that is a bug in a builder: the turn ends
`failed` with `output_too_large` and a short fixed message. M3.2 adds only the
CHECKs; each setting arrives with the code that first uses it.

---

## 5. Turn lifecycle state machine

```mermaid
stateDiagram-v2
  [*] --> pending: accept (insert)
  pending --> running: claim
  pending --> cancelled: cancel
  pending --> failed: lease expired
  running --> completed: finalise
  running --> failed: error, deadline or lease expired
  running --> cancelled: cancel observed
  completed --> [*]
  failed --> [*]
  cancelled --> [*]
```

| State | Meaning |
|---|---|
| `pending` | Accepted and stored; nothing has run |
| `running` | Claimed by one runner |
| `completed` | Finished, including clarification questions and direct replies |
| `failed` | `error_code` says why: `interrupted`, `timeout`, `llm_unavailable`, … |
| `cancelled` | The user cancelled it. Completed analyses are kept |

- Terminal states never change, and a turn is never run twice. To try again,
  the client sends a new message with a new `client_message_id`.
- **`pending` in Phase 3:** turns are synchronous (Q3), so accept and claim
  happen in one transaction and clients never see `pending`. It exists so that
  a later move to `202` plus polling needs no migration.
- **Conversation status** changes in the same transaction as the turn:
  `processing` while a turn is active, then `awaiting_clarification` or `idle`.

**Cancellation.** Cancelling locks the turn in the usual order (§6.5) and sets
`cancel_requested_at`, keeping the first timestamp.

- A `pending` turn, or a running one whose lease has expired, becomes
  `cancelled` at once. A finished turn is unchanged, and its final status is
  returned.
- The runner checks the flag at the Q20 checkpoints **and again when
  finalising**, under the row lock. If it is set, the turn ends `cancelled`,
  even if it was about to complete or fail, and any answer is discarded. An
  accepted cancel therefore always ends as `cancelled`, never as a late answer.

### 5.1 Synchronous execution and the turn deadline

Phase 3 keeps the approved synchronous model (Q3): `POST …/messages` returns
when the turn ends.

**What this means:**

- The client waits for the whole turn and sees progress only by polling.
- If the client disconnects, the turn still finishes and is stored. Repeating
  the same `client_message_id` returns it.
- If the process dies, the turn is recovered as `failed`. It is not resumed.

**Deadline:** `CONVERSATION_TURN_TIMEOUT_SECONDS`, 120 s from the claim. The
runner checks it before each piece of work:

| Work | Rule |
|---|---|
| Finalising | 5 s is always kept back |
| One logical LLM call | Starts only if at least 10 s remain after that. Its total limit is the smaller of `LLM_REQUEST_TIMEOUT_SECONDS` (60) and the time left |
| HTTP retries, backoff and the repair attempt | All happen **inside** that one limit. A fast failure can be retried; a 60 s read timeout uses it up |
| One analysis step | Starts only if 60 s remain: 30 s DuckDB limit, 10 s to load the file, 15 s to interpret, 5 s to finalise |
| Steps that cannot start | `failed` with `timeout`. The completed steps are still interpreted |
| Deadline reached | Turn `failed` with `timeout`; completed analyses are kept |

A typical turn is far shorter: M2 measured 1.3–1.7 s per LLM call. Five steps
at their 30 s limit would not fit, which is why each start is checked.

**The deadline is not exact.** HTTP timeouts apply to each network phase rather
than to the whole request, and the DuckDB limit does not cover loading the
file. The 30 s lease grace absorbs normal overruns. Beyond that, recovery and
the status check (§6.3) stop a late runner from writing.

**No database transaction is open** during an LLM call, a file load, a DuckDB
run or a backoff wait (§6.5).

**Environment requirement, to be met before the M5 turn runner is built:**
every layer between client and backend must allow a request of **at least
150 s** (deadline plus grace) with no response bytes. Until Phase 7 that is the
local Docker Compose stack, with no proxy in between; confirm it with a
deliberately slow request at the start of M5. Phase 7 must confirm it for the
chosen host. If it cannot be met, lower the deadline or go asynchronous.

**Moving to asynchronous execution later** needs no migration:

- `pending` already exists, and accept and claim are separate operations;
- the runner takes a turn id and loads everything from the database, never from
  the HTTP request;
- progress, results and cancellation are already read from the database.

What would change is the API (`202` plus polling) and where the runner runs.
Phase 3 adds no Redis, Celery or LangGraph checkpointer.

---

## 6. Idempotency and lease strategy

### 6.1 Accepting a turn

Before the transaction: check ownership, then look for a replay of the same
`client_message_id`. Replays must work even when the assistant is disabled or
busy. For a new message, check that the provider is available (503 if not;
nothing is stored) and take a process slot. Then, in one short transaction:

1. Lock the dataset, then the conversation (§6.5).
2. Recover an expired active turn, if there is one.
3. Look for the same `client_message_id` again.
4. If another turn is active, return 409 with its `turn_id`.
5. Insert the turn and user message, claim the turn, and commit.

Recovery comes **before** the lookup, because the request may be a retry of the
interrupted turn itself. It then gets that turn's stored `interrupted` result
instead of a 409 for a turn that no longer runs.

| Duplicate case | Response |
|---|---|
| Same id and content, turn finished | 200 with the stored response, whatever the final status |
| Same id and content, turn active | 409 with `turn_id` |
| Same id, different content | 422 |
| Different id while a turn is active | 409 with `turn_id` |

The fingerprint is the SHA-256 of canonical JSON holding the input kind and the
content or answers exactly as stored. The unique indexes remain the final
guard. Tested: 20 simultaneous starts created one turn.

### 6.2 Claiming

```sql
UPDATE conversation_turns
SET status = 'running', started_at = :now, lease_expires_at = :lease
WHERE id = :turn AND status = 'pending' AND lease_expires_at > :now;
```

`:now` is the database's `clock_timestamp()`, read after the locks are taken
(§6.3).

One affected row means the claim succeeded. Tested: 20 simultaneous claims had
one winner.

### 6.3 Leases

- Lease = claim time + `CONVERSATION_TURN_TIMEOUT_SECONDS` (120) +
  `CONVERSATION_TURN_LEASE_GRACE_SECONDS` (30).
- Times come from the **database clock**, so instances with different clocks
  agree. They use `clock_timestamp()`, not `now()`: `now()` is when the
  transaction started, which can be long ago after waiting for a lock.
- There is no heartbeat. The runner stops itself at the deadline, so a fixed
  lease is enough.
- No lease token is needed, because a turn is claimed at most once. The
  condition `status = 'running'` on every runner write is the fence. If a
  later phase re-queues turns, it must add an attempt number.

A runner can outlive its lease, for example when a laptop sleeps mid-turn. If
the turn has been recovered meanwhile, its next write matches no row and it
stops. Tested: finalise against recover, 50 times, exactly one winner each
time.

### 6.4 Recovery

Recovery runs when a request touches a conversation whose active turn has an
expired lease. In one transaction it:

1. Locks the dataset, the conversation and the turn, and checks the lease again.
2. Sets the turn to `cancelled` if a cancel was requested, otherwise `failed`
   with `interrupted`.
3. Closes its open invocations and plan.
4. Fails the conversation's `running` assistant analysis records. Only one
   turn can be active, so they all belong to this one. Manual records are
   untouched.
5. Adds a notice message and recomputes the conversation status.

Finalising, cancelling and recovering all end a turn through **one** routine, so
every ending closes the open records, invocations and plan. The final plan
status follows from its steps: all completed → `completed`, some →
`partially_completed`, none → `cancelled` for a cancelled turn, otherwise
`failed`.

The list endpoint does not write. It shows an expired turn as no longer
processing.

Two small changes to `records.py` support this:

- an optional provenance argument creates the assistant record and links its
  invocation in **one** transaction, and closes both in **one** transaction;
- both transactions take the conversation locks and check that the turn is still
  running, so a late runner cannot overwrite a record that recovery has just
  failed. Its result is discarded.

Without the argument, results, statuses and errors are exactly as in Phase 2.

### 6.5 Transaction rules

1. No transaction stays open during an LLM call, a DuckDB run or a wait.
2. Any transaction that changes more than one conversation table takes its locks
   in this order (`conversation/locking.py`) and may skip levels, but never go
   back up:

   | Level | Row | Lock |
   |---|---|---|
   | 1 | Dataset | `FOR KEY SHARE` |
   | 2 | Conversation | `FOR NO KEY UPDATE` |
   | 3 | Turn | `FOR NO KEY UPDATE` |
   | 4 | Analysis records, by id | `FOR NO KEY UPDATE` |
   | 5 | Plan | `FOR NO KEY UPDATE` |
   | 6 | Tool invocations, by step | `FOR NO KEY UPDATE` |

   - The **dataset comes first** because deleting a dataset locks it exclusively
     and then cascades into the conversation tables. Its cascade therefore never
     meets a conversation transaction half way. Conversations on the same
     dataset do not block each other. Tested with 1,350 mixed operations: 240
     deadlocks with conversation-first locking, none with dataset-first.
   - Deleting an **assistant** analysis record uses the same order, because its
     cascade changes the invocation. Manual analyses need none of these locks.
   - Exempt: single-row writes (turn progress and the `llm_calls` audit).
3. Do not use plain `FOR UPDATE` on the conversation. It conflicts with
   foreign-key checks. Tested: plain `FOR UPDATE` deadlocked against a runner
   inserting a child row; `FOR NO KEY UPDATE` did not.
4. Budget updates use their own transaction, never combined with these.

---

## 7. LLM usage accounting strategy

### 7.1 Reserving

Every HTTP request to the provider gets its own reservation, including retries
and repairs. The reservation is the estimated input plus the maximum output.

```sql
INSERT INTO llm_usage_daily (usage_date, scope, scope_id)
VALUES (:day, 'global', :nil) ON CONFLICT DO NOTHING;

UPDATE llm_usage_daily
SET reserved_tokens = reserved_tokens + :r,
    http_requests = http_requests + 1,
    calls = calls + :first_request_of_call
WHERE usage_date = :day AND scope = 'global' AND scope_id = :nil
  AND input_tokens + output_tokens + retained_tokens + reserved_tokens + :r <= :limit;
-- 0 rows: refused, nothing is sent
```

PostgreSQL re-checks the condition after waiting for the row lock, so this is
safe across threads and instances. Tested: limit 100,000, 50 simultaneous
reservations of 3,000 → exactly 33 granted.

The request is sent with no transaction open.

### 7.2 Closing a reservation

Each reservation is closed **once**, by one of three updates:

| Outcome | Update | When |
|---|---|---|
| **Settle** | `reserved −r`; actual input and output added | The provider returned usage, including for refusals and for invalid or cut-off output |
| **Release** | `reserved −r`; `http_requests −1` | The request is known never to have reached the provider: connection refused, connect timeout, or no free local connection |
| **Retain** | `reserved −r`; `retained +r` | Everything else: read or write timeout, connection lost after sending, **any HTTP error status**, or a success without usage figures |

- **HTTP errors are not assumed to be free.** That includes 4xx, 429, 5xx and
  Groq's `json_validate_failed`. If an error body reports usage, it is settled
  with that. A status may move to "release" only when provider documentation
  or billing data proves it is not charged, and the evidence is recorded here.
  **No status qualifies today.**
- **Telling the cases apart:** tested against the OpenAI SDK, which keeps the
  original error as the cause. `ConnectTimeout`, `PoolTimeout` and
  `ConnectError` mean not sent. Any other cause is treated as sent.
- **The budget cannot be reached when reserving:** nothing is sent, also with an
  unlimited budget. The call fails with `budget_unavailable`. There is no
  fallback to counting in memory.
- **A closing update fails:** the LLM's answer is kept, and the amount stays in
  `reserved_tokens` and keeps counting. The process tries the same closing again
  before its next reservation and at shutdown.
- **The connection is lost during COMMIT,** so the result is unclear: the
  transaction id, read before committing, is looked up with `pg_xact_status`.
  The closing is repeated only if that says `aborted`. If it cannot be
  determined, the closing is never repeated.
- **Crash:** the open reservations of that day cannot be told apart from those
  of other processes, so they keep counting until the UTC day ends.
- **Past days:** the first reservation of each day in a process moves what is
  still reserved on days at least two days old to `retained_tokens`. Two days,
  so that a request made just before midnight is never affected.

### 7.3 What `calls` and `http_requests` count

| Level | Meaning | Where recorded |
|---|---|---|
| **Logical call** | One `generate_structured` call | `llm_usage_daily.calls`; one `llm_calls` row |
| **Generation attempt** | The first try, or the single repair | `llm_calls.attempts` (1 or 2) |
| **HTTP request** | One request sent, or possibly sent, to the provider | `llm_usage_daily.http_requests`; `llm_calls.requests` |

- `calls` goes up with the first reservation of a logical call and never goes
  down. A call refused by the budget before sending anything is not counted;
  its `llm_calls` row is `failed` with 0 requests.
- With default settings one logical call makes at most 7 HTTP requests: 3 for
  the first attempt, 3 for the repair and 1 for a structured-mode fallback.
- `CONVERSATION_MAX_LLM_CALLS_PER_TURN` (8) counts **generation attempts**, as
  M1 says repairs are included.

### 7.4 No double counting

- A token amount is in exactly one column at a time, so the total used is
  always `input + output + retained + reserved`.
- Closing moves the amount in a single update. The in-process reservation
  object refuses to be closed twice.
- Only the ledger writes to the budget. `StructuredResult.usage`, which already
  adds up the attempts, and `llm_calls` are for audit and must never be added
  to it.
- `global` and owner rows record the same tokens from two viewpoints. Never add
  them together.

Tested with 20 threads, mixed outcomes and simulated crashes: all five counters
matched the expected totals exactly and the limit held.

### 7.5 Rules

- **Day:** a reservation is closed on the day it was made, so a call across
  midnight is charged once.
- **Input estimate:** UTF-8 bytes ÷ 3, including the JSON schema. This is more
  cautious than today's characters ÷ 4. The limit can be exceeded only by
  estimation error.
- **Refusal (429):** if actual plus retained usage leaves no room, `Retry-After`
  runs until midnight UTC. If only requests in flight are in the way, it is
  short.
- **Limit 0** means unlimited. Usage is still recorded.
- **A limit below one reservation** refuses every call. `.env.example` says so.

### 7.6 Attribution and independence

Each update is applied to two rows in one transaction, always in this order:
the `global` row, which enforces the limit, then the owner's row (`guest` or
`user`), which only records in Phase 3. Phase 7 can add per-owner limits
without a migration. It must also carry over a guest's usage for the day when
an account is claimed, or claiming would reset a personal limit.

The table has no foreign keys, so deleting a conversation or dataset cannot
change it (tested). `llm_calls` is written in a **separate** transaction after
the budget is closed, once per logical call, so a failed audit insert cannot
undo usage.

### 7.7 Code (M3.3)

`DailyTokenBudget.check()` / `record()` became `reserve()` / `settle()` /
`release()` / `retain()`. `PostgresUsageLedger` (`services/llm/ledger.py`) is the
default. `InMemoryUsageLedger` has the same behaviour and must be passed in
explicitly, as tests do. Successful and failed calls both report their attempts,
requests and usage (`CallAccounting`), and every LLM error has a stable `code`
for `llm_calls`. The `generate_structured` signature did not change.

One M2 behaviour changed: a 200 response whose body is not valid now raises
`LLMUnavailableError` at once. It used to escape as an untyped error. It is not
retried, because the request was probably charged.

---

## 8. SQLAlchemy engine lifecycle proposal

| Aspect | Proposal |
|---|---|
| Creation | `get_engine()` creates one engine on first use, guarded by a lock. The app still starts when the database is down |
| Sessions | One `sessionmaker` bound to it. `get_db()` keeps its signature, so routes and test overrides do not change |
| Shutdown | `dispose_engine()` in the existing lifespan, after `close_shared_http_client()`, in `finally`. It resets the global, so repeated `TestClient` lifespans work |
| Readiness | `check_db_connection()` uses the same engine |
| Workers | Each process has its own engine, created after start-up |
| Settings | `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=10`, new `DB_POOL_TIMEOUT_SECONDS=5` (SQLAlchemy's default is 30). Also add them to `compose.yaml` and `.env.example` |
| Pool exhausted | Return 503 with `Retry-After` instead of a generic 500 |

**Required with this change (F4, D5):** make the six dataset handlers and the
readiness handler plain `def`. Only `upload_dataset` uses `await`, and it can
read through `file.file.read(...)`. Responses do not change. M1 listed this as
out of scope (I2), but the shared pool turns it from a slowdown into failed
requests.

Capacity: FastAPI's default threadpool allows 40 threads against 15
connections. This works because sessions hold a connection only during short
transactions. With several instances, size the pool against the Supabase limit
in Phase 7.

---

## 9. Migration sequence

One Alembic revision (as approved in M1), `down_revision = c3d4e5f60781`.
Upgrade order follows the foreign keys:

1. `conversations`
2. `conversation_turns`
3. `conversation_messages`, `analysis_plans`
4. `analysis_records`: add columns, then unique constraint, FK, checks and index
5. `tool_invocations`, `llm_calls`
6. `llm_usage_daily`

| Topic | Assessment |
|---|---|
| Existing rows | Become `manual` through the server default; no data migration. PostgreSQL 11+ does not rewrite the table |
| Locks | The unique constraint, FK, checks and index briefly block writes to `analysis_records`. Use `SET LOCAL lock_timeout = '5s'`, so it fails and can be retried instead of queueing behind a long query |
| Old code, new schema | Works: inserts without `origin` get `manual` |
| New code, old schema | Fails. **Migrate before deploying the code** |
| API | `origin` and `conversation_id` are added to analysis responses; nothing is removed |
| Downgrade | Refused while conversation data exists (§9.1) |
| Autogenerate | Review by hand: checks, partial indexes and `ddl_if` are not fully detected. The migration is written for PostgreSQL and must not create the SQLite-only key (§3.9) |

### 9.1 Downgrade

The downgrade never deletes conversations or analysis records. It first runs a
check in the same transaction:

1. Lock `conversations` and `analysis_records`, so nothing can be added between
   the check and the drop.
2. Count conversations and assistant analysis records.
3. If either count is above zero, raise an error. Nothing changes and the
   database stays at the current revision.

```
Downgrade refused: 12 conversation(s) and 30 assistant analysis record(s) exist.
HINT: Back up the database, then remove or convert this data; see docs.
```

The check is a SQL `DO` block, so it also protects scripts generated with
`alembic downgrade --sql`.

**With no conversations, the downgrade runs normally** and keeps every manual
analysis record. It also drops `llm_usage_daily`. That does not block it, but
the migration logs a warning with the row count, because the day's budget
restarts from zero after a later upgrade.

**If the operator still wants to go back:**

1. Stop the backend.
2. Back up: `pg_dump -Fc` of the whole database, and check that the file can be
   read with `pg_restore --list`. The dump is the export. Uploaded files are
   not in it.
3. Choose explicitly, by running SQL by hand in one transaction.

   **Keep the results as manual analyses:**

   ```sql
   BEGIN;
   -- 1. Clear the links first: the composite FK blocks step 2 otherwise.
   UPDATE tool_invocations SET analysis_record_id = NULL
   WHERE analysis_record_id IS NOT NULL;
   -- 2. Convert. Both columns in one statement: a CHECK ties them together.
   UPDATE analysis_records SET origin = 'manual', conversation_id = NULL
   WHERE origin = 'assistant';
   -- 3. Only now delete, or the cascade would take the records too.
   DELETE FROM conversations;
   COMMIT;
   ```

   **Or delete everything:** `DELETE FROM conversations;`, which also deletes
   the assistant records. No unlinking is needed.
4. Run the downgrade again.

Skipping the first statement fails safely: the foreign key rejects the
conversion and the transaction changes nothing.

There is no override flag: step 3 is the decision. **Operationally,** once
conversations exist, rolling back the application means redeploying old code
on the new schema, which works (table above), rather than downgrading the
database. To undo a downgrade, restore the dump; upgrading again only brings
back empty tables.

Tested with the corrected schema: refused with data and nothing changed;
converting without unlinking rejected and nothing changed; succeeded after each
choice with the expected records kept; succeeded on empty tables; upgrading
again worked.

---

## 10. Test strategy

| Suite | Coverage |
|---|---|
| SQLite (default) | Model creation; engine is single, lazy, disposed and re-creatable; owner resolution; allowed and refused transitions; fingerprint; idempotency responses; all three ways of closing a reservation and both counters with the in-memory ledger; message and payload limits at and just over each bound. Partial indexes need both `postgresql_where` and `sqlite_where` |
| PostgreSQL: schema | Upgrade from `c3d4e5f60781` with existing rows; downgrade refused with data and nothing lost, allowed without data, then upgrade again; `alembic check` clean; every constraint rejects bad data; every case in §3.9, with committed rows; the exact foreign keys of `tool_invocations`; the three deletion cases; the §9.1 operator steps |
| PostgreSQL: concurrency | Simultaneous starts, claims and reservations; finalise against recover; cancel against finalise; dataset deletion during a turn; no "idle in transaction" sessions |
| PostgreSQL: budget | Survives conversation and dataset deletion and an engine restart; midnight crossing; crash leaves the reservation counted; mixed outcomes add up exactly |
| PostgreSQL: pool | Connections stay within the limit under load; a dataset request succeeds while the pool is busy (regression test for F4) |
| Regression | All existing tests pass without changed assertions. The M2 budget unit tests are the exception, because that interface changes |

Fixture change: add `llm_usage_daily` to the `TRUNCATE` in
`tests/postgres/conftest.py`. The other new tables are covered by its
`CASCADE`.

---

## 11. Risks

| Risk | Mitigation |
|---|---|
| Local guest ownership gives no isolation | Accepted only while the application is private. §4.3 lists what Phase 7 needs before public deployment |
| The global budget row is updated by every call | Updates are single statements, short next to an LLM call; per-process turns are capped at 4 |
| Provider errors use up the budget: one call that keeps failing can retain several full reservations, and a 429 storm can exhaust a small limit | Deliberate. The default limit is 0 (unlimited). `retained_tokens` shows the amount. Check Groq's billing for errors in M7 and release the statuses proven free |
| Synchronous turns need 150 s requests | Confirm locally before M5 and for the host in Phase 7; asynchronous execution needs no migration |
| A database downgrade is blocked once conversations exist | Intended. Roll back the application without downgrading |
| SQLite cannot show locking problems | Concurrency is tested only on PostgreSQL, which CI already runs |
| SQLite accepts an invocation linked to the wrong record | Those tests run only on PostgreSQL (§3.9) |
| Reading a conversation may write (recovery) | Only when a lease has expired; safe to repeat |
| History grows without limit | Retention is Phase 7 |
| Supabase can expose `public` tables through its API | Phase 7: enable row-level security or keep that API off |

---

## 12. M3.2 implementation plan

M1 defines M3 as one milestone. Proposed split:

| Step | Contents |
|---|---|
| **M3.2 Database foundation** | Engine and pool with settings; dataset and readiness handlers to `def`; models; the migration; schema, cascade and pool tests |
| **M3.3 Persistence services** (§14) | `ownership.py`; `services/conversation`; turn operations (accept, claim, cancel, finalise, recover); provenance in `submit_analysis`; PostgreSQL budget ledger; concurrency tests |
| M3.4 Conversation API (§15) | Create, list, get, delete and message list, all working with the provider disabled; new fields in analysis responses; documentation sync. The frontend types move to the frontend milestone (M6) |

The turn runner and the message, answer and cancel endpoints stay in M5.

**Provider availability (D11)** is checked only where inference is needed:

| Operation | Provider disabled or misconfigured |
|---|---|
| Create, list, retrieve or delete a conversation | Allowed |
| Retrieve messages, turns or plans; cancel a turn | Allowed |
| Submit a user message | 503 |
| Submit clarification answers | 503 |

A 503 stores nothing. Repeating an already accepted `client_message_id` still
returns its stored result.

**M3.2 order.** Each step leaves the test suite passing:

1. Change the handlers to `def`.
2. Add the shared engine, settings, disposal and pool tests.
3. Raise the SQLAlchemy lower bound to 2.0.40, then add the models and
   constants.
4. Add the migration with the downgrade check and the `include_object` filter
   (§3.9), and test both directions.
5. Add the constraint and cascade tests.
6. Run ruff, both test suites and a Docker Compose start.

M3.2 adds no endpoint and does not change any response, except that an
exhausted pool now gives 503.

**Found while implementing:** the upload handler read the row again after its
commit, which needs a second connection. With a shared pool that could time
out and report a saved upload as failed, deleting its file. Upload responses
are now built before the commit. If the first insert cannot get a connection,
the stored file is removed.

---

## 13. Decision register

All 13 decisions are settled. "Revised" means changed from the first version of
this document at the 2026-12-19 review. "Corrected" means the decision stands,
but its schema did not fully carry it out until the correction of the same day.

| # | Decision | Status | Effect on M1 |
|---|---|---|---|
| D1 | Add the `pending` turn status; accept and claim in one transaction for now | **Approved** | Amends Q14 |
| D2 | Keep `llm_calls` | **Approved** | Confirms M1 |
| D3 | Budget key `(usage_date, scope, scope_id)`, `scope_id` never NULL, no `provider` | **Approved** | Corrects the M1 table |
| D4 | Reserve per HTTP request; settle actual usage; release only if never sent; otherwise retain, HTTP errors included (§7) | **Approved, revised** | Amends Q17's budget text |
| D5 | Dataset and readiness handlers become `def` with the shared engine | **Approved** | Amends Q10; closes I2 |
| D6 | Composite foreign keys for conversation, turn and dataset consistency, including each tool invocation with its plan and analysis record (§3.9) | **Approved, corrected** | Strengthens Q7 |
| D7 | Only offered category values and cited cells are stored, within the limits in §4.5 | **Approved, revised** | Clarifies Q6 and Q9 |
| D8 | One `LOCAL_GUEST_ID` while the application is private; isolation before public deployment in Phase 7 (§4.3) | **Approved, revised** | Closes U1; confirms Q19 |
| D9 | One assistant analysis record can be deleted; the invocation link becomes NULL | **Approved** | Closes U6 |
| D10 | An accepted cancellation wins over a late answer | **Approved** | Clarifies Q20 |
| D11 | Only submitting messages and clarification answers needs the provider (§12) | **Approved, revised** | Amends the M1 rule that all conversation endpoints return 503 |
| D12 | Downgrade is refused while conversation data exists (§9.1) | **Approved, revised** | New |
| D13 | M3 is split into M3.2, M3.3 and M3.4 | **Approved** | Refines the M3 milestone |

### 13.1 Details added by this revision

These carry out the decisions above:

| For | Detail | Affects the schema |
|---|---|---|
| D4 | Columns `retained_tokens` and `http_requests`; `calls` counts logical calls | Yes |
| D6 | `tool_invocations.conversation_id`, two unique constraints and two composite FKs (§3.9) | Yes |
| D7 | The limits in §4.5 | Only the two size CHECKs |
| D11 | `conversations.provider` and `model` describe the latest accepted turn, not creation | No (already nullable) |
| D12 | Any conversation blocks the downgrade; usage rows only cause a warning | No |
| Q3 | Time rules in §5.1 and the 150 s environment requirement | No |

### 13.2 Open items that do not affect the schema

| Item | Needed by |
|---|---|
| Confirm that the local stack allows 150 s requests (U4) | Start of M5 |
| Turn limits and evaluation thresholds (U5) | M5, M6 |
| Whether Groq charges for error responses | M7 |
| Request limits of the Phase 7 host (U4) | Phase 7 |

---

## 14. M3.3 implementation notes

| Module (`app/services/`) | Contents |
|---|---|
| `ownership.py` | `OwnerContext`, `resolve_owner`, dataset and conversation access checks |
| `conversation/locking.py` | `transaction`, the lock order, `TurnRef`, the database clock |
| `conversation/content.py` | Size and shape checks, turn input and its fingerprint |
| `conversation/store.py` · `messages.py` | Conversations and messages |
| `conversation/turns.py` | `find_replay`, `accept_turn`, progress, cancel, `finalise_turn`, recovery |
| `conversation/plans.py` | Plans, steps, provenance and closing open work |
| `conversation/llm_audit.py` | `llm_calls` and the context manifest |
| `llm/ledger.py` · `llm/usage.py` | The stored budget; budget rules and the in-memory ledger |

- **A cancelled turn always gets the cancel notice,** whatever result its runner
  reports. The runner cannot report "cancelled" itself.
- **Output that cannot be stored** (too large, or with characters PostgreSQL
  rejects) does not leave the turn running. It ends as `failed` with
  `output_too_large` or `output_invalid` and a short message.
- **Plans are checked for structure only.** Whether columns and types fit the
  dataset is checked by the M4 validator, and again by `submit_analysis` before
  each step.

**Left for later milestones:**

- M5 calls `find_replay` before checking the provider. (M3.4 accepts no
  messages.)
- M5 must check, under the conversation lock, that a clarification is still
  pending before it accepts answers to it.
- The limits of §4.5 for candidate values and cited cells come with the code
  that builds those payloads (M4 and M5).
- Until Phase 7, the existing analysis endpoints show assistant records without
  an ownership check.

---

## 15. M3.4 implementation notes

| File | Contents |
|---|---|
| `app/api/v1/dependencies.py` | `get_owner`: the request's `OwnerContext` (always `LOCAL_GUEST_ID` until Phase 7) |
| `app/api/v1/routes/conversations.py` | The five endpoints. Plain `def` handlers; typed errors mapped to 404, 400 and 422 |
| `app/schemas/conversation.py` | Response models built from the service views |
| `app/exceptions.py` | `TurnInProgressError` → 409 `{"detail", "turn_id"}`, for every route |
| `app/schemas/analysis.py`, `services/analysis/records.py` | `origin` and `conversation_id` in analysis responses |

Decisions approved for M3.4 (recorded in the decisions file, §3.3):

- **Scope.** Only create, list, get, delete and the message list. Sending
  messages, turn status, cancellation, plans and clarification answers stay in
  M5: `accept_turn` creates a running turn, and without the runner it would
  block the conversation until its lease expired.
- **Frontend types** are updated in the frontend milestone (M6). The new
  analysis fields are additive, so the current frontend is unaffected.
- **409 body:** `{"detail": "...", "turn_id": "..."}`. `detail` stays a string.
- **Not exposed:** the raw `state`, leases, owner ids, fingerprints and client
  message ids, provider and model. The pending clarification and last-plan
  summary arrive with the turn runner in M5.

Behaviour worth knowing:

- `GET /conversations/{id}` can write: it recovers an expired turn first
  (§6.4). The list never writes.
- A missing conversation and another owner's conversation give the same 404,
  and the dataset check is separate (§4.3).
- Creating a conversation is not idempotent; an empty duplicate can be deleted.
- No conversation service changed. The only service change is in the analysis
  record service (`services/analysis/records.py`), which now fills `origin` and
  `conversation_id` in analysis responses. No migration and no dependency were
  added.
