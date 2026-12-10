# Implementation plan — MVP Milestone M6: token budget and MVP acceptance

**Status:** Proposed in [#912](https://github.com/RoboNater/robomate/issues/912);
roadmap [#2](https://github.com/RoboNater/robomate/issues/2), section M6.
Inventory checked on `origin/main` at `25bd1f8` (2026-12-10). This PR adds only
the plan; the steps below apply the spec deltas alongside their implementations,
and triage opens the step issues after merge.

## What M6 has to deliver

The [MVP spec §13](../mvp-spec.md#13-implementation-plan) milestone row:

> | # | Milestone | Deliverable | Done when |
> |---|---|---|---|
> | M6 | Token budget + MVP acceptance | Baseline from accounting; #22 levers; retention (#23) | Two acceptance runs (GitHub, GitLab), mixed certified harnesses, each with a changes-requested round, one component restart, and two queued statements; per-run bytes by role reported against the baseline; setup from `robomate up` to first assignment timed |

### Inventory on main

“Done” requires code and test evidence on `main` (or a verified run where the
requirement is itself a run). Code that exists without a test or end-to-end
proof for the done-when clause is “partial”. Sources: open and closed issue
searches, [roadmap #2](https://github.com/RoboNater/robomate/issues/2),
[#22](https://github.com/RoboNater/robomate/issues/22),
[#23](https://github.com/RoboNater/robomate/issues/23), and the code, tests and
evidence files on `origin/main` at `25bd1f8`.

| §13 deliverable item or done-when clause | State | Evidence on main | Remainder |
|---|---|---|---|
| Baseline from accounting | Partial | [#7](https://github.com/RoboNater/robomate/issues/7), [#42](https://github.com/RoboNater/robomate/issues/42). `CallAccounting` in [`accounting.py`](../../packages/hub/src/agent_hub/accounting.py), `call_log` table in [`database.py`](../../packages/hub/src/agent_hub/database.py), `robomate up` enables `HUB_CALL_ACCOUNTING=1` by default in [`cli.py`](../../packages/cli/src/robomate/cli.py), orchestrator `McpAccounting` in [`worker_mcp/accounting.py`](../../packages/worker_mcp/src/worker_mcp/accounting.py) and `hub.record_calls` in [`rpc.py`](../../packages/hub/src/agent_hub/rpc.py), tested in [`test_accounting.py`](../../tests/test_accounting.py) and [`test_rpc.py`](../../tests/test_rpc.py). [`scripts/hub-report.py`](../../scripts/hub-report.py) renders per-agent totals (`test_hub_report.py`). Historical runs exist in [`call-bytes-20260921032414.md`](../evidence/call-bytes-20260921032414.md) (PoC replay) and [`m2-20261205_ea4c199f.md`](../evidence/m2-20261205_ea4c199f.md). | `hub-report.py` aggregates the whole `call_log` table without `--run-id` filtering and lacks per-tool `content_bytes`/`repeat_bytes`/`null_event` and baseline-diff output. `dev/measure-call-bytes.py` uses the retired PoC tool dialect, and no committed tool measures `tools/list` byte sizes. No post-M2 multi-run baseline document exists. Steps 1, 1b, 2. |
| `#22` levers | Partial | Several levers from §11 landed in M2/M3: per-join long holds up to 1780–1800 s (#559 / M3 Step 1, `waits.py`), `on_done: release` default (§7.2), `unchanged (<hash>)` on repeat orchestrator `join` (`rpc.py`), `get_state` omitting task instructions and `bridge_source` (`store.py`), compact repeat reminders on `await_assignment` (#326/#434), and Codex wait-polling guidance (#558). M3 measured the static tool catalog ([M3 plan](implementation-plan-mvp-m3.md#tool-catalog)). | No conditional `get_role_guide` (and paged orchestrator guide fetches re-download the full 65.6 KB guide on every page), no `get_state` delta/compactness pass, no `wait_for_event` null-event evaluation, no docstring/schema trim, and §15's tool-surface decision is still open. Steps 1b, 4, 5. |
| Retention (`#23`) | Missing | `call_log` is created in `database.py` with only `idx_call_log_actor ON call_log(actor, tool)`. `sweeper.py` runs only lease/liveness, stall and CI-watch loops. `CallAccounting.record` opens a new SQLite connection and executes 1–2 `SELECT`s plus 1 `INSERT` synchronously per call. | No retention bound, no startup or sweeper pruning, no index on `(workflow_id, started)`, and no measured write-overhead benchmark. Step 3. |
| Two acceptance runs (GitHub, GitLab) | Missing | M2 acceptance ([`m2-20261205_ea4c199f.md`](../evidence/m2-20261205_ea4c199f.md)) ran GitHub-only; M5 acceptance ([`m5-20261004_operator.md`](../evidence/m5-20261004_operator.md)) ran GitLab on the retired `prepare-run.py` path. | Live post-M2/M3/M4 acceptance runs on GitHub and self-hosted GitLab (`#69`). Steps 7–8. |
| Mixed certified harnesses | Partial | [`docs/harnesses.md`](../harnesses.md) records Linux certification (3/3) for OpenCode 2.4.2 ([evidence](../evidence/m3-certify-opencode-2.4.2.md)) and AntiGravity 1.5.25 ([evidence](../evidence/m3-certify-antigravity-1.5.25.md)). Claude Code and Codex wait on [#880](https://github.com/RoboNater/robomate/issues/880) and [#662](https://github.com/RoboNater/robomate/issues/662). | Run mixed certified teams from `docs/harnesses.md` across both M6 acceptance runs. Steps 7–8. |
| Each run with a changes-requested round, one component restart, and two queued statements | Partial | Scripted tests cover changes-requested rounds, component restarts (`tests/test_resume.py`), and sequential queued workflows (`tests/test_store.py`, `tests/test_rpc.py`). | No scripted combined rehearsal and no live GitHub or GitLab acceptance run exercising all three in one hub. Steps 6a, 6b, 7, 8. |
| Per-run bytes by role, reported against the baseline | Missing | `scripts/hub-report.py` computes per-agent bytes for a whole `hub.db` (picking `workflow[0]`); [`run_report.py`](../../packages/hub/src/agent_hub/run_report.py) (`robomate report`) does not include byte accounting. | Per-run `workflow_id` filtering, normalized per-task/round figures, and baseline-comparison table in `hub-report.py`, used in scripted rehearsal and both acceptance runs. Steps 1, 2, 6a, 7, 8. |
| Setup timed, from `robomate up` to the first assignment | Partial | `robomate up` logs `stage … at <iso>` timestamps to **stderr** (`agent_hub_common/startup.py`, visible in [`m2-20261205_ea4c199f.md`](../evidence/m2-20261205_ea4c199f.md)); `hub.json` records `started_at`; `hub.db` records `agent_checked_in`, `work_submitted`, `task.created`, and `call_log` rows with `tool='await_assignment' AND outcome='assignment'` (`protocol.py:1174`); worker bridge telemetry records the `assigned` moment (`hub-report.py:353`). | No automated milestone calculation or recorded setup-time evidence for acceptance runs. Steps 1, 6a, 7, 8. |

## Facts from the current code that shape the plan

1. **Accounting is on by default in `robomate up`, off in the standalone `hub` app.**
   `cli.py` sets `"HUB_CALL_ACCOUNTING": "0" if args.no_call_accounting else "1"`,
   while `HubSettings.call_accounting` defaults to `False`. `CallAccounting.record`
   (`packages/hub/src/agent_hub/accounting.py`) opens a new SQLite connection on
   every call, runs 1–2 `SELECT` queries to resolve the live (or newest)
   `workflow_id`, and executes one `INSERT INTO call_log` synchronously on the
   request path.
2. **Alice and workers are accounted at different boundaries.**
   `worker_mcp/main.py` wraps every `robomate mcp` bridge's stdio pipe with
   `McpAccounting`, which measures `bytes_in`, `bytes_out`, `content_bytes` and
   line-by-line `repeat_bytes`. However, `record_call` ships rows to
   `hub.record_calls` (`boundary='mcp'`) **only** when the bridge joins as an
   orchestrator; worker stdio framing is discarded there. Workers appear in
   `call_log` solely via the hub's HTTP routes (`/a2a`, `/guides/{role}.md`,
   `/whoami`) as `boundary='a2a'` wire bytes. Worker MCP-side bytes
   (`mcp_request_bytes`, `mcp_result_bytes`) are recorded only when
   `HUB_TELEMETRY_LOG` is set (e.g. `sessions/<agent>-bridge.jsonl` written by
   `agent-launcher.py`). Interactive workers started without `HUB_TELEMETRY_LOG`
   therefore have `call_log` A2A wire bytes but no MCP-side telemetry (visible in
   M2 Hub A `m2a`, where Bob and Charlie showed `0 / 0` MCP bytes).
3. **`hub-report.py` is whole-hub, not per-run.**
   `scripts/hub-report.py` reads `SELECT * FROM call_log` without filtering by
   `workflow_id` and selects `snapshot["workflow"][0]` as the workflow. On a hub
   that runs two queued statements — which M6 acceptance requires — `hub-report.py`
   currently conflates both runs' bytes into one total.
4. **Paged orchestrator guide fetches re-download the entire guide per page.**
   On `origin/main` (`25bd1f8`), `guides/orchestrator.md` is 61,233 bytes plus
   4,383 bytes for `guides/forge/orchestrator-github.md` (65,616 bytes total;
   65,384 bytes for GitLab). `guide_pages.py` slices the guide into 18 KB
   JSON-escaped pages (4 pages), and `worker_mcp/tools.py:get_role_guide` calls
   `resolved.get_role_guide("orchestrator")` over HTTP on **every** page call,
   transferring ~262 KB over HTTP per join. That directly explains the identical
   `255,260` A2A recv bytes recorded for Alice in both M2 Hub A and Hub B.
5. **Worker role guides have no conditional fetch.**
   `worker_mcp/client.py:get_role_guide` performs an unconditional
   `GET /guides/{role}.md` on every assignment. Current composed GitHub sizes on
   `main` are: `worker.md` 28,137 bytes (inline on `join`), `reviewer.md`
   17,211 bytes, `implementer.md` 12,371 bytes, `rebase.md` 7,414 bytes,
   `closeout.md` 4,241 bytes (GitLab appendix adds 849 bytes). Over a multi-round
   run (implement → address → rebase → closeout; review → re-review), workers
   re-receive identical guides multiple times in the same session.
6. **Current static MCP tool catalog size and missing probe/replay tools.**
   A hub-free `list_tools()` probe of `create_worker_mcp(..., include_orchestrator=True)`
   on `origin/main` (`25bd1f8`) returns **24 tools**, **22,739** compact UTF-8
   array bytes, **11,559** `inputSchema` bytes, and **7,255** description bytes
   (consistent with M3's 22,402-byte Step 4 measurement). However, no committed
   script computes those byte counts (`robomate install --check-catalog` checks
   PATH-installed bridge compatibility rather than measuring bytes, and exits 1
   whenever the PATH install lags the checkout), and `dev/measure-call-bytes.py`
   still replays the retired PoC tool dialect.
7. **`get_state` and `wait_for_event` shapes.**
   `store.get_state()` already drops task `instructions`, `already_held`,
   `reattached_task` and `bridge_source`, but returns every task summary of the
   current workflow (including completed tasks) and full agent records on every
   call. `OrchestratorOps.wait_for_event` still returns `{"event": None}` on
   timeout; however, M3's 1780–1800 s hold ceilings make timeout frequency far
   lower than in the PoC's 100 s waits.
8. **Queue submission, setup-timing sources, and `workflow` columns.**
   - `robomate submit` always creates a `queued` workflow (`force_queued=True`;
     `submit.py`, `store.py:1283-1285`), and a second submit while one run is
     queued and none is live is refused (`store.py:1278-1282`). Run 1 only
     becomes `active` when Alice calls `start_workflow()`.
   - `robomate up` writes its `stage … at <iso>` markers to **stderr**
     (`agent_hub_common/startup.py`), not stdout. The `task` table has `created`
     (no `picked_up` column); first assignment delivery is recorded in
     `call_log` (`tool='await_assignment' AND outcome='assignment'`,
     `protocol.py:1174`) and in worker bridge telemetry's `assigned` timestamp
     (`hub-report.py:353`).
   - `workflow` has `created`, `activated_at`, `delivery_verified_at`, and
     `abandoned_at` (no `finished` column), and `call_log` has only
     `idx_call_log_actor ON call_log(actor, tool)`. At 30 s heartbeats, two
     workers add ~5,760 heartbeat rows per day before any substantive work.

## Design

### The baseline

- **Which runs.** Measure on **at least 3 completed post-M2 runs** on GitHub
  using the current joined topology (`robomate up` with `HUB_CALL_ACCOUNTING=1`
  and `agent-launcher.py` / `start-run.py` so `sessions/<agent>-bridge.jsonl`
  telemetry is present for all three roles), spanning at least two harnesses and
  including **at least one multi-round run** (with a `changes_requested` round).
  GitHub runs are sufficient for the `#22` lever baseline because hub MCP/A2A
  payload structure is forge-neutral aside from the ~850-byte difference between
  `github.md` and `gitlab.md`; the GitLab acceptance run reports its bytes
  against this baseline and notes the appendix delta.
- **Can existing reports be used?** **No as the authoritative M6 baseline; yes as
  historical context.**
  - [`call-bytes-20260921032414.md`](../evidence/call-bytes-20260921032414.md)
    is a PoC-era scripted replay (`dev/measure-call-bytes.py`) of a pre-M2
    10-tool stdio hub.
  - [`m5-20261004_operator.md`](../evidence/m5-20261004_operator.md) ran on the
    retired `prepare-run.py` path before served orchestrator guides and
    hub-collected closeout.
  - [`m2-20261205_ea4c199f.md`](../evidence/m2-20261205_ea4c199f.md) (`m2a`,
    `m2b`) is post-M2, but `m2a` was all-interactive (no worker telemetry),
    neither doc includes per-tool `content_bytes`/`repeat_bytes`/`null_event`
    tables, and `hub-report.py` lacked `--run-id` filtering.
  - However, **existing local `hub.db` + `sessions/*-bridge.jsonl` directories**
    from recent completed dogfooding runs on the operator's host *are* directly
    usable as inputs to Step 1's updated `hub-report.py --run-id`, so Step 2
    need not spend new LLM runs if ≥3 qualifying runs are already on disk.
- **What is counted.** For each baseline run (filtered by `workflow_id`):
  1. **Per-role totals and normalized figures** (`alice` / orchestrator, `bob` /
     implementer, `charlie` / reviewer): calls, MCP `bytes_in` / `bytes_out` /
     `content_bytes` / `repeat_bytes`, A2A `bytes_in` / `bytes_out`, heartbeat
     count, and **per-task / per-round normalized** bytes so runs with different
     round counts remain comparable.
  2. **Per-tool breakdown** per role: calls, `bytes_in`, `bytes_out`,
     `content_bytes`, `repeat_bytes`, `out/call`, and `null_event`/`timeout`
     count and share.
  3. **Tool definitions vs. tool results:** static `tools/list` catalog size
     (total array bytes, `inputSchema` bytes, description bytes) measured by
     Step 1b's committed catalog probe, reported alongside per-run tool-result
     `content_bytes` and the agent's turn/call count so the operator can see
     definitions vs. results separately.
  4. **Client-side / harness-reported usage:** optional supplementary column
     when a harness log already reports input/output/cached tokens, **not**
     required for baseline or lever acceptance. Provider-neutral UTF-8 body
     bytes from `call_log` and bridge telemetry remain the authoritative metric
     per §11; operator-facing model usage reporting is tracked separately in
     [#911](https://github.com/RoboNater/robomate/issues/911).
- **Where recorded.** Committed as `docs/evidence/m6-baseline-<YYYYMMDD>.md`
  with a machine-readable companion `docs/evidence/m6-baseline-<YYYYMMDD>.json`
  generated by `scripts/hub-report.py` and Step 1b's catalog probe (never
  hand-typed).

### `#22` levers, the §15 tool-surface decision, and the per-run target

Step 4 (`get_role_guide` caching and conditional fetch) is unconditionally
justified by current code facts and measures its own before/after on Step 1b's
deterministic replay. Step 5's Alice payload candidates wait for Step 2's
baseline before any wire or payload shape changes. Every lever must preserve all
`#22` / §11 rails (fresh guide check on every assignment, full `get_state` on
restart/reconciliation, durable statement and policy authoritative).

| Candidate | Target | Rule to implement | How measured & acceptance bar |
|---|---|---|---|
| **1. Paged-guide cache + conditional `get_role_guide`** (Step 4) | Orchestrator HTTP guide re-fetches (~195 KB/join) and repeated worker guide bodies across assignments (§11) | Always worth doing on current code facts (verified 4× re-download + multi-assignment re-fetches). | Bridge caches the fetched guide by `(role, etag/sha256)` within the session so pages 2..N do not re-fetch HTTP, and sends `If-None-Match` on subsequent `get_role_guide(role)` calls. Hub returns `304 Not Modified` (and the bridge returns `"unchanged (<sha256>): the copy you received earlier in this session still applies; call get_role_guide(role=<role>, force=True) if compacted"`). Edited guide changes the hash and delivers full text immediately; `force=True` always delivers full text. **Accept if** ≥50% reduction in `get_role_guide` A2A + worker `content_bytes` on Step 1b's multi-round replay, with tests proving an edited guide is picked up on the next assignment. |
| **2. Tool docstring & schema trimming** (Step 5) | `tools/list` static catalog (22,739 bytes; 7,255 description bytes) | Implement if description + redundant schema text can be tightened without removing contract semantics. | Step 1b's committed catalog byte probe (`dev/measure-tool-catalog.py`) before/after. **Accept if** ≥15% reduction in `tools/list` description bytes (or ≥10% total `tools/list` bytes) with all existing tool/schema tests passing and zero loss of required argument/return documentation. |
| **3. §15 tool-surface decision (static vs. `notifications/tools/list_changed`)** (Step 5) | Static catalog (24 tools, 22.7 KB) vs. per-role projection (12–19 tools, ~13–14 KB; ~9 KB delta) | **Default: keep one static catalog (trimmed) and close §15.** Switch to per-role `notifications/tools/list_changed` **only if** Step 2's baseline shows `tools/list` represents >15% of estimated context AND a live probe confirms every MVP-certified harness handles `notifications/tools/list_changed` cleanly on `join` without losing tools or requiring reconnect. | Modern providers prompt-cache the static tool prefix after turn 1, whereas dynamic `list_changed` invalidates prefix caches on `join` and varies across MCP clients. Keeping one static catalog (trimmed) preserves `robomate install --check-catalog` and avoids client-specific projection bugs. Record the settled decision in §8 and §15. |
| **4. `get_state` compactness / delta** (Step 5) | Alice `get_state` `content_bytes` and `repeat_bytes` | Implement **only if** Step 2's baseline shows `get_state` is ≥10% of Alice's `content_bytes` OR `repeat_bytes` > 30% of `get_state` `content_bytes`. Otherwise defer and record the baseline numbers. | E.g. omit verbose fields of already-completed tasks by default (with `full=True` for restart/reconciliation) or support `since_task_ordinal` / compact completed-task rows, plus guide note on when `get_state` is needed. **Accept if** ≥25% reduction in `get_state` `content_bytes` on Step 1b's multi-round replay and a test proves full vs. compact/delta equivalence. |
| **5. `wait_for_event` null-event shape** (Step 5) | Alice `wait_for_event` `null_event` `content_bytes` | Implement **only if** Step 2's baseline shows `null_event` results are ≥5% of Alice's `content_bytes`. Otherwise skip (M3's 1780–1800 s holds already minimized timeouts; changing `{"event": null}` risks client compatibility for negligible gain). | Before/after Step 1b replay count of `null_event` bytes. **Accept if** ≥50% reduction on `null_event` bytes and Alice's loop/ack tests pass. |

**Before-and-after verification and per-run target (§11 "Baseline first, then a
target"):**
- Every lever PR runs Step 1b's deterministic multi-round replay before and
  after, producing `hub-report.py --run-id --compare-baseline` tables with zero
  LLM variance, and updates `docs/mvp-spec.md` §8 / §11 / §15 as applicable.
  Candidates below their Step 2 trigger threshold are recorded as deferred with
  their baseline numbers.
- After Steps 4 and 5 land, Step 5 records the **post-lever per-role target**
  (raw replay totals plus **per-task / per-round normalized** bytes by role) in
  `docs/mvp-spec.md` §11 / the baseline doc.
- In Steps 7 and 8, each acceptance run reports **both** raw totals and
  per-task/round normalized bytes by role against Step 2's baseline, with
  **restart overhead** (extra `join` and `get_role_guide` calls caused by the
  injected restart) broken out separately. M6 acceptance reports against the
  target rather than failing on a legitimately larger issue, while any
  unexplained normalized regression >15% above the post-lever target is filed
  as a follow-up finding.

### `#23`: Retention and write overhead

- **Accounting stays on by default in `robomate up`.** §11 mandates
  *"Accounting on by default (#7); `call_log` retention bounded (#23), since hubs
  now live for days."* `robomate up --no-call-accounting` remains the explicit
  opt-out; the standalone `hub` entry point keeps `HUB_CALL_ACCOUNTING=0` by
  default for isolated tests.
- **Measure write overhead first.** Step 3 adds a repeatable benchmark
  (`dev/bench-call-accounting.py`) measuring hub request latency (p50, p95, max)
  and SQLite lock errors at production heartbeat rates (2–4 workers at 30 s,
  plus bursty A2A/RPC calls and held streams) with `HUB_CALL_ACCOUNTING=0` vs.
  `1`.
  - **Overhead threshold:** if p95 added latency exceeds **5 ms** or any
    `SQLITE_BUSY` occurs under load, move `CallAccounting.record` off the
    synchronous request path onto a bounded in-memory buffer flushed
    periodically (e.g. every 5 s or 64 rows) and flushed synchronously on
    workflow terminal transitions and hub shutdown. If overhead is ≤5 ms with
    zero lock contention, keep the simple synchronous write (still switching
    `workflow_id` lookup to use the hub's cached live-workflow ID or a single
    indexed query) and record the measured numbers in the PR.
- **Retention policy.** Bound `call_log` by **both** run count and age,
  configurable via environment / `HubSettings`:
  - `HUB_CALL_LOG_RETAIN_RUNS` (default **20** terminal workflows);
  - `HUB_CALL_LOG_RETAIN_DAYS` (default **30** days).
  - **Ordering and age definitions** (per `#209`, wall clock can step backwards,
    and `workflow` has no `finished` column):
    - Rank terminal workflows (`done`, `abandoned`) by durable insertion order
      (`workflow.rowid DESC`) when keeping the newest `RETAIN_RUNS`.
    - Compute a terminal workflow's age from `MAX(call_log.finished)` for that
      `workflow_id`, falling back to
      `COALESCE(workflow.delivery_verified_at, workflow.abandoned_at, workflow.created)`
      when a workflow has no `call_log` rows.
  - **Hard invariants:**
    1. **Never prune** rows whose `workflow_id` belongs to a live (`active`,
       `paused`, `escalated`) or `queued` workflow.
    2. Prune terminal-workflow rows (`done`, `abandoned`) beyond the newest
       `RETAIN_RUNS` terminal workflows **or** older than `RETAIN_DAYS` (using
       the hub's injected clock so tests use `frozen_clock`).
    3. Prune pre-workflow / hub-level rows (`workflow_id IS NULL`) older than
       `RETAIN_DAYS`.
    4. Run pruning once at hub startup and periodically from `sweeper.py`
       (hourly cadence on the hub clock).
  - **Index:** add `CREATE INDEX IF NOT EXISTS idx_call_log_workflow_started ON call_log(workflow_id, started)`
    so both per-run `hub-report.py --run-id` queries and retention pruning avoid
    full table scans. This requires a DB migration — **do not name a version
    number here**; Step 3 claims its version on `#409` at pickup.

### Acceptance (§13 M6 done-when)

Separate **scripted tests** (Steps 6a and 6b, CI-enforced on Linux and Windows)
from the **two live acceptance runs** (Steps 7 and 8, Lane 4 operator-driven).
M6 acceptance is Linux-hosted; native Windows remains covered by the `windows`
CI job and the per-platform rows in [`docs/harnesses.md`](../harnesses.md).

- **Harness mix and version pinning.**
  - **Minimum acceptable mix:** ≥2 distinct certified tuples from
    [`docs/harnesses.md`](../harnesses.md), with `reviewer_harness_differs: true`
    (implementer ≠ reviewer harness) and Alice on a tuple certified in the
    orchestrator seat. Rotate the mix across Steps 7 and 8 when ≥3 tuples are
    certified.
  - **Version drift control:** pin or verify the exact certified harness
    versions and execution modes before starting, with harness auto-update
    disabled during acceptance, and record the exact versions and
    `robomate install --list` output in each evidence doc.
  - **Preferred mix** (once Claude Code and Codex finish `#662` after `#880`):
    - **Step 7 (GitHub):** Alice = OpenCode (certified non-Claude orchestrator),
      Bob = Claude Code, Charlie = Codex.
    - **Step 8 (GitLab):** Alice = Claude Code or OpenCode, Bob = Codex or
      Claude Code (preferring a harness with automatic exact-ID capture — Claude
      Code or Codex — for the killed-agent seat; not AntiGravity, whose resume
      requires manual conversation-ID entry per §9.4), Charlie = AntiGravity or
      OpenCode (with Bob ≠ Charlie).
  - **Contingency** if only OpenCode 2.4.2 and AntiGravity 1.5.25 are certified
    when acceptance runs: use OpenCode + AntiGravity with implementer ≠ reviewer
    and OpenCode in the Step 8 killed-agent seat, recording the operator's
    `opencode session list` lookup (to supply the exact session ID to
    `agent-launcher.py resume`, per §9.4) as an expected operator terminal step
    in the evidence.
- **Two queued statements per hub (without operator chat).**
  Because `robomate submit` always queues (`force_queued=True`, `store.py:1283-1285`)
  and refuses a second submit while one run is queued and none is live
  (`store.py:1278-1282`), follow this exact sequence with no operator chat:
  1. Start one hub (`robomate up --agents alice,bob,charlie 2>up.log`) and launch
     the three agents with `agent-launcher.py` (fixed launcher-scripted mode so
     setup timing and `HUB_TELEMETRY_LOG` are consistent).
  2. Submit Statement 1: `robomate submit --issue <N1>` (queues Run 1).
  3. Wait with a bounded poll of `robomate status --json` until Alice calls
     `start_workflow()` and Run 1 shows `status == "active"`.
  4. Submit Statement 2: `robomate submit --issue <N2>` (queues Run 2 behind
     active Run 1).
  5. After Run 1 reaches `done`, the hub activates Run 2 automatically and keeps
     workers joined (§7.2). Note: `agent-launcher.py` is per-workflow (§9.4), so
     start fresh launchers for Run 2 once Run 1 completes (or use long-lived CLI
     sessions that stay on `await_assignment` across the transition); document
     the exact handoff in the evidence.
- **Changes-requested round (without operator chat) and attempt budget.**
  Never chat with workers or instruct an implementer to introduce a fake bug.
  Choose issues from task shapes that naturally drew findings in earlier
  multi-round runs (such as multi-requirement doc/code/test issues like those in
  [`m5-20261004_operator.md`](../evidence/m5-20261004_operator.md) and
  [`m2-20261205_ea4c199f.md`](../evidence/m2-20261205_ea4c199f.md)). If Run 1
  approves on round 1, Run 2 provides a second natural chance. Set an **attempt
  budget of 3 statements** per forge: if neither Run 1 nor Run 2 produces a
  `changes_requested` round, queue at most one additional statement *after Run 2
  activates* (`store.py:1278-1282`). If all 3 approve cleanly on round 1, stop
  and let the operator decide whether to seed a stricter issue for a fresh
  attempt; record every attempt per `poc-lessons`.
- **One component restart per run (without operator chat).**
  Performed from the operator terminal while a task is in flight, exercising
  both restart paths across the two forges:
  - **Step 7 (GitHub) — hub restart:** stop the hub (`robomate down` or
    `SIGTERM`) mid-task, then restart it with `robomate up` in the same owning
    checkout. Verify port/`hub_id` reuse, bridge reconnect, zero duplicate
    tasks/PRs, and clean continuation to `done`.
  - **Step 8 (GitLab) — agent restart:** kill one active agent mid-task —
    preferring Claude Code or Codex (automatic exact-ID capture) when certified;
    if OpenCode holds the seat, look up the session ID with `opencode session
    list` (§9.4) and record that terminal lookup as an expected operator step —
    and resume it via `agent-launcher.py resume <agent>` (or `join(...,
    takeover=true)` in its worktree). Verify task reattachment / orchestrator
    reconciliation and zero duplicate actions.
- **Per-run bytes by role vs. baseline.**
  After both queued runs reach `done`, run:
  ```sh
  uv run --locked python scripts/hub-report.py --state-dir <state_dir> --run-id <run_id> \
    --compare-baseline docs/evidence/m6-baseline-<YYYYMMDD>.json --format md
  ```
  for **each** `run_id` (Run 1 and Run 2) and include both tables (raw totals,
  per-task/round normalized figures, and restart overhead broken out separately)
  in the evidence document, noting the ~850-byte GitLab appendix difference on
  Step 8.
- **Setup timed, from `robomate up` to the first assignment.**
  Measured without manual arithmetic using Step 1's `--setup-timing` output in
  **launcher-scripted** mode:
  - `t0`: `robomate up`'s `stage command started at <iso>` line captured from
    **stderr** (`robomate up ... 2>up.log`, or `start-run.py`'s hub stderr log),
    passed via `--up-started <iso>` (or `--up-log <path>`).
  - `serving`: `hub.json`'s `started_at` (cross-checked with `stage serving at
    <iso>` in stderr).
  - `first_join`, `all_joined`, `work_submitted`: `agent_checked_in` and
    `work_submitted` event timestamps in `hub.db`.
  - `first_task_created`: earliest `task.created` in `hub.db` for the run.
  - `t1` (**first assignment delivered**): earliest `call_log` row for the run
    with `tool = 'await_assignment' AND outcome = 'assignment'`
    (`protocol.py:1174`), cross-checked against worker bridge telemetry's
    `assigned` timestamp (`hub-report.py:353`).
  Report segmented durations (`up_started → serving`, `serving → all_joined`,
  `all_joined → first_assignment`, and total `up_started → first_assignment`) in
  seconds so launcher/human startup time is separated from hub/Alice dispatch
  time.
- **Operator prerequisites.**
  - Linux host (Ubuntu 24.04 with `scripts/host-setup/ubuntu-24.04/verify-sandboxes.sh`
    passing) with network access to GitHub and `gitlab-box.local`.
  - `robomate` installed via `scripts/install-tool.py` at the tested commit;
    `robomate install --list` current for every participating harness.
  - Authenticated `gh` (GitHub) and `glab` ≥ 1.36.0 (1.135.0 tested, `#882`)
    for `gitlab-box.local` under the shared `RoboNater` account.
  - **GitHub target (Step 7):** `RoboNater/robomate` with two small real issues
    (as in M2 `#249`'s `#827` and `#781`, where required checks `test`,
    `windows`, `probe`, `probe-100` satisfy `robomate submit`'s strict CI
    preflight and squash merge without native approvals), **or** a dedicated
    GitHub sandbox repository configured with a required GitHub Actions CI check
    and squash/merge settings compatible with `robomate submit` preflight. Name
    the chosen repo, its required checks, and its branch settings in the
    evidence doc.
  - **GitLab target (Step 8, [#69](https://github.com/RoboNater/robomate/issues/69)):**
    `gitlab-box.local` reachable, `runner01` online, `robomate-glab-sandbox` at
    its `#69` settings baseline (`merge_method=merge`, no auto-rebase, no merge
    trains, branch pipelines only, Auto DevOps off, "Pipelines must succeed"
    on), with two ready sandbox issues.
- **Evidence documents.**
  - `docs/evidence/m6-github-<run1-id>.md`
  - `docs/evidence/m6-gitlab-<run1-id>.md`
  Each records: robomate commit, certified harness tuples and exact versions
  (with auto-update off), `robomate install --list`, segmented setup-timing
  breakdown (`t0 → t1`), both run IDs with PR/MR URLs and approved + merged
  SHAs, CR round finding IDs and review URLs, component restart timestamps and
  zero-duplication verification, `robomate report` summary (all findings
  dispositioned, 3/3 retrospectives), per-run bytes by role (raw, normalized,
  and restart overhead) vs. Step 2 baseline and Step 5 target, and full attempt
  history (`poc-lessons`).

### What else stands between here and MVP acceptance

Open non-`post-mvp` issues that M6 acceptance depends on or could hit (pointers
and dependencies only; none are re-planned here):

| Issue | What it is | Relation to M6 acceptance |
|---|---|---|
| [#880](https://github.com/RoboNater/robomate/issues/880) → [#662](https://github.com/RoboNater/robomate/issues/662) (and [#743](https://github.com/RoboNater/robomate/issues/743)) | Certify task text fix (`#880`) and M3 Step 8 required CLI certification (`#662`) | **Required tuples must be certified in `docs/harnesses.md` before Steps 7–8.** OpenCode 2.4.2 and AntiGravity 1.5.25 are already certified; `#880` unblocks Claude Code and Codex. |
| [#663](https://github.com/RoboNater/robomate/issues/663) | M3 Step 9: conditional harness attempts + real non-Claude run | **Must land before Steps 7–8** to complete M3 ahead of M4 and M6 acceptance (§13). |
| [#454](https://github.com/RoboNater/robomate/issues/454) | M4 Step 8: M4 acceptance run | **Must land before Steps 7–8** to complete M4 ahead of M6 acceptance (§13). |
| [#263](https://github.com/RoboNater/robomate/issues/263) → [#907](https://github.com/RoboNater/robomate/issues/907) | Launcher model switch (`#263`) and `robomate agent replace` (`#907`, put in MVP by owner 2026-12-09) | **Must land before declaring MVP acceptance complete.** Does not block Steps 1–6b; should merge before Steps 7–8 so acceptance covers the complete MVP surface. |
| [#869](https://github.com/RoboNater/robomate/issues/869) | `start-run.py` stops waiting after its hub is restarted | **Required before Step 7 if Step 7 uses `start-run.py`** (otherwise Step 7 runs `robomate up` + `agent-launcher.py` directly so the hub restart is clean). |
| [#879](https://github.com/RoboNater/robomate/issues/879), [#863](https://github.com/RoboNater/robomate/issues/863) | AntiGravity tool commands outlive stop / orphaned POSIX harness groups | **Recommended before Steps 7–8** when AntiGravity is in the harness mix. |
| [#802](https://github.com/RoboNater/robomate/issues/802) item 4 (after [#913](https://github.com/RoboNater/robomate/issues/913)) | Post-run review prototype keep-or-remove decision (~10 reviewed runs; owner decision) | **Must be decided by the owner before closing the MVP** (to either add to `mvp-spec.md` or remove). Does not block Steps 1–6b or running Steps 7–8. |
| [#69](https://github.com/RoboNater/robomate/issues/69), [#882](https://github.com/RoboNater/robomate/issues/882) | Local GitLab instance (`gitlab-box.local`) and `glab` 1.135.0 docs | `#69` host/runner health is a **prerequisite for Step 8**; `#882` is docs-only and can land anytime. |
| [#911](https://github.com/RoboNater/robomate/issues/911), [#883](https://github.com/RoboNater/robomate/issues/883), [#897](https://github.com/RoboNater/robomate/issues/897), [#435](https://github.com/RoboNater/robomate/issues/435), [#396](https://github.com/RoboNater/robomate/issues/396), [#11](https://github.com/RoboNater/robomate/issues/11), [#232](https://github.com/RoboNater/robomate/issues/232), ride-along evidence runs ([#182](https://github.com/RoboNater/robomate/issues/182), [#205](https://github.com/RoboNater/robomate/issues/205), [#358](https://github.com/RoboNater/robomate/issues/358), [#359](https://github.com/RoboNater/robomate/issues/359), [#346](https://github.com/RoboNater/robomate/issues/346), [#631](https://github.com/RoboNater/robomate/issues/631)) | Model usage reporting, Linux sandbox polish, merge-gate/guide hardening, Windows Codex, ride-along checks | **Can follow M6 acceptance.** None blocks Steps 1–8 (`#883` is helpful if landed before Steps 7–8). |

### Order against M3 and M4

§13 keeps the milestone order **M3, then M4, then M6**; changing that order
remains the owner's decision. Technically, M6 splits cleanly:

- **Can start now on Lanes 2 and 4 (in parallel with M3 `#662`/`#663` and M4 `#454`):**
  Steps 1, 1b, 2, 3, 4, 5, 6a, and 6b depend only on shipped M1/M2/M4 hub
  accounting, `hub-report.py`, guides, and `sweeper.py`. None of them depends on
  harness certification or M4's live acceptance run.
- **Wait for certified tuples in `docs/harnesses.md` (`#662`/`#663`), M4 (`#454`), and `#263`/`#907`:**
  Steps 7 and 8 (the two live MVP acceptance runs), because §13 requires mixed
  certified harnesses and puts MVP acceptance last.

## Spec deltas

Each delta is settled here and written into [`docs/mvp-spec.md`](../mvp-spec.md)
by the step that implements it:

| Spec | Delta | Applies in |
|---|---|---|
| §11 | Document per-run `hub-report.py --run-id`, baseline comparison, and `robomate up` (stderr) → first assignment (`call_log` `await_assignment` `outcome='assignment'`) setup-timing output. | Step 1 |
| §11 | Document `call_log` retention defaults (`HUB_CALL_LOG_RETAIN_RUNS`, `HUB_CALL_LOG_RETAIN_DAYS`), `workflow.rowid` ordering, age computation, live/queued preservation, startup + sweeper pruning, and measured overhead / batching outcome. | Step 3 |
| §8, §11 | Document conditional `get_role_guide` (`unchanged (<sha256>)` + `force=True`) and session-scoped paged-guide caching. | Step 4 |
| §8, §11, §15 | Close the §15 tool-surface row (static catalog trimmed, or per-role projection if Step 2's threshold and `list_changed` probe met); document any implemented `get_state` / `wait_for_event` reductions, the post-lever per-role target, and link the baseline evidence. | Step 5 |
| §13 | Link the GitHub and GitLab M6 acceptance evidence documents once Steps 7–8 merge. | Steps 7–8 |

## Steps

Each step is one issue and one independently reviewable PR that leaves `main`
usable.

```text
1 Per-run report & timing ─┬─► 1b Replay & catalog probe ─┬─► 2 Baseline evidence ─► 5 Alice payloads, §15 & target ─┐
                           │                              └─► 4 Guide cache & conditional ───────────────────────────┼─► 7 GitHub acceptance
                           └─► 6a Scripted queue/report/retention ─► 6b Scripted restart rehearsal ──────────────────┼─► 8 GitLab acceptance
3 Retention & overhead (#23) ─┘                                                                                      │
                                                                 (7–8 also wait on certified tuples / #663, #454, #263→#907; 8 also #69)
```

| Edge | Reason |
|---|---|
| 1 → 1b | Step 1b's deterministic replay emits Step 1's `hub-report.py --run-id` JSON/Markdown output. |
| 1b → 2 | Step 2 runs Step 1's report and Step 1b's catalog byte probe to publish the baseline with no hand-typed numbers. |
| 1b → 4 | Step 4 measures its before/after guide-byte savings on Step 1b's deterministic multi-round replay (does not need to wait for Step 2). |
| 2 → 5 | Step 5 selects conditional Alice payload levers (`get_state`, `wait_for_event`) from Step 2's baseline thresholds and sets the post-lever target. |
| 1, 3 → 6a | Step 6a rehearses per-run `hub-report.py` isolation, setup timing, and `#23` retention together in process. |
| 6a → 6b | Step 6b builds the subprocess hub-restart and worker-takeover rehearsal on Step 6a's multi-run queue/report assertions. |
| 4, 5, 6b → 7, 8 | Live acceptance runs start only after both levers and the scripted rehearsals are merged. |

**Parallelism:**
- **Steps 1 and 3** can run in parallel immediately (disjoint files: `scripts/hub-report.py` vs. `packages/hub/src/agent_hub/{accounting,database,sweeper}.py`).
- **Steps 2 and 4** can run in parallel once Step 1b merges; **Step 6a** can
  run in parallel with Steps 1b, 2, 4, and 5 as soon as Steps 1 and 3 merge.
- **Steps 4 and 5** touch disjoint files: **Step 4** owns `guides.py`, `worker_mcp/{client,guide_pages}.py`, `guides/*.md`, `skills/*/SKILL.md`, and *only* `get_role_guide`'s signature/docstring in `worker_mcp/tools.py`; **Step 5** owns `agent_hub_common/orchestrator_tools.py`, `agent_hub/{store,orchestrator}.py`, and the general docstring trim on the remaining tools in `worker_mcp/tools.py`.
- **Steps 7 and 8** can run in either order once Steps 4, 5, 6b, and the M3/M4/`#907` prerequisites land.

| Step | Suggested lane | Operator interaction | DB migration | Wire `hub.schema_version` change |
|---|---|---|---|---|
| 1 | 2, medium model | None | No | No |
| 1b | 2, medium model | None | No | No |
| 2 | 4, operator host | Run report over ≥3 local completed runs and commit evidence | No | No |
| 3 | 2, medium model | None | Yes (index; claim on `#409` at pickup) | No |
| 4 | 2, medium model | None | No | No |
| 5 | 2, medium model | None (optional quick harness probe if projection is considered) | No | No |
| 6a | 2, medium model | None | No | No |
| 6b | 2, medium model | None | No | No |
| 7 | 4, live GitHub | Operator drives hub, restart, and certified harnesses | No | No |
| 8 | 4, live GitLab (`#69`) | Operator drives hub, restart, and certified harnesses | No | No |

No step names or reserves a shared-counter value here. Step 3 claims its DB
schema version on [#409](https://github.com/RoboNater/robomate/issues/409) at
pickup using the [shared-body procedure](editing-shared-bodies.md) and closes
only that claim after merge.

---

### Step 1 — Per-run accounting report, setup timing, and baseline diff

- **Scope:** Extend [`scripts/hub-report.py`](../../scripts/hub-report.py) so it
  can report one workflow in a multi-run hub, break down per-tool bytes
  (`content_bytes`, `repeat_bytes`, `null_event`/`timeout` share), compute
  segmented setup timing from `robomate up` stderr to first assignment, and
  compare a run against a saved baseline JSON (including per-task/round
  normalized figures and restart-overhead breakout). Apply the Step 1 §11 spec
  delta.
- **Approach:**
  - Add `--run-id <run_id>` (resolving `workflow.id` from `workflow.run_id`,
    erroring clearly on unknown ID). Filter `call_log`, `task`, `event`,
    `decision`, and `gate_reading` to that `workflow_id`, and filter worker
    telemetry records to the run's time window (or `task_id` set). Keep the
    default (no `--run-id`) backwards-compatible for single-run hubs.
  - Add a per-tool table (`boundary`, `actor`, `tool`, `calls`, `bytes_in`,
    `bytes_out`, `content_bytes`, `repeat_bytes`, `out/call`, `empty_outcomes`)
    and per-task/round normalized role totals in `text`, `md`, and `json`
    outputs.
  - Add `--setup-timing` with optional `--up-started <ISO-8601>` or
    `--up-log <path>` (parsing `stage command started at <iso>` and `stage
    serving at <iso>` from `robomate up`'s captured **stderr**). Read `serving`
    from `hub.json`'s `started_at` when `--up-log` is omitted; read
    `first_join`, `all_joined`, `work_submitted` from `hub.db` events; read
    `first_task_created` from `task.created`; and read **first assignment**
    from the earliest `call_log` row for the run with `tool='await_assignment'
    AND outcome='assignment'` (`protocol.py:1174`), cross-checked against
    worker telemetry's `assigned` timestamp (`hub-report.py:353`). Report
    segmented durations (`up_started → serving`, `serving → all_joined`,
    `all_joined → first_assignment`, and total `up_started → first_assignment`).
  - Add `--compare-baseline <path.json>` rendering per-role raw and normalized
    before/after bytes and percentage deltas beside the run's figures, with
    extra `join`/`get_role_guide` calls from mid-run restarts broken out
    separately when present.
- **Size:** Medium.
- **Dependencies:** None (can start now, parallel with Step 3).
- **Suggested lane:** Lane 2 (medium model).
- **Operator interaction:** None.
- **Tests:**
  - Extend `tests/test_hub_report.py` with a two-workflow `hub.db` fixture
    verifying `--run-id` isolates Run 1 and Run 2 bytes, per-tool `content_bytes`
    / `repeat_bytes` / `null_event` sums, `--setup-timing` milestone math from
    a captured stderr log + `call_log` `outcome='assignment'` row + telemetry
    cross-check, and `--compare-baseline` Markdown/JSON output.
  ```sh
  uv run --locked pytest tests/test_hub_report.py tests/test_accounting.py
  uv run --locked python scripts/hub-report.py --help
  ```

---

### Step 1b — Current-dialect multi-round replay and tool-catalog byte probe

- **Scope:** Provide the two committed measurement tools that Steps 2, 4, and 5
  depend on: (1) a current-dialect deterministic multi-round byte replay
  (`dev/replay-m6-bytes.py`) replacing the PoC-dialect `dev/measure-call-bytes.py`
  for M6 before/after lever comparisons, and (2) a hub-free tool-catalog byte
  probe (`dev/measure-tool-catalog.py`).
- **Approach:**
  - `dev/replay-m6-bytes.py`: drive a real hub (`HUB_CALL_ACCOUNTING=1`) and
    real `worker_mcp` bridges (reusing `tests/fake_harness.py` patterns, no
    LLMs or network) through a fixed multi-round workflow (join, paged
    orchestrator guide, implement → `changes_requested` → address → re-review →
    closeout → `done`), driving every wait from events rather than timers (and
    disabling or isolating bridge heartbeats for the replay so wall-clock pacing
    cannot introduce variance). Invoke Step 1's `scripts/hub-report.py --run-id
    <id> --format json` (and `--format md`) to emit deterministic per-role and
    per-tool byte figures, reporting any heartbeat/timeout rows separately.
  - `dev/measure-tool-catalog.py`: run a hub-free `list_tools()` probe on
    `create_worker_mcp(..., include_orchestrator=True)` and output tool count,
    compact UTF-8 array bytes, `inputSchema` bytes, description bytes, and
    per-tool breakdown in text or `--format json`.
- **Size:** Medium.
- **Dependencies:** Step 1.
- **Suggested lane:** Lane 2 (medium model).
- **Operator interaction:** None.
- **Tests:**
  - Follow [`docs/development/testing-patterns.md`](testing-patterns.md)
    (subprocess and output-reading recipes for Linux and Windows CI) and
    [`docs/development/testing-time-and-waits.md`](testing-time-and-waits.md).
  - Add `tests/test_m6_measurement_tools.py` verifying both scripts run cleanly,
    produce valid JSON with expected keys, and that `replay-m6-bytes.py` yields
    identical non-heartbeat, non-timeout per-tool byte counts across two
    back-to-back runs (including under `ROBOMATE_TEST_DB_LATENCY_MS=250`).
  ```sh
  uv run --locked pytest tests/test_m6_measurement_tools.py
  ROBOMATE_TEST_DB_LATENCY_MS=250 uv run --locked pytest tests/test_m6_measurement_tools.py
  uv run --locked python dev/measure-tool-catalog.py --format json
  uv run --locked python dev/replay-m6-bytes.py --format md
  ```

---

### Step 2 — Capture and publish the M6 baseline

- **Scope:** Produce the authoritative post-M2 M6 baseline document
  `docs/evidence/m6-baseline-<YYYYMMDD>.md` and its machine-readable companion
  `docs/evidence/m6-baseline-<YYYYMMDD>.json` from ≥3 completed post-M2 GitHub
  runs (≥2 harnesses, ≥1 multi-round run with a `changes_requested` round),
  plus the current `tools/list` catalog byte breakdown from Step 1b. Docs /
  evidence only; no production code changes.
- **Approach:**
  - Run Step 1's `scripts/hub-report.py --state-dir <state> --run-id <id> --format json`
    (and `--format md`) over ≥3 qualifying completed runs on the operator host
    (reusing existing local post-M2 run state directories if ≥3 qualify,
    otherwise running one fresh dogfooding run with `HUB_CALL_ACCOUNTING=1` and
    bridge telemetry).
  - Run Step 1b's `dev/measure-tool-catalog.py --format json` and record the
    tool-definition sizes alongside the per-run tool-result totals.
  - Explicitly evaluate each `#22` lever against the thresholds in
    [Design](#22-levers-the-15-tool-surface-decision-and-the-per-run-target)
    and record which candidates trigger for Step 5 (and whether any harness
    `list_changed` probe is warranted).
- **Size:** Small (operator data collection + evidence PR).
- **Dependencies:** Step 1b (and Step 1 transitively). Can run in parallel with
  Steps 4 and 6a.
- **Suggested lane:** Lane 4 (operator host with local run histories).
- **Operator interaction:** Operator runs `hub-report.py` over local run state
  directories (or supplies the state paths) and confirms the baseline commit.
- **Tests:**
  ```sh
  uv run --locked pytest tests/test_doc_links.py tests/test_hub_report.py
  uv run --locked python -c "import json, glob; [json.load(open(p)) for p in glob.glob('docs/evidence/m6-baseline-*.json')]"
  ```

---

### Step 3 — `call_log` write-overhead benchmark and bounded retention (`#23`)

- **Scope:** Close [#23](https://github.com/RoboNater/robomate/issues/23):
  measure `CallAccounting.record` write overhead, optimize if above threshold,
  add bounded `call_log` retention (by terminal run count and age) enforced at
  startup and by `sweeper.py`, and add the `(workflow_id, started)` index.
  Apply the Step 3 §11 spec delta.
- **Approach:**
  - Claim a DB schema version on `#409` before writing the migration that adds
    `idx_call_log_workflow_started ON call_log(workflow_id, started)`.
  - Add `HUB_CALL_LOG_RETAIN_RUNS` (default 20) and `HUB_CALL_LOG_RETAIN_DAYS`
    (default 30) to `HubSettings` (`packages/common/src/agent_hub_common/config.py`),
    validating positive integers.
  - Add `prune_call_log(...)` in `packages/hub/src/agent_hub/accounting.py` (or
    `store.py`) that ranks terminal workflows (`done`, `abandoned`) by
    `workflow.rowid DESC` (`#209`), computes each terminal workflow's age from
    `MAX(call_log.finished)` (falling back to
    `COALESCE(workflow.delivery_verified_at, workflow.abandoned_at, workflow.created)`),
    deletes `call_log` rows for terminal workflows beyond `RETAIN_RUNS` or older
    than `RETAIN_DAYS` and `workflow_id IS NULL` rows older than `RETAIN_DAYS`,
    and **never** deletes rows of `active`, `paused`, `escalated`, or `queued`
    workflows. Call it at hub startup and on an hourly interval in `sweeper.py`
    using the hub's injected clock.
  - Add `dev/bench-call-accounting.py` measuring hub request latency
    (p50/p95/max) with `HUB_CALL_ACCOUNTING=0` vs. `1` at production heartbeat
    rates. If p95 added latency > 5 ms or any `SQLITE_BUSY` occurs, batch writes
    off the request path with flush on terminal transitions and shutdown;
    otherwise keep synchronous writes and record the measured overhead in the PR.
- **Size:** Medium.
- **Dependencies:** None (can start now, parallel with Step 1).
- **Suggested lane:** Lane 2 (medium model).
- **Operator interaction:** None.
- **Tests:**
  - Add tests in `tests/test_accounting.py`, `tests/test_database.py`,
    `tests/test_config.py`, and `tests/test_sweeper.py`: rows beyond
    `RETAIN_RUNS` (by `rowid`) and `RETAIN_DAYS` (by `MAX(call_log.finished)`
    and fallback timestamps) are pruned, live/queued workflow rows are never
    pruned, `GROUP BY actor` over the retained window is unchanged by pruning,
    migration preserves existing rows and creates the index, and `frozen_clock`
    advances trigger sweeper pruning.
  ```sh
  uv run --locked pytest tests/test_accounting.py tests/test_database.py tests/test_config.py tests/test_sweeper.py
  uv run --locked python dev/bench-call-accounting.py
  ```

---

### Step 4 — Paged-guide caching and conditional `get_role_guide` (`#22` part A)

- **Scope:** Eliminate the 4× HTTP re-download of the orchestrator guide during
  paged fetches and add conditional `get_role_guide` (`unchanged (<sha256>)` +
  `force=False`) so workers and Alice still verify guide freshness on every
  assignment without re-injecting unchanged 12–65 KB guide bodies into context.
  Update all instruction copies of the "fresh guide every assignment" rail.
  Apply the Step 4 §8 and §11 spec deltas.
- **Approach:**
  - In `packages/hub/src/agent_hub/guides.py` and `app.py`: emit an `ETag`
    header (quoted SHA-256 of the composed guide bytes) on `GET /guides/{role}.md`
    and honor `If-None-Match` with `304 Not Modified` (empty body, preserving
    `call_log` recording with `outcome="unchanged"`).
  - In `packages/worker_mcp/src/worker_mcp/client.py`, `guide_pages.py`, and
    `tools.py` (**Step 4 owns only `get_role_guide`'s signature/docstring in
    `tools.py`**):
    - For paged orchestrator fetches (`page=1..N`), fetch once for `page=1` (or
      when not yet cached for the current digest) and serve subsequent pages
      from the bridge's in-memory session copy while validating the digest.
    - For worker `get_role_guide(role, force: bool = False)`: send
      `If-None-Match: "<last_sha256>"` when `force=False` and the bridge has
      already delivered that role's guide in this session; on `304`, return
      `"unchanged (<sha256>): the copy you received earlier in this session still applies; call get_role_guide(role=<role>, force=True) if your context was compacted"`.
      On `200` (first fetch, edited guide, or `force=True`), update the session
      digest and return the full guide text.
  - Search the repository (per `AGENTS.md` "Changing things") for every copy of
    the "fetch a fresh role guide on every assignment" instruction — including
    `guides/worker.md` (protocol step 3), `guides/reviewer.md` (step 1),
    `guides/implementer.md`, `guides/rebase.md`, `guides/closeout.md`,
    `guides/orchestrator.md`, `skills/worker/SKILL.md`, and
    `skills/alice-orchestrator/SKILL.md` — and update each to state that an
    `unchanged (<sha256>)` response satisfies the fresh check and when to pass
    `force=True` (e.g. after compaction).
  - Verify before/after byte savings on Step 1b's deterministic multi-round
    replay (`dev/replay-m6-bytes.py`) and record the table in the PR.
- **Size:** Medium.
- **Dependencies:** Step 1b (does not need to wait for Step 2). Can run in
  parallel with Steps 2, 5, and 6a.
- **Suggested lane:** Lane 2 (medium model).
- **Operator interaction:** None.
- **Tests:**
  - Extend `tests/test_guides.py`, `tests/test_worker_client.py`,
    `tests/test_orchestrator_bridge.py`, and `tests/test_accounting.py`:
    - unchanged guide returns `304` and compact `unchanged (<hash>)` text;
    - editing a guide file on disk changes the `ETag` and delivers full text on
      the next `get_role_guide` call;
    - `force=True` returns full text even when unchanged;
    - orchestrator paging (`page=1..N`) makes 1 HTTP guide download, not N;
    - Step 1b replay shows ≥50% reduction in `get_role_guide` bytes.
  ```sh
  uv run --locked pytest tests/test_guides.py tests/test_worker_client.py tests/test_orchestrator_bridge.py tests/test_accounting.py
  uv run --locked python dev/replay-m6-bytes.py --format md
  ```

---

### Step 5 — Alice payload reductions, tool-catalog trim, §15 decision, and per-run target (`#22` part B)

- **Scope:** Close [#22](https://github.com/RoboNater/robomate/issues/22),
  settle the [§15 open decision](../mvp-spec.md#15-open-decisions) on tool
  surface, and publish the §11 post-lever per-role target. Trim verbose tool
  docstrings/schemas, and implement only those remaining Alice candidates
  (`get_state` compactness/delta, `wait_for_event` null-event shape) that
  cleared their Step 2 baseline thresholds. Apply the Step 5 §8, §11, and §15
  spec deltas.
- **Approach:**
  - **Tool docstrings & schemas** (`packages/common/src/agent_hub_common/orchestrator_tools.py`,
    and the remaining tools in `packages/worker_mcp/src/worker_mcp/tools.py`
    other than Step 4's `get_role_guide`): tighten redundant prose and
    issue-number commentary in tool descriptions while keeping every required
    parameter, return field, and constraint intact. Measure before/after with
    Step 1b's `dev/measure-tool-catalog.py --format json`.
  - **§15 tool surface:** Keep one static catalog (trimmed) and remove the §15
    open row, citing Step 2's baseline and the prompt-cache / client-compatibility
    rationale (only if Step 2 triggered the projection exception would this
    split into a dedicated `notifications/tools/list_changed` PR).
  - **`get_state` / `wait_for_event` (conditional on Step 2 thresholds):**
    - If `get_state` triggered (≥10% of Alice `content_bytes` or >30%
      `repeat_bytes`): add compact completed-task summaries by default (with
      `full: bool = False` for restart/reconciliation) and prove equivalence
      between full and compact reads in tests.
    - If `wait_for_event` triggered (≥5% of Alice `content_bytes` in
      `null_event`): shorten timeout payloads with a compatibility test for
      Alice's loop and acks.
    - Record any un-triggered candidate as explicitly deferred with its Step 2
      baseline share.
  - Run Step 1b's `dev/replay-m6-bytes.py` before and after, record the savings
    table in the PR, and record the **post-lever per-role target** (raw +
    per-task/round normalized bytes) in §11.
- **Size:** Medium.
- **Dependencies:** Step 2 (and Step 1b transitively).
- **Suggested lane:** Lane 2 (medium model).
- **Operator interaction:** None.
- **Tests:**
  - Note: `robomate install --check-catalog` is a compatibility check (not a
    byte measurement) and requires the PATH tool install to match the tested
    commit; use `dev/measure-tool-catalog.py` for byte counts.
  ```sh
  uv run --locked pytest tests/test_mcp.py tests/test_store.py tests/test_rpc.py tests/test_worker_client.py tests/test_install.py
  uv run --locked python dev/measure-tool-catalog.py --format json
  uv run --locked python dev/replay-m6-bytes.py --format md
  ```

---

### Step 6a — Scripted M6 rehearsal: queue, changes-requested, per-run report, and retention

- **Scope:** Add an in-process scripted rehearsal in
  `tests/test_m6_acceptance.py` (using `hub_store`, `frozen_clock`, `wait_until`,
  no subprocess hub, no live LLMs or network) that verifies the multi-run queue
  sequence, changes-requested round, per-run `hub-report.py` isolation, setup
  timing, and `#23` retention end to end.
- **Approach:**
  - Follow [`docs/development/testing-time-and-waits.md`](testing-time-and-waits.md)
    (`frozen_clock`, `wait_until`, `LIVENESS_S`).
  - Verify the exact queue sequence (`store.py:1278-1285`): submit Statement 1
    (queued), assert a second immediate submit is **refused**, let Alice call
    `start_workflow()` so Run 1 becomes `active`, then submit Statement 2
    (queued behind Run 1).
  - Drive Run 1 through a `changes_requested` round, address, re-review,
    closeout, and `done`; assert Run 2 activates automatically and finishes
    `done`.
  - Invoke `scripts/hub-report.py` (`build_report` / CLI with `--run-id`,
    `--setup-timing`, `--up-log <fixture stderr>`, `--compare-baseline
    <fixture>`) for both Run 1 and Run 2 and assert:
    - per-run `call_log` totals are isolated (Run 1 bytes ≠ Run 2 bytes);
    - `--setup-timing` reports valid segmented durations using `call_log`
      `await_assignment` `outcome='assignment'` cross-checked with telemetry;
    - retention pruning leaves retained runs' `GROUP BY actor` tallies intact
      and never prunes live/queued runs.
- **Size:** Medium.
- **Dependencies:** Steps 1 and 3 (can run in parallel with Steps 2, 4, 5).
- **Suggested lane:** Lane 2 (medium model).
- **Operator interaction:** None.
- **Tests:**
  ```sh
  uv run --locked pytest tests/test_m6_acceptance.py tests/test_hub_report.py tests/test_accounting.py
  ROBOMATE_TEST_DB_LATENCY_MS=250 uv run --locked pytest tests/test_m6_acceptance.py
  ```

---

### Step 6b — Scripted M6 rehearsal: component restarts across queued runs

- **Scope:** Extend `tests/test_m6_acceptance.py` (reusing `tests/test_resume.py`
  fixtures and following [`docs/development/testing-patterns.md`](testing-patterns.md)
  subprocess/liveness recipes so Linux and native Windows CI both pass cleanly)
  to rehearse a pytest-owned HTTP hub kill/restart during Run 1 and a worker
  takeover restart during Run 2, verifying zero duplicate tasks/actions and
  clean per-run `hub-report.py` restart-overhead breakout.
- **Approach:**
  - Reuse `tests/test_resume.py`'s isolated HTTP hub and bridge fixtures
    (following `testing-patterns.md` for process termination and output reading,
    and `testing-time-and-waits.md` for waits).
  - Kill and restart the HTTP hub mid-task during Run 1 (verifying bridge
    reconnect, session reload, and zero duplicate tasks), complete Run 1 so Run
    2 activates, then kill and re-join a worker with `takeover=true` during Run
    2 (verifying task reattach and completion).
  - Run `hub-report.py --run-id` on both runs and assert restart overhead
    (`join` + `get_role_guide` calls) is reported separately and per-run
    isolation holds across the restart.
- **Size:** Medium.
- **Dependencies:** Step 6a.
- **Suggested lane:** Lane 2 (medium model).
- **Operator interaction:** None.
- **Tests:**
  ```sh
  uv run --locked pytest tests/test_m6_acceptance.py tests/test_resume.py
  ROBOMATE_TEST_DB_LATENCY_MS=250 uv run --locked pytest tests/test_m6_acceptance.py
  ```

---

### Step 7 — Live M6 acceptance run: GitHub

- **Scope:** Execute the GitHub half of the §13 M6 done-when on a real GitHub
  repository (Linux-hosted) with mixed certified harnesses, two queued
  statements, a changes-requested round, a hub restart, segmented setup timing,
  and per-run bytes by role (raw, normalized, and restart overhead) reported
  against Step 2's baseline and Step 5's target. Publish
  `docs/evidence/m6-github-<run1-id>.md` and link it from §13.
- **Approach:**
  - Follow the prerequisites and procedure in
    [Acceptance (§13 M6 done-when)](#acceptance-13-m6-done-when), including exact
    certified versions with auto-update off and the `submit N1 → wait active →
    submit N2` queue sequence.
  - Capture `robomate up --agents alice,bob,charlie 2>up.log`, launch certified
    harnesses via `agent-launcher.py`, trigger one clean hub stop/restart
    mid-task, let both runs finish through closeout and `done` with no operator
    chat (3-statement attempt budget for a natural `changes_requested` round),
    and run `scripts/hub-report.py --run-id <id> --setup-timing --up-log up.log
    --compare-baseline docs/evidence/m6-baseline-<date>.json --format md` for
    both runs.
  - Record every attempt (including any failed attempt) per `poc-lessons`.
- **Size:** Small PR (evidence doc + §13 link); operator-driven run.
- **Dependencies:** Steps 4, 5, 6b, plus required harness tuples certified in
  `docs/harnesses.md` (`#662`/`#663`), M4 (`#454`), and `#263` → `#907` (and
  `#869` if using `start-run.py`).
- **Suggested lane:** Lane 4 (operator-driven live run).
- **Operator interaction:** Yes — operator starts the hub and certified
  harnesses, submits the two statements in sequence, executes the mid-run hub
  restart, and approves/commits the evidence PR.
- **Tests:** The live run itself, plus:
  ```sh
  uv run --locked pytest tests/test_doc_links.py
  uv run --locked ruff format --check .
  ```

---

### Step 8 — Live M6 acceptance run: GitLab (`gitlab-box.local`)

- **Scope:** Execute the GitLab half of the §13 M6 done-when on `#69`'s
  `robomate-glab-sandbox` (Linux-hosted) with a rotated mix of certified
  harnesses, two queued statements, a changes-requested round, a
  launcher-resumable agent kill/restart (`takeover=true` /
  `agent-launcher.py resume`), segmented setup timing, and per-run bytes by role
  (raw, normalized, and restart overhead) reported against Step 2's baseline and
  Step 5's target. Publish `docs/evidence/m6-gitlab-<run1-id>.md` and link it
  from §13.
- **Approach:**
  - Verify `#69` prerequisites (`gitlab-box.local` reachable, `runner01`
    online, sandbox settings at `#69` baseline, `glab` authenticated).
  - Use a rotated mix of certified harnesses with auto-update off, preferring
    Claude Code or Codex (automatic exact-ID capture) for the killed-agent seat
    (not AntiGravity); if OpenCode holds that seat, record the `opencode session
    list` lookup as an expected operator terminal step.
  - Capture `robomate up --agents alice,bob,charlie 2>up.log`, follow the
    `submit N1 → wait active → submit N2` sequence, kill the chosen agent
    mid-task and resume it without operator chat, let both MRs merge through
    closeout and `done` (3-statement attempt budget for a natural
    `changes_requested` round), and run `scripts/hub-report.py --run-id <id>
    --setup-timing --up-log up.log --compare-baseline
    docs/evidence/m6-baseline-<date>.json --format md` for both runs (noting the
    ~850-byte GitLab appendix delta).
  - Clean up sandbox branches/MRs per `#69` after recording evidence.
- **Size:** Small PR (evidence doc + §13 link); operator-driven run.
- **Dependencies:** Steps 4, 5, 6b, `#69` host/runner readiness, required
  harness tuples certified in `docs/harnesses.md` (`#662`/`#663`), M4 (`#454`),
  and `#263` → `#907`. Can run before or after Step 7.
- **Suggested lane:** Lane 4 (operator-driven live run on `gitlab-box.local`).
- **Operator interaction:** Yes — operator verifies `#69`, starts the hub and
  certified harnesses, submits the two statements in sequence, executes the
  mid-run agent kill/resume, and approves/commits the evidence PR.
- **Tests:** The live run itself, plus:
  ```sh
  uv run --locked pytest tests/test_doc_links.py
  uv run --locked ruff format --check .
  ```

## Risks

| Risk | Mitigation |
|---|---|
| Second `robomate submit` fails because Statement 1 is still `queued` (`store.py:1278-1282`) | Acceptance procedure and Step 6a explicitly enforce `submit N1 → poll status until Run 1 active → submit N2`, and any 3rd CR-attempt statement only after Run 2 activates. |
| Interactive workers run without `HUB_TELEMETRY_LOG`, leaving zero MCP-side bytes in `hub-report.py` | Baseline (Step 2) and acceptance runs (Steps 7–8) use `agent-launcher.py` (which sets `HUB_TELEMETRY_LOG`); `hub-report.py` labels `call_log` vs. `telemetry` sources explicitly so missing telemetry is never confused with zero bytes. |
| Harness auto-updates drift a certified tuple before Steps 7–8 | Pin/verify exact certified versions and modes with auto-update disabled; record `robomate install --list` and native version outputs before starting. |
| AntiGravity cannot be auto-resumed by the launcher (§9.4); OpenCode requires an operator-supplied session ID | Step 8 prefers Claude Code or Codex for the killed-agent seat when certified; if OpenCode holds it, record the `opencode session list` terminal lookup in the evidence. |
| Two queued statements on one hub fail to produce a natural `changes_requested` round without operator chat | Pick task shapes that drew natural findings in M5/M2 runs; cap at a 3-statement attempt budget per forge (queuing a 3rd only after Run 2 activates) before operator decision; record every attempt per `poc-lessons`. |
| `agent-launcher.py` is per-workflow (§9.4), so a launcher-supervised worker exits after Run 1 `done` even though the hub keeps workers joined for Run 2 | Document the exact Run 1 → Run 2 handoff in Steps 7–8: start fresh launchers for Run 2 (matching §9.4) or use long-lived CLI sessions that remain on `await_assignment`; do not treat expected per-workflow launcher exit as a failure. |
| `start-run.py` stops waiting after a hub restart (`#869`) | Either land `#869` before Step 7 or drive Step 7 with `robomate up` + `agent-launcher.py` directly. |
| Conditional `get_role_guide` weakens the fresh-guide rail after context compaction | Bridge always contacts the hub (`If-None-Match`), so any guide edit returns `200` + full text immediately; `304` returns an explicit pointer to `get_role_guide(role, force=True)`, and Step 4 updates every guide and skill copy of the rule. |
| `call_log` retention prunes rows still needed for a live or just-finished run, or wall clock steps backwards (`#209`) | Hard invariant: never prune `active`, `paused`, `escalated`, or `queued` workflows; rank terminal runs by `workflow.rowid DESC` and compute age from `MAX(call_log.finished)` with timestamp fallback. |
| GitLab `#69` runner offline, image pull failure, or `concurrent = 1` pipeline queueing during Step 8 | Pre-check `runner01` and `glab api version` before starting; avoid parallel pipelines; classify environment CI failures separately in the evidence per `poc-lessons`. |
| Shared `RoboNater` account cannot submit native GitHub/GitLab approvals | Typed hub `ReviewerResult` remains authoritative (PoC #37); target projects must not require native forge approvals. |
| Certified harness hits provider rate limit or usage cap mid-acceptance | `#263` → `#907` (`robomate agent replace`) lands before acceptance, or switch to another certified tuple in `docs/harnesses.md` and record the attempt. |

## Roadmap bookkeeping

After this PR merges, triage updates [roadmap #2](https://github.com/RoboNater/robomate/issues/2)
(section M6) and opens one short issue per step with milestone **M6 Token
budget + MVP acceptance** and label `track-2-mvp`:

- Link this plan (`docs/development/implementation-plan-mvp-m6.md`, `#912`) in
  #2's M6 section.
- Open step issues for Steps 1, 1b, 2, 4, 5, 6a, 6b, 7, 8 (pointing to each
  step's heading and naming its dependencies).
- **Existing open issues:**
  - `#23` becomes **Step 3** (no duplicate issue; add a pointer comment to
    `#step-3--call_log-write-overhead-benchmark-and-bounded-retention-23`).
  - `#22` stays the parent/tracker for **Steps 4 and 5** (closed when Step 5
    merges, with Step 4 referencing `Part of #22` and Step 5 `Closes #22`).
- **MVP prerequisites without an M6 milestone:** triage attaches `#907`, `#263`,
  `#880` (and `#869` if `start-run.py` is used for Step 7) to M6 as tracked
  prerequisites in `#2`, and notes the owner's keep-or-remove decision for `#802`
  item 4 before MVP close. M6 acceptance is Linux-hosted; native Windows remains
  covered by the `windows` CI job and the per-platform rows in
  `docs/harnesses.md`.
- **Lanes:** Steps 1 and 3 start immediately on Lane 2; Step 1b follows Step 1
  on Lane 2; Steps 2 (Lane 4) and 4 (Lane 2) run in parallel after Step 1b;
  Step 6a (Lane 2) follows Steps 1 and 3 (in parallel with Steps 1b, 2, 4, and
  5); Step 5 follows Step 2 on Lane 2; Step 6b follows Step 6a on Lane 2; Steps
  7 and 8 follow Steps 4, 5, 6b + certified tuples / `#663`, `#454`, and
  `#263` → `#907` on Lane 4.
- **Reservations (`#409`):** None in this PR. Only Step 3 is expected to claim
  a DB schema version on `#409` at pickup.
