# Investigation: Stop Making Agents Recall and Retype Long IDs (#435)

Status: **investigation complete, awaiting operator decision before implementation.**
This document audits every long identifier agents handle across robomate's MCP
tools, A2A wire, hub store, guides and specs; evaluates the available incident
and telemetry evidence (with explicit evidence limits); compares short-handle
formats; analyses fencing, retries, takeover and compatibility; and proposes
ordered implementation issues. **No production behaviour is changed here, and
no counter is claimed in `#409`.**

All code and line references reflect `main` at the base of this branch.

---

## Executive Summary

1. **The failure mode is real, cross-model, and not solved by reminders alone.**
   Six documented runs (seven affected tasks, eight distinct transcription or
   fabrication mistakes) show agents corrupting 32-hex task UUIDs (five runs,
   six affected tasks, seven distinct mistakes on OpenCode / Meta models) and a
   40-hex commit SHA (one run, one affected task, one mistake on OpenCode /
   `deepseek-v4.1-flash`, #725). The `#334` held-task hint and `#434` redelivery
   pacing (both now shipped) cap the blast radius of a task-ID slip, but do not
   prevent slips, do not stop misattribution to the transport (#467), and do not
   catch syntactically valid 40-hex SHA corruption (#725).
2. **Do not remove `task_id` from worker mutations; shorten it instead.**
   Code inspection confirms a worker holds at most one open task at a time,
   including across takeover and reattach. Even so, as Harriet's review on #435
   noted, *single-task occupancy does not guarantee intent*: if task A ends and
   task B is assigned, an omitted `task_id` that silently defaults to
   `current_task_id` can misapply a stale submit or retry intended for A onto
   B. Requiring an explicit **short task handle** preserves stale-intent
   fencing while removing 32-hex transcription risk.
3. **Recommended task handle: per-run `<adjective>-<noun>` with disjoint words
   per run (e.g., `brave-otter`), strict exact match, UUID retained as internal
   PK and A2A wire key.** Disjoint adjectives and nouns within a run guarantee
   that no single-word slip or synonym substitution can accidentally match
   another task in the same run. Bare handles resolve only within the active
   run (never across queued runs); exports and forge comments that outlive the
   run qualify them as `<run_id>/<short_id>` (or show `<short_id>` alongside
   the short UUID).
4. **Apply context-bound defaults only where the binding is unambiguous.**
   - `get_statement()`: default to the current assignment's `statement_sha256`
     (workers) or the single live run's `statement_sha256` (Alice); refuse when
     unbound.
   - `submit_closeout_report()`: default to the received
     `closeout_requested.run_id` for workers; keep explicit `run_id` for Alice
     and for `set_workflow_status(status="done")` (which fences against queued
     run advancement).
   - **Keep full 40-hex Git SHAs** for review, rebase, and merge-gate bindings
     (fail closed; never auto-fill `reviewed_head_sha`), and add verification
     for `ImplementerResult.commits` to close #725's silent-corruption gap.
   - **Shorten `delivery_id`** (currently 32-hex, silently ignored on typo) to
     a compact per-delivery token `d<event_id>-<attempt>-<3char>` and warn on
     unknown `ack`.
   - **Replace UUID-in-title routing** with a structured `task.source_task_id`
     column on `assign_task`.
5. **Compatibility and migration.** A2A wire `hub.schema_version` stays `1`
   (all new metadata is additive; hub accepts both short handle and full UUID).
   Persisting `task.short_id` and `task.source_task_id` requires one DB schema
   bump (current `SCHEMA_VERSION = 36` in
   `packages/hub/src/agent_hub/database.py:65`), so the implementation PR will
   claim the next unclaimed value (at least `v37`) in `RoboNater/robomate#409`
   before writing migration code.

---

## 1. Evidence and Telemetry Analysis

### 1.1 Documented incidents across runs

Counting **distinct mistakes** and **affected tasks** separately from
**failed calls** and **redelivery amplification** (per Harriet's review):

| Run | Issue / PR | Agent, harness & model | Value corrupted | Distinct mistakes | Affected tasks | Failed calls | Amplification / cost |
|---|---|---|---|---:|---:|---:|---|
| `20261023_147e4ba9` | #334 / PR #332 | bob, OpenCode 1.19.3, `opencode-go/muse-spark-1.3-contributor` | 32-hex `task_id` (dropped `7`) | 1 | 1 | 3 (`submit_result`, `report_progress`, `ask_alice`) | Recovered after bob called `whoami` |
| `20261023_cfe84f3e` (`ra011-i327`) | #341 / PR #339 (confirmed 2026-12-07) | bob, OpenCode 1.19.3, `opencode-go/muse-spark-1.3-contributor` | 32-hex `task_id` `d26bf474e1524121b0b08c78eb5c5cb0` → two variants inserting `b5` (33 chars dropping trailing `0`; 34 chars) | 2 | 1 | 6 (`report_progress` ×2, `submit_result` ×3, `ask_orchestrator` ×1) | 4 redeliveries; task lost via `worker_lost`, recovered on RETRY |
| `20261023_efa94b31` | #341 | bob, OpenCode 1.19.3, `opencode-go/muse-spark-1.3-contributor` | 32-hex `task_id` on two tasks (added char; dropped chars) | 2 | 2 | ≥2 failed submits + lost progress | 25-minute progress gap |
| `20261102_e1c6a4be` | #386 / PR #432, #334, #434 | bob, OpenCode 1.19.3, `opencode-go/muse-spark-1.3-contributor` | 32-hex `task_id` `…c5809b…` → `…c3789b…` (59 turns after delivery, ~29% context) | 1 | 1 | 8 (`report_progress`, `ask_orchestrator`, 6× `submit_result`) | **966 redeliveries** over ~70 min; ended only by context overflow |
| `20261112_97ea1cfa` | #467 / PR #484 | bob, OpenCode, Meta model (`muse-spark` inferred; source names only "Meta model") | 32-hex `task_id` `aa465410145144ed8e67914c6fb4bba8` → `…6794c…` (dropped `1`) | 1 | 1 | ≥1 | Small: recovered via #326/#434 `already_held` redelivery; bob misattributed slip to hub delivery |
| `20261128_1f56bcce` | #725 / PR #748 | bob, OpenCode 1.19.5, `opencode-go/deepseek-v4.1-flash` | 40-hex `ImplementerResult.commits[0]` (`5d5542c…` with fabricated tail) | 1 | 1 | **0** (accepted by schema regex!) | Silent corruption in stored hub result; bob posted manual PR correction |
| **Total documented** | **6 runs** | **2 models (Meta `muse-spark`, DeepSeek `v4.1-flash`), OpenCode** | **7 task-ID slips + 1 commit-SHA slip** | **8** | **7** | **≥20** | **1 catastrophic spin (966 redeliveries), 1 silent stored-data corruption** |

Key observations from the incident record:

- **Not just context exhaustion:** `20261102_e1c6a4be` occurred at ~29% context,
  only 59 turns after delivery.
- **Not just one model:** `20261128_1f56bcce` (#725) shows a second model
  family (`deepseek-v4.1-flash`) corrupting a 40-hex commit SHA.
- **Misattribution weakens guide-only fixes:** in `20261112_97ea1cfa` (#467),
  bob blamed the hub delivery for dropping a character rather than his own
  transcription.
- **Silent acceptance is worse than a loud error:** in #725, because
  `ImplementerResult.commits` validates only `^[0-9a-fA-F]{40}$`
  (`packages/common/src/agent_hub_common/models.py:204`), the hub stored a
  non-existent SHA with zero error.
- **#334 and #434 are now closed/shipped:** `A2AProtocol._owned_task`
  (`packages/hub/src/agent_hub/protocol.py:1324-1335`) names the caller's held
  task on unknown or foreign IDs and calls `record_failed_task_call`, and
  `HubStore.await_assignment` (`packages/hub/src/agent_hub/store.py:5058-5084`)
  paces repeat redeliveries and emits a `repeated_assignment` diagnostic on the
  second redelivery.

### 1.2 Denominators from tracked repository evidence

Three tracked run-evidence artifacts in `docs/evidence/` carry structured hub
call counts:

| Tracked artifact | Agents / setup | Total hub calls | Bad-ID errors |
|---|---|---:|---:|
| `docs/evidence/step6-20260918191713_f99578f4.tool-audit.json` | alice (56), bob (16), charlie (30) | 102 | 0 |
| `docs/evidence/step7-20260924210331_88a8a797.tool-audit.json` | alice (47), bob (17), charlie (30) | 94 | 0 |
| `docs/evidence/m5-20261002_e8b76429.json` | bob (12), charlie (8) | 20 | 0 |
| **Total tracked** | | **216** | **0** |

### 1.3 Evidence limits (private telemetry archives)

- Private historical run telemetry logs (`*-telemetry.jsonl`,
  `*.telemetry.jsonl`, and `<state>/sessions/*-bridge.jsonl` written by
  `scripts/agent-launcher.py` since `#512`, matching
  `scripts/hub-report.py`'s `default_telemetry`) are not tracked in this
  repository and are not accessible from this worker's isolated worktree
  (per worker boundaries, the active run's state directory is never read).
  An `ask_orchestrator` query requesting any accessible host archive path timed
  out without a path being supplied.
- Consequently, fleet-wide per-model and per-harness bad-ID rates (with full
  task-call denominators across Claude Code, Codex, OpenCode, and Antigravity
  runs) **cannot be measured from this checkout alone**.
- [Appendix A](#appendix-a-read-only-telemetry-audit-script) provides a
  self-contained read-only Python script that the operator can run against
  local run archives to compute exact per-(harness, model, tool) denominators,
  distinct mistakes, affected tasks, failed calls, and repeat deliveries.

---

## 2. Complete Audit of Long Values

Every place an agent receives or supplies a long identifier across
`packages/worker_mcp/src/worker_mcp/tools.py`,
`packages/worker_mcp/src/worker_mcp/client.py`,
`packages/common/src/agent_hub_common/orchestrator_tools.py`,
`packages/common/src/agent_hub_common/models.py`,
`packages/hub/src/agent_hub/protocol.py`,
`packages/hub/src/agent_hub/store.py`, and `guides/*.md`:

*(Note: `ask_alice` was retired in M2; only `ask_orchestrator` remains.)*

### 2.1 Worker MCP tool arguments

| Tool & parameter | Code location | Format today | Decision | Rationale (incl. fencing & retries) |
|---|---|---|---|---|
| `report_progress(task_id, note)` | `tools.py:226`, `client.py:1293` | 32-hex UUID | **Shorten** (required short handle; UUID accepted) | Keeps uniform worker contract and prevents stale progress for task A from landing on task B. |
| `ask_orchestrator(task_id, question, timeout_s?)` | `tools.py:239`, `client.py:1330` | 32-hex UUID | **Shorten** (required short handle; UUID accepted) | Preserves question-retry correlation (`_pending_questions[task_id]`) and prevents a stale question from parking a newly assigned task. |
| `submit_result(task_id, result)` | `tools.py:299`, `client.py:1423` | 32-hex UUID | **Shorten** (required short handle; UUID accepted) | **Critical fence:** prevents stale-intent submit or uncertain-response retry for finished task A from landing on task B. Never silently default. |
| `submit_closeout_report(run_id, report)` (worker) | `tools.py:195`, `client.py:1156` | 17-char `YYYYMMDD_<8hex>` | **Default (request-bound)** (`run_id` optional) | Bridge records `run_id` from the delivered `closeout_requested` response; if omitted, uses that bound `run_id` (refuses if no closeout was requested — never guesses "active run"). Explicit `run_id` still checked if supplied. |
| `get_statement(sha256)` (worker) | `tools.py:275`, `client.py:1144` | 64-hex SHA-256 | **Default (assignment-bound)** (`sha256` optional) | Read-only. Bridge fills `statement_sha256` from the worker's current assignment (`await_assignment` / `reattached_task`); refuses if no assignment carries one. Explicit `sha256` still accepted. |
| `get_operator_answer(question_id)` | `tools.py:258`, `client.py:1131` | Small `int` | **Keep** | Already a small sequential integer (`1`, `2`, …). |

### 2.2 Orchestrator (Alice) MCP tool arguments and titles

| Tool / surface & parameter | Code location | Format today | Decision | Rationale |
|---|---|---|---|---|
| `reply(task_id, text, message_id)` | `orchestrator_tools.py:175`, `store.py:4320` | 32-hex UUID + small `int` | **Shorten `task_id`** (keep `message_id`) | Alice tracks multiple tasks; short handle cuts copy errors while preserving exact task targeting. `message_id` is already a small integer. |
| `set_task_state(task_id, state, note)` | `orchestrator_tools.py:179`, `store.py:3357` | 32-hex UUID | **Shorten** (short handle or UUID) | Destructive override (`canceled`/`failed`); must remain explicit and fail closed on unknown handle. |
| `ask_user(..., waiting_on_task_id?)` | `orchestrator_tools.py:217`, `store.py:2781` | 32-hex UUID | **Shorten** (short handle or UUID) | Binds escalation withdrawal to one open task; short handle is unambiguous within the live run. |
| `assign_task(..., title=...)` (UUIDs embedded in titles) | `orchestrator_tools.py:143`, `guides/orchestrator.md:237-259` | Free-text titles containing 32-hex `<source task id>` | **Remove UUID-in-title routing; add `source_task_id` + shorten display** | Add optional `source_task_id` (short handle or UUID) on `assign_task`, persisted on `task.source_task_id`. Routing/dedup inspects structured columns (`source_event_id`, `source_task_id`, `role`, `pr_head_sha`) instead of string-matching UUIDs in `title`. Display titles use the short handle (e.g., `REVIEW for brave-otter @ a1b2c3d`). |
| `request_closeout_reports(run_id, timeout_s?)` | `orchestrator_tools.py:83`, `closeout.py:200` | 17-char `YYYYMMDD_<8hex>` | **Keep** | Already compact (17 chars with readable date prefix), 0 recorded slips, and prevents acting on the wrong run across queued runs. |
| `get_closeout_reports(run_id)` | `orchestrator_tools.py:104`, `store.py:1045` | 17-char `YYYYMMDD_<8hex>` | **Keep** (or optional defaulting only when a single live run exists) | Compact and explicit; keeping `run_id` required avoids ambiguity when inspecting a just-finished run beside a newly queued run. |
| `submit_closeout_report(run_id, report)` (Alice) | `orchestrator_tools.py:95`, `orchestrator.py:89` | 17-char `YYYYMMDD_<8hex>` | **Keep** | Explicit run binding protects against queued-run transitions. |
| `set_workflow_status(status, summary, run_id?)` | `orchestrator_tools.py:189`, `orchestrator.py:233` | 17-char `YYYYMMDD_<8hex>` (required for `done`) | **Keep** | `run_id` is an essential idempotency fence: retrying `done` with the same `run_id` is safe after the queue advances to the next run. |
| `get_statement(sha256)` (Alice) | `orchestrator_tools.py:112`, `store.py:1125` | 64-hex SHA-256 | **Default (live-run bound)** (`sha256` optional) | Read-only. When omitted, return the live run's stored statement (refuse with a clear error if no live run exists so it never guesses across queued runs). Explicit `sha256` remains required to inspect a queued or historical statement. |

### 2.3 Git SHAs

| Field / parameter | Code location | Format today | Decision | Rationale |
|---|---|---|---|---|
| `assign_task.pr_head_sha` | `orchestrator_tools.py:151`, `store.py:3887-3897` | 40-hex SHA | **Keep** | Binds review/rebase to exact forge commit; mistype fails closed. |
| `check_merge_gate.expected_head_sha` | `orchestrator_tools.py:164`, `merge_gate.py:492` | 40-hex SHA | **Keep** | Merge safety depends on exact SHA match; `GateReport` already returns `current_head_sha` beside `expected_head_sha` when `head_matches=False`. |
| `ImplementerResult.head_sha` | `models.py:203` | 40-hex SHA | **Keep** | Must be read back from forge after push; Alice independently verifies against the forge before REVIEW. |
| `ImplementerResult.commits` | `models.py:204` | list of 40-hex SHAs | **Keep + verify** | #725 proved regex-only validation silently stores fabricated tails. Keep 40-hex format, and add verification (bridge checks `git cat-file` / `git rev-list` or hub checks against PR commits) rather than auto-guessing. |
| `ReviewerResult.reviewed_head_sha` | `models.py:247` | 40-hex SHA | **Keep** | Approval provenance: never auto-fill from forge or workspace (would falsely claim the reviewer inspected a newer commit). On mismatch against `task.pr_head_sha`, fail closed and display both SHAs clearly. |
| `RebaseResult.head_sha` | `models.py:298` | 40-hex SHA | **Keep** | Clean-rebase approval transfer depends on exact SHA. |
| `<head sha7>` in titles | `guides/orchestrator.md:242-250` | 7-hex prefix | **Keep** | Short, human-readable display only; never used as an approval key. |

### 2.4 Event references (`event_id` and `delivery_id`)

| Field / parameter | Code location | Format today | Decision | Rationale |
|---|---|---|---|---|
| `event_id` (`assign_task`, `withdraw_question`, `log_decision` key) | `orchestrator_tools.py:149,239`, `store.py:3954` | Small `int` (`EventRecord.id`) | **Keep** | Already a small durable integer (`1`, `2`, `14`, …); stable across redelivery and hub restarts. |
| `delivery_id` (`wait_for_event(ack=...)`) | `orchestrator_tools.py:132`, `store.py:4812-4899` | 32-hex `uuid4().hex` minted per lease | **Shorten + warn on unknown `ack`** | Today `delivery_id` is a 32-hex random string, and `ack_event` (`store.py:4834-4835`) silently returns `False` if `ack` does not match any `delivered` row. A typo from Alice is silently ignored, leaving the event unacked until its 600 s lease expires and causing a spurious redelivery. Replace with a short per-delivery token `d<event_id>-<attempt>-<3char>` (e.g. `d14-1-k7m`, ~9–11 chars, unique per lease so stale deliveries still cannot ack newer ones per #50) and return an explicit `ack_ignored` warning/diagnostic when a non-null `ack` matches neither a current delivery nor an already-acked delivery. |

### 2.5 Read-only / internal identifiers (never typed back by agents)

| Identifier | Format | Where surfaced | Decision | Rationale |
|---|---|---|---|---|
| `context_id`, `worker_instance_id`, `workspace_id`, `hub_id`, `workflow.id` | 32-hex or 64-hex | `join`, `whoami`, `get_state`, events | **Keep internal** (trim redundant fields under #22) | Agents never pass these as arguments; `worker-mcp` sends `context_id` and `worker_instance_id` automatically. |
| `guide_sha256`, `result_schema_sha256` | 64-hex | `join`, `bridge_compatibility` | **Keep** | Observational integrity digests; never typed by agents. |
| `CloseoutFindingProvenance.task_id`, `CloseoutContradiction.task_id` | 32-hex | `closeout_context` (`models.py:321-331`) | **Shorten display / include `short_id`** | Read-only provenance; showing `short_id` makes closeout context easier to read and smaller. |

---

## 3. Name Format and Scope Comparison

### 3.1 Candidate comparison

Typical robomate runs create **3 to 15 tasks** (rarely >30). We compare five
formats across BPE tokenization, LLM transcription accuracy, risk of silently
substituting another valid task in the same run, and readability in forge
comments/exports:

| Format | Example | Est. BPE tokens (cl100k / o200k) | Transcription reliability | Silent substitution of another valid task | Forge / export readability |
|---|---|---:|---|---|---|
| **32-hex UUID (today)** | `5fa181d56cb446c191c5809b17eb10a7` | ~16–22 | Poor (documented drops, insertions, middle-hex flips) | ~0% ($2^{-128}$) | Poor (opaque; `hub-report.py` truncates to `[:8]`) |
| **Greek letters** | `alpha`, `beta`, `gamma` | 1 | High | **Weak:** `gamma` for `delta` hits a real task; capped at 24 | Low (order only) |
| **Role + sequence** | `review-1`, `review-2` | 3 | High | **Weak:** off-by-one (`review-1` vs `review-2`) silently hits a real task | Good |
| **Short random code + check char** (Crockford-32, 4+1) | `k7m4c` or `t3-k7m4` | ~2–4 | Good (much better than 32-hex, but still arbitrary chars) | **Very strong:** Damm/Crockford check catches 100% of 1-char edits and adjacent swaps; random collision across 15 tasks < 0.05% | Terse / neutral |
| **Adjective-noun with per-run word disjointness** | `brave-otter`, `calm-cedar` | **2–3** | **Highest** (whole-word English tokens; minimal char-level recall) | **Strong:** with disjoint adjectives and nouns per run, no typo, single-word swap, or synonym (`bold-otter`) can hit another valid task | **Best** (memorable in `status`, titles, reports) |

### 3.2 Recommendation: Per-run `<adjective>-<noun>` with disjoint words

**Primary recommendation:** `<adjective>-<noun>` drawn from a curated,
lowercase ASCII wordlist (e.g., 128 single-token common adjectives × 128
single-token common nouns = 16,384 pairs, vetted to avoid confusing homophones,
near-synonyms, or offensive combinations), generated with **per-run word
disjointness**:

- Within a workflow, the hub refuses to reuse any adjective or noun already
  assigned to an earlier task in that workflow (supporting up to 128 tasks per
  run before relaxing to pair-uniqueness, which is ~10× the largest observed
  run).
- **Why disjointness addresses Harriet's substitution concern:** Even if an
  agent hallucinates a similar adjective (`bold-otter` for `brave-otter`) or
  mixes half of one task name with half of another (`brave-cedar`), the
  resulting string **cannot** match any valid task in the run.
- **No fuzzy matching on mutations:** Unknown handles are always rejected
  fail-closed with the existing `#334` held-task hint naming the caller's own
  open task's short handle and title.
- **Alternative if the operator prefers deterministic offline checksums:** a
  5-character Crockford-32 code with a Damm/Mod-32 check digit (`k7m4c`) is a
  sound runner-up with comparable token count (2–4 tokens) and 100% single-char
  / transposition detection, at the cost of lower human readability and
  slightly higher LLM character-copy friction than English words.

### 3.3 Scope, persistence, and exports

- **Scope: per-run (`UNIQUE (workflow_id, short_id)`), persisted on the `task`
  table.**
- **Restarts and queued runs:** Because `short_id` is persisted in SQLite at
  `assign_task` time, it is stable across hub restarts, bridge restarts,
  takeover, and reattach. Bare `short_id` lookup is scoped strictly to:
  - for a worker: the workflow of the worker's held/assigned task (or the live
    workflow if no task is held);
  - for Alice: the active/live workflow (never resolving into a completed or
    queued run unless qualified as `<run_id>/<short_id>` or passed as the full
    32-hex UUID).
- **Forge comments, run reports, and closeout exports that outlive the run:**
  Render as `<run_id>/<short_id>` (e.g. `20261210_2669ac6d/brave-otter`) in
  cross-run references and `<short_id>` with the UUID in the task detail table
  of `run_report.py` / `hub-report.py`, so historical records remain globally
  unambiguous.

---

## 4. Fencing, Retries, Takeover, and Single-Task Invariant

### 4.1 Can a worker ever hold two open tasks?

**Verified in code: No, across all production paths.**

1. **Schema:** `agent.current_task_id` is a single scalar FK column
   (`packages/hub/src/agent_hub/database.py:184-185`).
2. **Assignment:** `HubStore.assign_task`
   (`packages/hub/src/agent_hub/store.py:4054-4067`) runs under
   `BEGIN IMMEDIATE` and requires `record.status is AgentStatus.IDLE`. If the
   agent is `BUSY` (or holds an open `current_task_id`), it raises
   `ConflictError`.
3. **Takeover / reattach / resume:** `HubStore.register_worker`
   (`store.py:3535-3586`) checks `self._open_task_id(connection, row["current_task_id"])`,
   keeps that single `current_task_id`, sets `status = BUSY`, and returns that
   single `reattached_task` dict. `WorkerHubClient.join` (`client.py:940-945`)
   sets `self.current_task_id = str(reattached_task["task_id"])`.
4. **Claim / redelivery:** `HubStore._claim_assignment`
   (`store.py:5095-5134`) claims at most one `SUBMITTED` task or redelivers
   `agent.current_task_id`.
5. **Hardening recommendation:** Add a SQLite partial unique index on
   `task(assignee) WHERE assignee IS NOT NULL AND state IN ('submitted', 'working', 'input-required')`
   so the single-open-task invariant is enforced at the database layer as well,
   not only by `assign_task`.

### 4.2 Why explicit short references are still required on mutations

As Harriet observed, single-task occupancy does not protect against **stale
intent**:

| Failure scenario | Omitted / defaulted `task_id` | Required explicit short `task_id` (recommended) |
|---|---|---|
| **Stale-intent submit:** Task A (`brave-otter`) ends (canceled/expired/completed); worker receives Task B (`calm-cedar`); model submits A's result from stale context. | **Unsafe:** bridge defaults to `current_task_id` (B) and misapplies A's result onto B. | **Safe:** model passes `brave-otter`; hub rejects (`task brave-otter is already completed. You hold open task calm-cedar (...)`). |
| **Transport retry** (HTTP 502/503/504 or socket error inside `_post_rpc`). | Safe (same HTTP body & `operation_id`). | Safe (same HTTP body & `operation_id`). |
| **Repeated MCP call after uncertain response:** Model retries `submit_result` after a client timeout. | Risky if task transitioned between calls. | **Safe:** bridge maps `brave-otter` → UUID A, hits `_pending_results[uuid_A]` (`client.py:1481-1486`), reuses original `operation_id`, and receives the cached idempotent response from the `operation` table. Cannot redirect to B. |
| **Call after bridge restart / takeover / reattach:** In-memory `_pending_*` dicts are empty; `join(takeover=True)` restores `current_task_id` and `short_id`. | Risky if model resumed from stale context before seeing new task. | **Safe:** explicit short handle fences against stale context; hub's `_require_open_task_for_worker` rejects any finished task and names the reattached task's short handle. |

### 4.3 Bridge-side caching with short handles

`WorkerHubClient` currently keys `_pending_questions`, `_pending_results`, and
`_pending_progress` by the caller-supplied `task_id` (`client.py:124-128`).
When short handles are introduced:

- The bridge maintains a lightweight `short_id -> uuid` map populated from
  `await_assignment` and `join.reattached_task` (and cleared only on session
  reset, retaining recently seen mappings for the session so retries of a
  just-finished task still resolve to its UUID and hit `_pending_results`).
- Before sending over A2A, the bridge translates a known `short_id` to its
  canonical UUID for the A2A `taskId` field (preserving 100% wire
  compatibility with older/newer hubs) and keys `_pending_*` by canonical UUID
  when known (or raw input otherwise, forwarding unknown strings straight to
  the hub so the hub's `#334` hint fires authoritatively).

---

## 5. Compatibility, Migration, Counters, and Token Cost

### 5.1 Compatibility matrix

| Surface | Change | Backward compatibility |
|---|---|---|
| **A2A wire (`hub.schema_version`)** | **Stays `1`.** Add `hub.task_short_id` as additive metadata on `Task` / assignment / `reattached_task` (same pattern as `hub.branch` #315, `hub.already_held` #326). | **Old bridge + new hub:** old bridge ignores `hub.task_short_id`, continues sending 32-hex UUIDs; hub accepts both UUID and `short_id`. **New bridge + old hub:** `hub.task_short_id` absent; new bridge falls back to UUID. |
| **Typed result schemas & `result_schema_sha256`** | **Unchanged** (no field changes to `ImplementerResult`, `ReviewerResult`, `RebaseResult`, `CloseoutResult`). | Zero `bridge_compatibility` fingerprint churn. |
| **`tests/fixtures/orchestrator-tools.json`** | Updated when `OrchestratorTools` changes (`assign_task` adds optional `source_task_id`; `get_statement` makes `sha256` optional; docstrings mention short task handles). | Checked by `tests/test_orchestrator.py` and `tests/test_orchestrator_bridge.py`. |
| **Guides (`guides/*.md`)** | Update `worker.md`, `implementer.md`, `reviewer.md`, `rebase.md`, `closeout.md`, `orchestrator.md` (replace UUID-in-title routing table with `source_task_id` + short handles; document `get_statement()` default). | Served live by hub on each `get_role_guide`; no client upgrade required for guide text. |
| **Spec (`docs/mvp-spec.md` §8)** | Document optional `sha256` on `get_statement`, optional `run_id` on worker `submit_closeout_report`, optional `source_task_id` on `assign_task`, and short task/delivery handles. | Spec update alongside each implementation PR. |

### 5.2 Database schema migration and `#409` counter

- **DB schema change needed:** **Yes.** Persisting `task.short_id` (`TEXT`,
  `UNIQUE (workflow_id, short_id)`) and `task.source_task_id`
  (`TEXT REFERENCES task(id)`) requires a schema migration (nullable for
  existing historical rows; no backfill required for terminal pre-migration
  tasks, or deterministic backfill if desired for open tasks).
- **Current version in code:** `SCHEMA_VERSION = 36`
  (`packages/hub/src/agent_hub/database.py:65`, `v36` for `#814`).
- **Counter in `RoboNater/robomate#409`:** **Do not claim or edit `#409` under
  this investigation.** When the first schema-changing implementation issue
  starts, its implementer must claim the live next unclaimed DB schema version
  in `#409` (at least **`v37`**) using the shared-body procedure before writing
  migration code, and dump the prior schema fixture via
  `uv run python dev/dump-schema.py`.
- **Wire `hub.schema_version`:** remains `1` (no counter claim needed).

### 5.3 Token-use impact (relationship to #22)

- A 32-hex UUID costs ~16–22 BPE tokens; `brave-otter` costs 2–3 tokens (~15
  tokens saved per reference across `get_state`, events, titles, and tool
  calls).
- Omitting 64-hex `sha256` on `get_statement()` saves ~35–40 tokens per call.
- The dominant token saving is **tail-risk elimination**: preventing a single
  mistyped-ID spin (966 redeliveries in `20261102_e1c6a4be`) avoids burning an
  entire context window.
- Further trimming of read-only internal UUIDs in `get_state` (`context_id`,
  `worker_instance_id`, repeated `workflow_id`) should stay scoped to `#22`.

---

## 6. Proposed Implementation Issues (Ordered)

`#334` (held-task hint) and `#434` (redelivery pacing & diagnostics) are
already merged and closed. The remaining work splits cleanly into five small,
independently reviewable issues:

### Issue 1 — Persisted per-run short task handles (`task.short_id`) and dual lookup

- **Scope:**
  - Claim next DB schema version in `#409` (≥`v37`); add `task.short_id` with
    `UNIQUE (workflow_id, short_id)` and a partial unique index enforcing at
    most one open task per assignee.
  - Add curated lowercase ASCII adjective/noun generator with per-run word
    disjointness (no reused adjective or noun within a workflow).
  - Resolve either `short_id` (scoped to active/held workflow only) or full
    32-hex UUID in hub task lookups (`_owned_task`, `reply`, `set_task_state`,
    `ask_user.waiting_on_task_id`); reject unknown handles fail-closed with no
    fuzzy matching; update `#334` held-task hint to show `short_id`.
  - Expose `hub.task_short_id` as additive A2A metadata (`hub.schema_version`
    stays `1`); surface `short_id` in `await_assignment`, `reattached_task`,
    `whoami.current_task`, `get_state.tasks`, `robomate status`, and
    `run_report.py` / `hub-report.py`.
  - Update `WorkerHubClient` to translate known `short_id -> uuid` on A2A
    calls and key `_pending_*` retry caches by canonical UUID; add tests for
    stale-intent submit, uncertain-response retry, takeover/reattach, and
    old-bridge / new-hub compatibility.
- **Reviewer commands (`Tests`):**
  ```sh
  uv run --locked pytest tests/test_database.py tests/test_store.py tests/test_protocol.py tests/test_worker_client.py tests/test_worker_tools.py tests/test_orchestrator.py tests/test_cli.py tests/test_run_report.py
  ROBOMATE_TEST_DB_LATENCY_MS=250 uv run --locked pytest tests/test_protocol.py tests/test_worker_client.py
  ```

### Issue 2 — Structured task lineage (`task.source_task_id`) and short-handle titles

- **Scope:**
  - Add optional `source_task_id` (accepting short handle or UUID) to
    `OrchestratorTools.assign_task`, persisted on `task.source_task_id`
    (can share Issue 1's DB migration if batched, or claim its own version in
    `#409`).
  - Update `tests/fixtures/orchestrator-tools.json`, `guides/orchestrator.md`
    (title table and routing rules), and `docs/mvp-spec.md` §8 so Alice routes
    on structured `source_event_id` / `source_task_id` / `role` / `pr_head_sha`
    and titles display the short handle instead of a 32-hex UUID.
- **Reviewer commands (`Tests`):**
  ```sh
  uv run --locked pytest tests/test_orchestrator.py tests/test_orchestrator_bridge.py tests/test_store.py tests/test_guides.py
  ROBOMATE_TEST_DB_LATENCY_MS=250 uv run --locked pytest tests/test_orchestrator.py
  ```

### Issue 3 — Context-bound defaults for `get_statement()` and worker `submit_closeout_report()`

- **Scope:**
  - Make `sha256` optional on `get_statement(sha256: str | None = None)`:
    worker bridge fills from the current assignment's `statement_sha256`
    (refusing if none is held); Alice resolves the single live run's
    `statement_sha256` (refusing if no live run exists, never guessing across
    queued runs).
  - Make `run_id` optional on worker `submit_closeout_report(report, run_id=None)`:
    bridge fills from the delivered `closeout_requested.run_id` (refusing if
    no closeout was requested). Keep `run_id` required for Alice's closeout
    tools and `set_workflow_status(status="done")`.
  - Update `tests/fixtures/orchestrator-tools.json`, `guides/*.md`, and
    `docs/mvp-spec.md` §8. No DB migration; wire `hub.schema_version` stays `1`.
- **Reviewer commands (`Tests`):**
  ```sh
  uv run --locked pytest tests/test_worker_client.py tests/test_worker_tools.py tests/test_orchestrator.py tests/test_orchestrator_bridge.py tests/test_closeout.py tests/test_guides.py
  ```

### Issue 4 — Compact `delivery_id` tokens and explicit unknown-`ack` diagnostic

- **Scope:**
  - Change `HubStore.lease_next_event` (`store.py:4862`) from `uuid4().hex` to
    a compact per-delivery token `d<event_id>-<attempt>-<3char>` (Crockford-32
    suffix, preserving uniqueness per lease and #50 late-ack ownership proof).
  - In `wait_for_event(ack=...)`, when a non-null `ack` does not match a
    currently `delivered` row (and is not an idempotent repeat of an already
    `acked` row), include an explicit `ack_warning` field in the response and
    log a warning rather than silently dropping it.
  - No DB migration (`event.delivery_id` is already `TEXT`); wire stays `1`.
- **Reviewer commands (`Tests`):**
  ```sh
  uv run --locked pytest tests/test_store.py tests/test_orchestrator.py tests/test_orchestrator_bridge.py
  ROBOMATE_TEST_DB_LATENCY_MS=250 uv run --locked pytest tests/test_store.py -k "event or ack or lease"
  ```

### Issue 5 — Verify `ImplementerResult.commits` SHAs against workspace/forge (#725)

- **Scope:**
  - Close the #725 silent-corruption gap without auto-filling
    `reviewed_head_sha` or weakening SHA provenance: verify each 40-hex entry
    in `ImplementerResult.commits` exists in the worker's workspace git object
    database (or against the PR's commits via the forge) before accepting
    `submit_result`, returning a clear `ResultValidationError` naming the
    unverified SHA so the worker corrects it while the task stays open.
  - No DB migration; wire `hub.schema_version` stays `1`.
- **Reviewer commands (`Tests`):**
  ```sh
  uv run --locked pytest tests/test_models.py tests/test_protocol.py tests/test_worker_client.py tests/test_store.py
  ```

---

## Appendix A: Read-Only Telemetry Audit Script

To compute fleet-wide per-(harness, model, tool) bad-ID rates and denominators
across private local run archives (`*-telemetry.jsonl`, `*.telemetry.jsonl`,
and `<state>/sessions/*-bridge.jsonl`, matching `scripts/hub-report.py`
`default_telemetry`), run the following read-only snippet against your archive
root (never against a live hub's state directory):

```python
#!/usr/bin/env python3
"""Read-only counter of bad-ID tool failures vs denominators in bridge telemetry."""

import json
import sys
from collections import defaultdict
from pathlib import Path

TELEMETRY_GLOBS = ("*-telemetry.jsonl", "*.telemetry.jsonl", "*-bridge.jsonl")
BAD_ID_MARKERS = (
    "task not found",
    "not found",
    "is not assigned to",
    "unknown task",
    "unknown statement",
    "unknown closeout run_id",
)
TASK_TOOLS = {
    "report_progress",
    "ask_orchestrator",
    "ask_alice",
    "submit_result",
    "reply",
    "set_task_state",
}


def scan(root: Path) -> None:
    # Key: (harness, model, tool)
    calls: dict[tuple[str, str, str], int] = defaultdict(int)
    bad_id_calls: dict[tuple[str, str, str], int] = defaultdict(int)
    distinct_bad_ids: dict[tuple[str, str, str], set[tuple[str, str | None]]] = defaultdict(set)
    affected_sessions: dict[tuple[str, str, str], set[tuple[str, str | None, str | None]]] = (
        defaultdict(set)
    )
    # TelemetryLog does not log an `already_held` flag; count repeat
    # `await_assignment` deliveries of an already-seen task_id per run/agent.
    seen_assignments: set[tuple[str, str | None, str]] = set()
    repeat_deliveries: dict[tuple[str, str], int] = defaultdict(int)

    paths = sorted(
        {path for pattern in TELEMETRY_GLOBS for path in root.rglob(pattern) if path.is_file()}
    )
    for path in paths:
        run_key = str(path.parent.parent if path.parent.name == "sessions" else path.parent)
        harness = model = "unknown"
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("event") == "session_started":
                harness = rec.get("harness", harness)
                model = rec.get("model", model)
                continue
            # TelemetryLog.finish_tool emits phase="success" or phase="error".
            if rec.get("event") != "tool_call" or rec.get("phase") not in ("success", "error"):
                continue
            tool = rec.get("tool", "unknown")
            key = (harness, model, tool)
            calls[key] += 1
            if rec.get("phase") == "error":
                err = str(rec.get("error") or "").lower()
                if tool in TASK_TOOLS and any(m in err for m in BAD_ID_MARKERS):
                    bad_id_calls[key] += 1
                    distinct_bad_ids[key].add((run_key, rec.get("task_id")))
                    affected_sessions[key].add((run_key, rec.get("agent"), rec.get("session_id")))
            elif tool == "await_assignment" and isinstance(rec.get("task_id"), str):
                seen_key = (run_key, rec.get("agent"), rec["task_id"])
                if seen_key in seen_assignments:
                    repeat_deliveries[(harness, model)] += 1
                else:
                    seen_assignments.add(seen_key)

    print(
        f"{'Harness':<14} {'Model':<38} {'Tool':<18} {'Calls':>6} {'BadID':>6} "
        f"{'Distinct':>8} {'Sessions':>8}"
    )
    for key in sorted(calls):
        if key[2] not in TASK_TOOLS and not bad_id_calls[key]:
            continue
        h, m, t = key
        print(
            f"{h:<14} {m:<38} {t:<18} {calls[key]:>6} {bad_id_calls[key]:>6} "
            f"{len(distinct_bad_ids[key]):>8} {len(affected_sessions[key]):>8}"
        )

    if repeat_deliveries:
        print(f"\n{'Harness':<14} {'Model':<38} {'RepeatDeliv':>11}")
        for (h, m), count in sorted(repeat_deliveries.items()):
            print(f"{h:<14} {m:<38} {count:>11}")


if __name__ == "__main__":
    scan(Path(sys.argv[1]))
```
