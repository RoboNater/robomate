# Issue triage proposal — 2026-12-31

## Snapshot and batch

Phase 1 proposal based on the **2026-12-31 13:37:30 UTC** inventory and
`origin/main` at `554d7abe6ef80ab70adda44364361a5e9195c94b`. The
`--since 2026-12-21` window covers recent activity. The untriaged backlog
was sorted by creation time, oldest first, including arrivals before the
window. No shared counter is used.

| Inventory measure | Count |
| --- | ---: |
| Open issues (127 non-tracking, 6 tracking) | 133 |
| Untriaged open issues | 27 |
| Missing a track / carrying `need-to-triage` (overlapping) | 24 / 8 |
| Multiple tracks / unknown tracks | 0 / 0 |
| Open issues updated since the cutoff | 59 |
| Issues closed since the cutoff | 36 |
| Open PRs / PRs merged since the cutoff | 4 / 37 |

The inventory reported no truncation. `check-labels` exited 1 as expected.
The union of its missing-track and `need-to-triage` offenders matched all 27
untriaged issues.

- **Selected (15)** — #1082, #1086, #1089, #1091, #1098, #1099, #1107,
  #1108, #1113, #1118, #1125, #1138, #1139, #1140, #1141.
- **Deferred to the next run (12)** — #1142, #1143, #1153, #1154, #1156,
  #1157, #1171, #1172, #1173, #1175, #1176, #1177.

## Triaged issues and drafted comments

Add the track in each heading and any auxiliary labels stated there. Remove
`need-to-triage` from #1086, #1107 and #1108 once the owner approves the proposed
dispositions. Existing labels are retained unless a row specifies a change. No
batch issue absorbs another issue in full. Combined evidence sessions below
keep each issue's acceptance separate.

### #1082 — GitLab branch evidence · `track-1-runs`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 1, Lane 3, strong (tier 3) model with a large-model reviewer.**
> The post-run prompt in `scripts/agent-launcher.py` already has separate
> GitHub and GitLab branch reads, while the forge CLI exposes only
> `auth-check`. Settle the supported read-only design first, retain
> “unverified” for denied or inconclusive reads, and keep the implementation and
> fixture tests unattended. Serialize launcher permission changes with #1100.
> #1093 covers the closeout guides separately. Any live self-hosted GitLab
> check belongs with the operator on Lane 4, potentially alongside #1035
> once a design is approved.

### #1086 — Git object formats · `track-5-other`, add `post-mvp`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 5, outside the active lanes until after MVP acceptance; use
> Lane 3, strong (tier 3) model with a large-model reviewer at pickup.**
> `agent_hub_common/constants.py` and the result validators in `models.py`,
> as well as both forge gates, pin Git commit IDs to 40 hex characters.
> Keep the work to a compatibility report, local Git and validator probes,
> and verified source research. Mark unavailable forge or platform evidence
> explicitly and leave any real-forge experiment for separate operator approval.
> Identify any compatibility implications for schema or wire formats in the
> report; no #409 claim for this investigation.

### #1089 — Detached harness tools · `track-1-runs`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 1, Lane 3, strong (tier 3) model with a large-model reviewer.**
> `internal/launcher_common.py` has the Linux headless subreaper from #938;
> `internal/launcher_terminal.py` still finishes the interactive process group
> and the descendants it tracked. Cover Linux interactive cleanup, orphan
> reaping and exit evidence with owned fake processes. Sequence behind #1160
> on Lane 2 for the shared launcher code. Investigate macOS support in the
> design; move any native macOS proof to a dedicated operator-owned Lane 4
> check before claiming a macOS fix.

### #1091 — Validation and published PR bodies · `track-1-runs`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 1, Lane 3, strong (tier 3) model with a large-model reviewer
> after the owner settles the wording.** AGENTS.md and the implementer guide
> leave the scope of “shared” open to interpretation; AGENTS.md already gives
> a status-preserving way to shorten check output. Propose explicit coverage
> of a published PR body, including the author's own, and of targeted checks.
> Keep guide tests unattended and sequence shared guide edits with #1093,
> #1102 and #1107. #1157 owns the later live observations. Use that issue for
> evidence after the fix.

### #1098 — Orchestrator telemetry sessions · `track-1-runs`, retain `investigation-needed`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 1, Lane 3, strong (tier 3) model with a large-model reviewer.**
> `WorkerBridge` instantiates an `OrchestratorBridge` with its own
> `TelemetryLog`; the latter writes `workflow_done` with a hub ID when one is
> available. That establishes two loggers in the bridge process. The observed
> row attribution and its consumer impact still need a fixture-based trace
> through `scripts/hub-report.py` and launcher resume detection. Keep the
> current investigation hold and avoid requiring a live OpenCode run.
> Coordinate any eventual report reader change with contributor PR #908.

### #1099 — Windows ACL repair documentation · `track-1-runs`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 1, Lane 1, small (tier 1) model with a large-model reviewer.**
> The repair in `docs/development/agent-recovery.md` lacks a layout check,
> and `agent_hub_common/discovery.py` shows the legacy bearer token lives in
> the state directory. Qualify the existing paragraph as modern-layout only
> and describe how to recognize the separate state and token directories.
> Validate with `uv run --locked pytest tests/test_doc_links.py`; the
> optional native repair check already lives in operator issue #1092.

### #1107 — Final closeout acknowledgment stall · `track-1-runs`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 1, Lane 3, strong (tier 3) model with a large-model reviewer.**
> `guides/orchestrator.md` already specifies a zero-timeout final ack in the
> durable loop, away from the closeout completion step. Put the rule where
> the agent handles worker closeout completion, pin the served guidance,
> and exercise the final worker-closeout event with an unattended fixture.
> Sequence guide edits after #1093 and #1102 and before #1091. Coordinate
> overlapping orchestrator guide edits with #1036 and #1075. Bring any
> proposed tool contract or event semantics change back to the owner.

### #1108 — Denise approval prompts · `track-3-operator`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 3, Lane 3, strong (tier 3) model with a large-model reviewer
> after the owner decides the permission policy.** `launch_doctor` in
> `scripts/agent-launcher.py` supplies Claude Code's default permission mode
> and explicit directory grants. Start with a bounded read-only design and
> preserve explicit consent for interventions. Use launcher argument and
> grant fixtures for unattended acceptance. Coordinate with #1164 and #1100;
> #1161 covers the generated doctor command separately. Any interactive
> prompt-count check is operator work on Lane 4.

### #1113 — Windows test registry isolation · `track-4-dev-speed`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 4, Lane 2, medium (tier 2) model with a large-model reviewer.**
> All three named tests in `tests/test_discovery.py` pass explicit
> XDG-only mappings; the mismatched-health test calls the real registry
> writer. Audit other explicit mappings, use temporary roots for both
> platforms, and prove containment with a fixture and the native Windows
> changed-test job. Lane 2 work stays unattended and uses isolated test
> directories for the regression.

### #1118 — Older GitHub CLI log fetch · `track-4-dev-speed`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 4, Lane 1, small (tier 1) model with a large-model reviewer.**
> Both recipes in `docs/development/ci-windows-step-logs.md` require
> `--allow-escape-sequences`. Document a retry only on an unknown-flag
> error, and keep the refusal-text check for newer clients. Run
> `uv run --locked pytest tests/test_runtime_content.py tests/test_guides.py`
> and check the two CLI responses with local fixtures or both available
> versions; record unavailable old-client evidence. #1038 owns the existing
> Windows CI recipe check and should pick up the updated recipe.

### #1125 — Devin CLI wait cap · `track-1-runs`, add `operator-run`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 1, Lane 4, operator-run.** `_DEVIN_CLI` in `waits.py`
> still uses the 100 s fallback; the longer samples in the M3 evidence
> are single Linux observations. Keep the current cap pending an owner
> choice and repeated certification evidence, with native Windows measured
> separately before any Windows increase. A resulting profile change can
> use unattended wait and certifier tests; schedule it separately and
> serialize certifier test edits with #1141.

### #1138 — Cline idle waits · `track-1-runs`, retain `operator-run`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 1, Lane 4, operator-run.** The Cline 4.1.30 evidence
> records the fifth identical call ending the turn before task three.
> Use a disposable native Windows IDE worktree and measure whether a
> supported wait configuration accepts the next assignment unassisted.
> Share the host session with #1140 where convenient and record distinct
> results. The outcome informs Cline certification; #1139 can use
> fixtures without waiting for this probe.

### #1139 — Bridge heartbeat and active worker turn · `track-1-runs`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 1, Lane 3, strong (tier 3) model with a large-model reviewer.**
> The Cline evidence shows bridge heartbeats continued after the turn ended;
> the hub store tracks worker heartbeat and hold state. Determine what can
> be proven across harnesses and what status should say when only the bridge
> is observable. Add an unattended stopped-turn case and a healthy long-task
> control. #1138 supplies optional live context; this work gates neither the
> Cline probes nor MVP acceptance. Review overlap with #1010's interactive
> ended-turn investigation.

### #1140 — Portable Cline workspace identity · `track-3-operator`, retain `operator-run`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 3, Lane 4, operator-run.** The Cline evidence used an
> explicit entry `cwd` for the attempt. The ordinary portable join was
> never tried. Record the identities or refusal from two different opened
> IDE worktrees. Pair the host session with #1138 and use the results to
> scope any onboarding or bridge fix separately with an unattended
> workspace-switch regression.

### #1141 — Certifier scratch cleanup result · `track-3-operator`

> Implementation agent bob on behalf of RoboNater
>
> **Triage: Track 3, Lane 2, medium (tier 2) model with a large-model reviewer.**
> Devin Desktop evidence records successful endurance checks followed by a
> cleanup failure; `certify.py` also emits OS details via
> `platform.platform()` without a separate architecture field. Pin the
> distinction between an endurance result and cleanup status, keep the
> recovery information, and add the host architecture. Simulate both a held
> scratch directory and an actual endurance failure in certifier tests.
> Keep any real Desktop retest with the operator on Lane 4 and sequence
> certifier test edits with #1125.

## Schedule, closed-issue, and PR updates

### Closed entries in active lanes

The live `check-roadmap` baseline exited 1 and reported **39 closed entries**,
with zero duplicates. The proposed replacement drops all 39, including Step
1, 1b, 3 and 4 closures that predate the reporting window.

| Lane | Closed issues to remove from the dispatch order |
| --- | --- |
| 1 (6) | #1053, #1039, #927, #950, #1051, #960 |
| 2 (21) | #1055, #23, #1056, #1058, #1060, #1061, #945, #1024, #1065, #949, #936, #1034, #1041, #1043, #1037, #1067, #1068, #1069, #924, #1025, #1048 |
| 3 (6) | #937, #1066, #1042, #1064, #1014, #938 |
| 4 (6) | #663, #235, #1057, #1032, #946, #664 |

The proposal also removes closed #809 from Track 3's post-MVP list and keeps
the open follow-ups from #1014 and #1034. The M6 plan predates the window and
the remaining step issues already exist. The triage procedure and helper
merged through [PR #1179](https://github.com/RoboNater/robomate/pull/1179)
for #1178.

### MVP dispatch

- **#454 (Lane 4) is ready.** M3 Step 9 and its Devin live follow-up
  completed. Run M4 acceptance first among operator jobs; it holds #1062
  and #1063. #465 still has a separate owner decision and gates neither
  M4 nor M6.
- **#1059 (Lane 2) is ready in parallel.** The
  [M6 baseline](../evidence/m6-baseline-20261223.md) supports proceeding
  with the static catalog and evaluating the `get_state` reduction (the
  content threshold is met in three of four runs). Null-event content
  peaks at 0.03%, below the 5% gate. The baseline records that keeping
  the static catalog needs no live `list_changed` probe. Finish the
  remaining acceptance for parent #22 in #1059's PR.
- **#1062 and #1063 (Lane 4)** can run in either order once #454 and #1059
  finish. Both are Linux-hosted. Confirm #69 host and runner readiness
  for #1063; pair #1035 with that session if practical. The earlier
  Step 4 and Step 6b waits are satisfied.

### Brief schedule notes for already-triaged issues

Each row is an exact draft with the shared first line
`Implementation agent bob on behalf of RoboNater`, followed by a blank line
and the text shown. These are limited to updated issues missing from the
roadmap or with a closed blocker.

| Issue | Draft schedule update |
| --- | --- |
| #465 | **Schedule update (2026-12-31):** M3 Step 9 evidence is in. Keep this outside the lanes and open for the owner's AntiGravity and Devin `ask` decision. It holds no acceptance run. |
| #1092 | **Schedule update (2026-12-31):** Lane 4, native Windows. Pair the live launcher-log and Codex read checks on one hub. Issue #1099 supplies the wording for the optional modern-layout repair. |
| #1093 | **Schedule update (2026-12-31):** Lane 1. Carry the existing three-way branch evidence rule into the served guides before #1102 and #1107 edit shared guide text. |
| #1095 | **Schedule update (2026-12-31):** Lane 2, Windows CI evidence. Keep the stdio accounting wait separate from #1096's replay latency issue. |
| #1096 | **Schedule update (2026-12-31):** Lane 2. Include the Step 6b child-hub test path identified in the thread when checking the replay latency gap. Coordinate with deferred #1142 if both edits reach the replay fixtures. |
| #1097 | **Schedule update (2026-12-31):** Lane 4. Baseline evidence covers checks 2 and 3. The operator still needs check 1 on a retained run or an owner-approved equivalent. |
| #1100 | **Schedule update (2026-12-31):** Lane 3 after #1082's design pass. Coordinate launcher permission changes with #1082 and #1108; observe live denial counts on ordinary post-run reviews. |
| #1101 | **Schedule update (2026-12-31):** Lane 4 for a live status/telemetry comparison including fallback and degraded joins. No gate on another issue. |
| #1102 | **Schedule update (2026-12-31):** Lane 1 after #1093 for the served closeout guidance and tests. Coordinate with deferred #1175 on the later structured-claims work. |
| #1114 | **Schedule update (2026-12-31):** Lane 3 for worktree identity and merge-gate review. Keep the live scenario reproducible with isolated fixtures and separately decide the worktree config and gate scope. |
| #1151 | **Schedule update (2026-12-31):** Lane 2. Schedule the CLI list filters after the higher-priority run reliability work. |
| #1158 | **Schedule update (2026-12-31):** Lane 3 after #1044 (Lane 2). Keep completed-task refusal on #1044 and assign launcher discovery/effort to #1158 only. Settle the local relaunch contract before changing defaults. |
| #1159 | **Schedule update (2026-12-31):** Outside the automated lanes while contributor PR #1162 is under review. Revisit pickup if the owner decides to take over the fix. |
| #1160 | **Schedule update (2026-12-31):** Lane 2 near the front. Sequence shared launcher code before #1089 and coordinate the operator messages with #1158. |
| #1161 | **Schedule update (2026-12-31):** Lane 2. Generate the Denise launch script using the existing command; serialize with #1108 if it changes that command. |
| #1164 | **Schedule update (2026-12-31):** Lane 3 with the existing investigation hold. Settle operator authority and evidence boundaries with #1108 before authorizing implementation. |
| #1165 | **Schedule update (2026-12-31):** Lane 4, add `operator-run` for native Windows Codex sandbox reproduction and final proof. A bounded test-harness change can be dispatched separately once it reproduces. Coordinate live ACL evidence with #1092. |
| #1166 | **Schedule update (2026-12-31):** Lane 2. Read the job log to confirm the reported PowerShell timeout, then use Windows CI for the test fix. |
| #1167 | **Schedule update (2026-12-31):** Lane 3 for unattended reproduction under parallelism and DB latency. Keep the launcher and disappearance failures distinct unless evidence identifies a shared cause. |
| #1168 | **Schedule update (2026-12-31):** Lane 2. Pin the false-positive examples and keep the actual wait warning before moving to the broader closeout stall issue #1107. |

### Open PRs inspected

| PR | Snapshot and proposed disposition |
| --- | --- |
| [#908](https://github.com/RoboNater/robomate/pull/908) | Open. The description now names the agreed #911 increment, but the changed-file list still contains the earlier accounting/RPC/database and installer/CI changes and lacks the proposed `hub-report.py` patch. GitHub reports mergeable with green checks on that branch. Keep contributor ownership and ask for a scoped branch from current main, since M6 Step 1 already changed the report. |
| [#1020](https://github.com/RoboNater/robomate/pull/1020) | Open, with no checks in the current rollup. The branch includes planning plus older accounting changes. The owner requested a linked planning issue and asked who should own planning. Keep on hold per the work file. |
| [#1079](https://github.com/RoboNater/robomate/pull/1079) | Open with failures in all four required checks. The broad change combines accounting, watchdogs, token-pool switching and benchmark scoring. It overlaps #911/#908, M6 and Track 6. Choose a contributor disposition in the Owner Decisions table. |
| [#1162](https://github.com/RoboNater/robomate/pull/1162) | Open, changes requested, with all four required checks green. The [finding association](https://github.com/RoboNater/robomate/pull/1162#discussion_r5093956456) and [affirmative disposition](https://github.com/RoboNater/robomate/pull/1162#discussion_r5093956466) findings remain the blockers. |

## Proposed #2 roadmap diff

Replace the exact old block from `## Tracks and lanes` through the final
M6 row with the new block. The two blocks include the intervening headings
because the planner takes one unique replacement. The Reservations paragraph
is identical in both. Save the fenced contents as UTF-8 with LF line endings
and **omit the final newline** in both files, matching the live issue's EOF.

```sh
uv run --locked python dev/edit-shared-body.py plan \
    --repo RoboNater/robomate --number 2 --old-file old.md --new-file new.md \
    --max-changed-lines 45
uv run --locked python dev/issue-triage.py check-roadmap --body-file <plan-dir>/body.md
```

`plan` accepted the unique replacement with **45 changed lines**, producing
a **9,216-character** candidate. The candidate `check-roadmap` exited **0**,
with **13 / 30 / 16 / 16** active items in Lanes 1–4 respectively and zero
closed or duplicate lane entries. This run used the read-only planner.

<details>
<summary>Exact old block (old.md)</summary>

````markdown
## Tracks and lanes
Every open issue except the tracking issues (#2, #3, #4, #69, #409, and #800, the live-run validation pilot) carries one track label, and [`operator-run`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Aoperator-run) marks those the operator runs or drives. One issue per PR. The owner chooses each run after consulting triage.
- **Track 1: runs complete correctly** ([`track-1-runs`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-1-runs)): Lane 1: #1053 (worker prompts say without timeout_s), #960 (closeout text re-reads CR state + accepted-fields schema), #1070 (suppress rebase advice for merged CRs) and #1036 (#887 guides and AGENTS.md follow-up). Lane 2: #949 (bridge verifies implementer SHAs/pushed state), #936 (forbid dangerouslyDisableSandbox in worker/orchestrator grants; owner decided 2026-12-20), #1034 (audit robomate forget overlap; live probe on #1035), #1041 (ADDRESS assignments must not ask for CI waits), #1043 (escalate fast-exit resume loops), #1037 (verify closeout forge-state claims live and flag contradictions), #1067 (review rounds and finding dispositions in run reports), #1068 (stop bridge heartbeats after terminal release), #924 (active stall notice: default stall_after_min + 10 and orchestrator stalls; owner decided 2026-12-20), #689 (option 1), #684 (PowerShell mutation/zip recipe in regression-check.md; Windows CI verified), #300, #1075 (nits batch: role guidance and evidence handoffs), #1046 (partial-scope done notice) and #981 (GitLab external-tracker closes_issues). Lane 3: #937 (hub idle-orchestrator nudge across 4 stall cases; first on Lane 3), #938 (POSIX self-exit leaves setsid descendants), #1010 (interactive Claude Code worker ends turn: keep optional, investigate Stop hook; owner decided 2026-12-20) and #851 (WinError 64 on Proactor accept; recurred in PR #987, `investigation-needed`). Lane 4: #1035 (live Claude Code forge/excludedCommands check on gitlab-box; also runs #1034's probe), #946 (bridge mismatch manifest check) and #664 (Linux/Windows 4/4 pass; only Devin rides with #663). Held aside: #286. Post-MVP: #939 (adjective-noun format chosen 2026-12-20; parked until past-run assessment), #730 and #797. Unscheduled: #202, #203 (#19). #99 stays open.
- **Track 2: MVP** ([`track-2-mvp`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-2-mvp)): M2 is complete (#249 closed 2026-12-06). M3 Step 8 (#662) closed 2026-12-18 (PR #1030), unblocking M3 Step 9 (#663), now the MVP critical path on Lane 4 (takes #235; holds #454, #465, #1062, #1063). M6 plan (#912 / PR #917) merged; step issues #1055-#1063 are open (#23 is Step 3; #22 stays parent for Steps 4-5). Lane 2: #1055 (M6 Step 1, first), #23 (M6 Step 3, parallel with #1055; claims #409 DB migration at pickup), #1056 (Step 1b, after #1055), #1058 (Step 4, after #1056), #1060 (Step 6a, after #1055 and #23), #1061 (Step 6b, after #1060) and #1059 (Step 5, after #1057; closes #22). Lane 4: #663 (first), #235 (feeds #663), #454 (M4 Step 8, after #663), #1057 (M6 Step 2 baseline, after #1056; holds #1059), #1062 (M6 Step 7 GitHub) and #1063 (M6 Step 8 GitLab). #465 closes with #663's evidence.
- **Track 3: easier to run** ([`track-3-operator`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-3-operator)): logs, post-run reports and status first (owner, 2026-12-04). #802 is the post-run review parent: owner decided (2026-12-20) to keep it in the MVP; Step 4 (#1065, Lane 2) adds it to `docs/mvp-spec.md` and documents session persistence/cleanup and reused-hub manual retry, with #945, #1024, #1042 and #1064 tracked alongside. Lane 1: #927 (bridge telemetry role/page on get_role_guide), #944 (POSIX descendant cleanup counts) and #1074 (nits batch: stale commands/refs/docs). Lane 2: #945 (replace bare git ls-remote in post-run reviews; 22+ runs hit SSH denial), #1024 (post-run bounded wait for launcher locks; holds #1025), #1065 (#802 Step 4: MVP spec + session persistence/cleanup + reused-hub retry), #1069 (OpenCode nonzero launcher exit after release), #1025 (editable launch scripts, after #1024), #1045 (share/pin Codex sandbox flags), #1044 (agent replace refuses completed tasks by default), #941 (install --check-catalog false stale from editable checkout), #1007 (certify pre-flight check for ~/.codex/AGENTS.md) and #745 (option a). Lane 3: #1066 (archive completed runs via scripts/archive-run.py + design doc; PR #976 is draft PoC), #1042 (missing native Windows logs/<agent>.log and occasional telemetry), #1064 (native Windows Codex post-run Access Denied on run evidence), #1014 (doctor shared OpenCode 2.x login and agy auth preflight; holds #1015) and #1047 (prevent reuse of archived denise/tmp) and #1072 (preserve historical agent profiles in reopened reports/manifests). Lane 4: #783 (OpenCode doctor checks 1-2; unblocked since #881 merged), #1015 (doctor shared credentials live checks, after #1014) and #1032 (non-blocking Linux jq ride-along; record in #800 and close on pass). Contributor-owned, out of lanes: #911 (model usage in hub-report.py; owner agreed 2026-12-20 to rescope PR #908). #809, #842, #524 and #529 are post-MVP. #298, #194, #185 and #186 are unscheduled.
- **Track 4: faster development** ([`track-4-dev-speed`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-4-dev-speed)): `test`, `windows`, `probe` and `probe-100` are all required. Lane 1: #1039 (dev/validate.py agent_dir_mode and refuse empty selection), #950 (AST test for stdin on package subprocess calls), #1051 (resolve gh/glab via shutil.which + hygiene test), #1040 (restore 2 whole-guide prohibitions in test_guides.py), #1073 (nits batch: test fixture isolation/LF/Uvicorn), #943 (restore Windows CI coverage for lane_tmp_root test), #1028 (mark dependency-license-facts.json linguist-generated) and #1038 (verify ci-windows-step-logs.md PowerShell snippet on Windows CI; aggregate pass count confirmed 2026-12-20). Lane 2: #1050 (privacy-scrub check for docs/evidence/ and PR bodies), #1048 (native Windows certifier timeout flake), #1071 (keep fast CI step focused on PR changed tests), #751 (Windows start-run smoke harness.jsonl flake; recurred in PR #986), #992 (Windows symlink-privilege test failures), #733 (short literal hang guards and elapsed < N sweep), #757 (derive path sets from tree; holds #899), #899 (live text names existing paths; after #757, #853 merged), #774 (needs a sandboxed Claude Code implementer on Linux) and #506 last. Post-MVP: #921 (adopt environment inheritance step 1 after MVP; owner 2026-12-20) and #700. #576 is `investigation-needed`. #895 is on `hold`.
- **Track 5: everything else** ([`track-5-other`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-5-other)): picked up when a run is already changing the same code. #176 goes with recovery work. #389 is the owner's call (triage recommends post-MVP). #304, #404, #501 and #596 are post-MVP (#501 confirmed post-MVP by the owner, 2026-12-09). #698, #336, #303 and #80 are unscheduled. Lane 4: #359, #631 and #346 (remaining OpenCode/Devin rows ride along with #663). Evidence runs ([`evidence-run`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Aevidence-run)) ride along and close after 3-5 ordinary runs: #182, #205, #346 (gates nothing), #358 and #631. #800 (live-run validation pilot) collects evidence during post-run reviews; it gates nothing.
- **Track 6: rbm-bench** ([`track-6-rbm-bench`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-6-rbm-bench)): #337, #338, #538 (post-MVP). Not scheduled.
- **Lanes** (since 2026-11-13; triage comments before then name the old Lanes A-D): lanes go by model tier, not by track or host. Lanes 1-3 run unattended on Linux or WSL, each with a large-model reviewer: Lane 1 small model (tier 1, fully specified), Lane 2 medium model (tier 2), Lane 3 large model (tier 3, judgment/investigation/design). Lane 4 takes native Windows, operator-driven runs and special host setup. Triage removes operator steps from Lane 1-3 issues where it can, most recently on 2026-12-19 (#1034's live Claude Code probe moved to #1035 on Lane 4; #684 and #1038 verify PowerShell snippets via `windows` CI tests; #992, #1039, #1048, #1051, #1064 and #1066 rely on `windows` CI). Near-term order (owner, 2026-12-19): finish the MVP as quickly as possible (M6 steps on Lane 2, M3 #663 -> M4 #454 -> M6 acceptance on Lane 4), with Lane 1 and Lane 2 items that unblock or stop run stalls/noise alongside, then the rest of Lane 3 and Lane 4. Until rbm-bench ranks candidate agents, opencode, Antigravity and the weaker Codex and Claude variants are used cautiously. [`investigation-needed`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Ainvestigation-needed) marks issues the owner is still analyzing; they keep their lane place but don't start until the label is removed. Waits across lanes: #1057 (4) after #1056 (2); #1059 (2) after #1057 (4); #1062 and #1063 (4) after #1058, #1059, #1061 (2) and #663, #454 (4); #454 (4) after #663 (4); #1015 (4) after #1014 (3). Order on 1: #1053; #1039; #927; #950; #1051; #960; #1070; #1036; #1040; #1073; #943; #944; #1074; #1028; #1038. On 2: #1055; #23; #1056; #1058; #1060; #1061; #1059; #945; #1024; #1065; #949; #936; #1034; #1041; #1043; #1037; #1067; #1068; #1069; #924; #1025; #1050; #1048; #1071; #751; #992; #1045; #1044; #941; #1007; #745; #733; #757; #899; #774; #689; #684; #300; #1075; #1046; #981; #506. On 3: #937; #1066; #1042; #1064; #1014; #938; #1047; #1072; #1010; #851. On 4, the items that hold other work first: #663 (holds #454, #465, #1062, #1063; takes #235); #235 (feeds #663); #454 (holds #1062, #1063); #1057 (holds #1059, #1062, #1063); #1062; #1063; #783; #1035; #1015; #1032; #946; #664; #359; #631; #346. Out of the lanes: #22, #286, #465, #576, #802, #895, #911.
## Reservations
Shared counters (DB schema version, wire `hub.schema_version`) are reserved in #409, now the source of truth after #408 / PR #410. Reserve a value there before code uses it; only counter-using runs close out their claims. Triage maintains this roadmap.

## M2 Join, worktrees, work intake
Plan: [docs/development/implementation-plan-mvp-m2.md](https://github.com/RoboNater/robomate/blob/main/docs/development/implementation-plan-mvp-m2.md). Complete: Step 12's acceptance (#249) closed on 2026-12-06 (PR #836).

## M7 Denise: interactive doctor agent
Plan: [docs/development/implementation-plan-mvp-m7-denise.md](https://github.com/RoboNater/robomate/blob/main/docs/development/implementation-plan-mvp-m7-denise.md). All four steps are done; acceptance is recorded in [docs/evidence/m7-20261127.md](https://github.com/RoboNater/robomate/blob/main/docs/evidence/m7-20261127.md) (#254, PR #739).
- Follow-ups from the acceptance, none holding the MVP: #745 and #1014 (unattended), #783 and #1015 (operator-run).

## M3 Harness breadth
Plan: [docs/development/implementation-plan-mvp-m3.md](https://github.com/RoboNater/robomate/blob/main/docs/development/implementation-plan-mvp-m3.md) (#505, PR #627). Steps 1 to 8 have merged (Step 8, #662, closed 2026-12-18 in PR #1030 alongside #11 and #232). Step 9 is now unblocked and first on Lane 4.
- [ ] #663 M3 Step 9 — Record conditional harness attempts and the real non-Claude run (unblocked; takes #235; holds #454, #465, #1062, #1063)
- [ ] #235 Live-validate the Devin CLI harness prototype (follow-up to #224; feeds #663)
- [ ] #465 Successor launcher: standby supervision across runs (implemented in PR #715 for #660; closes with #663's evidence)

## M4 Close-out and resilience
Plan: [docs/development/implementation-plan-mvp-m4.md](https://github.com/RoboNater/robomate/blob/main/docs/development/implementation-plan-mvp-m4.md) (#429, PR #430; PR #433 recorded the decisions settled after it merged). Steps 1 to 7 have merged. Step 8 follows M3 (§13); M2's acceptance is done.
- [ ] #454 M4 Step 8 — M4 acceptance run (operator-run; needs completed M3, #663)
- Evidence: #358 rides along now; #359 passed on Linux with Claude Code and Codex (2026-12-07), and its other harnesses can ride along with #663.
- Live checks still owed from closed M4 items: #19's Modern Standby checks on WSL2 and native Windows (#205); #165's live OpenCode implementer and AntiGravity worker mid-task-kill acceptance; #173's live crash/resume, remote hosts and orphan bridges (#182); #221's interactive Claude Code and Codex and native Windows checks; #146's recovery on Claude Code, Codex and AntiGravity Alice, so far covered only by adapter tests.

## M6 Token budget + MVP acceptance
Plan: [docs/development/implementation-plan-mvp-m6.md](https://github.com/RoboNater/robomate/blob/main/docs/development/implementation-plan-mvp-m6.md) (#912, PR #917). M6 acceptance is Linux-hosted; native Windows remains covered by `windows` CI and `docs/harnesses.md`. Steps 1, 1b, 3, 4, 6a and 6b can run in parallel with M3 (#663) and M4 (#454); Steps 7 and 8 wait for M3 (#663) and M4 (#454). Earlier prerequisites #662, #263, #907 and #869 are closed; owner decided (2026-12-20) to keep #802 post-run review in the MVP (#1065 spec/docs + #945, #1024, #1042, #1064).
- [ ] #1055 M6 Step 1 — Per-run accounting report, setup timing, and baseline diff (Lane 2, first; parallel with #23; holds #1056 and #1060)
- [ ] #1056 M6 Step 1b — Current-dialect multi-round replay and tool-catalog byte probe (Lane 2; needs #1055; holds #1057 and #1058)
- [ ] #1057 M6 Step 2 — Capture and publish the M6 baseline (Lane 4, operator-run; needs #1056; holds #1059, #1062 and #1063)
- [ ] #23 M6 Step 3 — `call_log` write-overhead benchmark and bounded retention (Lane 2; parallel with #1055; claims DB migration on #409 at pickup; holds #1060)
- [ ] #1058 M6 Step 4 — Paged-guide caching and conditional `get_role_guide` (#22 part A; Lane 2; needs #1056; holds #1062 and #1063)
- [ ] #1059 M6 Step 5 — Alice payload reductions, tool-catalog trim, §15 decision, and per-run target (#22 part B; Lane 2; needs #1057; closes #22; holds #1062 and #1063)
- [ ] #22 Reduce hub MCP context cost: parent tracker for M6 Steps 4 (#1058) and 5 (#1059) (closes when #1059 merges)
- [ ] #1060 M6 Step 6a — Scripted M6 rehearsal: queue, changes-requested, per-run report, and retention (Lane 2; needs #1055 and #23; holds #1061)
- [ ] #1061 M6 Step 6b — Scripted M6 rehearsal: component restarts across queued runs (Lane 2; needs #1060; holds #1062 and #1063)
- [ ] #1062 M6 Step 7 — Live M6 acceptance run: GitHub (Lane 4, operator-run; Linux-hosted; needs #1058, #1059, #1061, #663 and #454)
- [ ] #1063 M6 Step 8 — Live M6 acceptance run: GitLab (`gitlab-box.local`) (Lane 4, operator-run; Linux-hosted; needs #1058, #1059, #1061, #663, #454 and #69)
````

</details>

<details>
<summary>Exact new block (new.md)</summary>

````markdown
## Tracks and lanes
Every open issue except the tracking issues (#2, #3, #4, #69, #409, and #800, the live-run validation pilot) carries one track label, and [`operator-run`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Aoperator-run) marks those the operator runs or drives. One issue per PR. The owner chooses each run after consulting triage.
- **Track 1: runs complete correctly** ([`track-1-runs`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-1-runs)): Lane 1: #1099 (modern-layout ACL repair docs), #1093 (branch verification), #1102 (outstanding findings), #1070 and #1036. Lane 2: #1160 (recoverable fast exits), #1168 (CI-repair steering), #689 (option 1), #684 (PowerShell recipe), #300, #1075, #1046 and #981. Lane 3: #1107 (final ack stall), #1139 (bridge vs. turn liveness), #1114 (Git identity), #1091 (validation and shared-body rules; owner decision), #1082 (GitLab branch evidence; owner design review), #1098 (orchestrator telemetry; investigation-needed), #1100 (post-run permissions), #1164 (sandbox policy; investigation-needed), #1089 (detached tools), #1010 (interactive Claude Code waits) and #851 (Proactor accept; investigation-needed). Lane 4: #1035 (live GitLab forge probe), #1092 (native Windows logs and evidence), #1101 (wait-profile status), #1097 (live accounting), #1138 (Cline idle wait) and #1125 (Devin CLI hold). #1159 is contributor-owned while PR #1162 is under review. #286 is held aside. #939, #730 and #797 are post-MVP. #202 and #203 are unscheduled. #99 stays open.
- **Track 2: MVP** ([`track-2-mvp`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-2-mvp)): M2 and M3 acceptance are complete. Lane 2 starts #1059 (M6 Step 5; baseline available; finishes parent #22). Lane 4 starts #454 (M4 acceptance), then #1062 (GitHub) and #1063 (GitLab, with #69 readiness) once Step 5 and M4 acceptance finish. #465 stays open outside the lanes for the owner's `ask` decision.
- **Track 3: easier to run** ([`track-3-operator`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-3-operator)): #802 is the post-run review parent; the MVP spec now includes post-run review. Lane 1: #944 and #1074. Lane 2: #1141 (certifier cleanup), #1151 (hub list filters), #1161 (Denise launch script), #1045, #1044, #941, #1007 and #745 (option a). Lane 3: #1108 (Denise permissions; owner decision), #1158 (replacement relaunch; after #1044), #1047 and #1072. Lane 4: #1015 (doctor credentials), #1140 (portable Cline identity) and #783. #911 stays contributor-owned outside the lanes. #842, #524 and #529 are post-MVP. #298, #194, #185 and #186 are unscheduled.
- **Track 4: faster development** ([`track-4-dev-speed`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-4-dev-speed)): Required checks are `test`, `windows`, `probe` and `probe-100`. Lane 1: #1118 (step-log fallback), #1040, #1073, #943, #1028 and #1038. Lane 2: #1113 (test registry isolation), #1095 (Windows call-log flake), #1096 (replay DB latency), #1166 (Windows ACL-test flake), #1050, #1071, #751, #992, #733, #757, #899 (after #757), #774 (sandboxed Claude Code on Linux) and #506 last. Lane 3: #1167 (intermittent tests). Lane 4: #1165 (native Windows Codex scratch ACL). #921 and #700 are post-MVP. #576 is investigation-needed and #895 is on hold.
- **Track 5: everything else** ([`track-5-other`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-5-other)): #1086 (Git object-format investigation) is post-MVP; use Lane 3 when scheduled. #176 goes with recovery work. #389 is the owner's call (triage recommends post-MVP). #304, #404, #501 and #596 are post-MVP. #698, #336, #303 and #80 are unscheduled. Lane 4 evidence runs #359, #631 and #346 gate nothing; #182, #205 and #358 also ride along. #800 collects evidence during post-run reviews and gates nothing.
- **Track 6: rbm-bench** ([`track-6-rbm-bench`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-6-rbm-bench)): #337, #338 and #538 (post-MVP). Not scheduled.
- **Lanes**: Lanes 1–3 run unattended on Linux or WSL using small, medium, and strong models respectively, each with a large-model reviewer. Lane 4 takes native Windows, operator-driven runs, and special host setup. Finish the MVP alongside Lane 1–2 fixes that unblock runs or reduce stalls and noise. Use experimental harnesses cautiously until rbm-bench ranks candidates. Investigation-needed items keep their place but wait for the label to be removed. Waits across lanes: #1062 and #1063 (4) after #1059 (2) and #454 (4); #1158 (3) after #1044 (2). Sequence shared files: #1093 and #1102 (1) before #1107 and #1091 (3) in the orchestrator guide. #1036 (1) and #1075 (2) also edit that guide; the later PR rebases. Sequence #1160 (2) before #1089 (3) in launcher supervision. #1082 and #1100 (3) serialize with #1108 (3) where they touch launcher permissions; review #1108 alongside #1164 (3). Order on 1: #1099; #1118; #1093; #1102; #1070; #1036; #1040; #1073; #943; #944; #1074; #1028; #1038. On 2: #1059; #1160; #1113; #1168; #1095; #1096; #1141; #1151; #1161; #1166; #1050; #1071; #751; #992; #1045; #1044; #941; #1007; #745; #733; #757; #899; #774; #689; #684; #300; #1075; #1046; #981; #506. On 3: #1107; #1139; #1114; #1091; #1082; #1098; #1108; #1100; #1164; #1158; #1089; #1167; #1047; #1072; #1010; #851. On 4, the items that hold other work first: #454 (holds #1062, #1063); #1062; #1063; #1035; #1015; #1092; #1165; #1101; #1097; #1140; #1138; #1125; #783; #359; #631; #346. Out of the lanes: #22, #286, #465, #576, #802, #895, #911, #1086, #1159.
## Reservations
Shared counters (DB schema version, wire `hub.schema_version`) are reserved in #409, now the source of truth after #408 / PR #410. Reserve a value there before code uses it; only counter-using runs close out their claims. Triage maintains this roadmap.

## M2 Join, worktrees, work intake
Plan: [docs/development/implementation-plan-mvp-m2.md](https://github.com/RoboNater/robomate/blob/main/docs/development/implementation-plan-mvp-m2.md). Complete: Step 12's acceptance (#249) closed on 2026-12-06 (PR #836).

## M7 Denise: interactive doctor agent
Plan: [docs/development/implementation-plan-mvp-m7-denise.md](https://github.com/RoboNater/robomate/blob/main/docs/development/implementation-plan-mvp-m7-denise.md). All four steps are done; acceptance is recorded in [docs/evidence/m7-20261127.md](https://github.com/RoboNater/robomate/blob/main/docs/evidence/m7-20261127.md) (#254, PR #739).
- Follow-ups from the acceptance, none holding the MVP: #745 (unattended), #783 and #1015 (operator-run).

## M3 Harness breadth
Plan: [docs/development/implementation-plan-mvp-m3.md](https://github.com/RoboNater/robomate/blob/main/docs/development/implementation-plan-mvp-m3.md) (#505, PR #627). M3 Step 9 acceptance is complete. The recorded Cline and Devin Local limits are tracked in #1138–#1141. #465 remains open for the owner's `ask` request and does not gate M4.

## M4 Close-out and resilience
Plan: [docs/development/implementation-plan-mvp-m4.md](https://github.com/RoboNater/robomate/blob/main/docs/development/implementation-plan-mvp-m4.md) (#429, PR #430). Steps 1 to 7 and M2/M3 acceptance are complete.
- [ ] #454 M4 Step 8 — M4 acceptance run (Lane 4, operator-run; holds #1062 and #1063)
- Evidence: #358 and #359 ride along. Live checks owed from earlier work: Modern Standby checks on WSL2 and native Windows (#205); OpenCode implementer and AntiGravity worker mid-task kills (#165); live crash/resume, remote hosts and orphan bridges (#182); interactive Claude Code and Codex and native Windows (#221); launcher recovery on Claude Code, Codex and AntiGravity Alice (#146).

## M6 Token budget + MVP acceptance
Plan: [docs/development/implementation-plan-mvp-m6.md](https://github.com/RoboNater/robomate/blob/main/docs/development/implementation-plan-mvp-m6.md) (#912, PR #917). The [M6 baseline](https://github.com/RoboNater/robomate/blob/main/docs/evidence/m6-baseline-20261223.md) and both scripted rehearsals are in. M6 acceptance is Linux-hosted; native Windows remains covered by `windows` CI and [the harness matrix](https://github.com/RoboNater/robomate/blob/main/docs/harnesses.md).
- [ ] #1059 M6 Step 5 — Alice payload reductions, tool-catalog trim, §15 decision, and per-run target (#22 part B; Lane 2; holds #1062 and #1063)
- [ ] #22 Parent tracker for the completed Step 4 and the remaining Step 5 (#1059)
- [ ] #1062 M6 Step 7 — Live M6 acceptance run on GitHub (Lane 4, operator-run; after #1059 and #454)
- [ ] #1063 M6 Step 8 — Live M6 acceptance run on GitLab (Lane 4, operator-run; after #1059 and #454; needs #69 readiness)
````

</details>

## Ranked Owner Decisions

| Rank | Issue / PR | Decision needed | Triage recommendation | Impact |
| ---: | --- | --- | --- | --- |
| 1 | #454, #1059, #1062, #1063 | Approve the MVP dispatch sequence? | Start M4 acceptance and M6 Step 5 in parallel. Run both M6 acceptance steps after those finish. | Shortens the remaining critical path. |
| 2 | #1099, #1092, #1165 | Approve the scope of native Windows evidence? | Land the layout wording first. Run #1092 and the #1165 reproduction in a native Windows Codex session; leave the optional repair to a suitable modern-layout hub. | Protects legacy token ACLs and keeps live evidence with the operator. |
| 3 | #465 | Decide the remaining `ask` scope? | Keep the issue open; investigate a supported per-launch way to disable hub tools for AntiGravity and Devin. If declined, document and retain the existing refusal. | Settles the remaining launcher request without holding MVP acceptance. |
| 4 | #1107 | Is a guide fix sufficient for final-ack stalls? | Put the zero-timeout ack rule at the closeout handler first. Consider a hub/API change only if a recurrence provides evidence, with explicit checks for late events and operator answers. | Addresses the reported 30-minute stall. |
| 5 | #1091 | Do the rules cover an author's published PR body and targeted checks? | Yes to both. Clarify the served instructions with the appropriate examples and use #1157 for post-merge evidence. | Protects shared edit history and preserves check exit codes. |
| 6 | #1108, #1164, #1100, #1082 | Which read-only permissions or diagnostics should the operator approve? | Start with narrow, authorized reads and clear unverified results. Retain the operator approval boundaries for interventions and leave live GitLab or harness proof on Lane 4. | Improves available evidence without expanding worker or doctor authority by default. |
| 7 | #1114, #1158 | Approve lifecycle and identity changes that affect existing worktrees? | Start #1114 with verified identity for generated worktrees and a fail-closed guide rule; decide gate reporting separately. For #1158, land #1044 first and validate the old process and launcher path before fencing. Decide foreground/background relaunch before changing the default. | Reduces wrong attribution and replacement stalls. |
| 8 | [PR #1162](https://github.com/RoboNater/robomate/pull/1162), #1159 | Continue contributor review or take over? | Give the contributor a chance to address the existing findings. Prefer an explicit disposition per finding, with mixed, unknown, conditional and negated answers retained as unresolved unless separately accepted. If contributor work stops, decide whether to take over on #1159. | Preserves the integrity of outstanding findings. |
| 9 | [PR #908](https://github.com/RoboNater/robomate/pull/908), #911; [PR #1079](https://github.com/RoboNater/robomate/pull/1079) | Continue the focused increment, split #1079, or decline the broad submission? | Continue #911's measured Claude Code usage first, from a clean branch. For #1079, invite separate issue-linked patches only for independently useful pieces, or decline it as submitted. Keep provider switching and rate assumptions out of #911 and defer benchmark extensions with Track 6. | Keeps usage provenance reviewable and avoids duplicate accounting changes. |
| 10 | #1125, #1138, #1140, #1141 | Which harness experiments and certifier outcome rules are worth approving? | Keep Devin's cap while gathering repeatable evidence. Share one native Windows Cline session for the two probes with separate results. Approve a distinct certifier cleanup status so held folders remain visible even when endurance passes. | Informs the next supported harness configuration and avoids conflating exit and cleanup results. |
| 11 | #1089, #1086 | Approve any new host validation or post-MVP follow-up issues? | Use Linux fixtures for #1089 first and file a native macOS check only if needed to claim a fix. Keep #1086 post-MVP; approve real-forge experiments or implementation issues separately if the compatibility investigation justifies them. | Keeps the active batch unattended and avoids adding MVP prerequisites. |
| 12 | [PR #1020](https://github.com/RoboNater/robomate/pull/1020) | When should planning work come off hold? | Keep the hold. If resumed, agree on planning scope, owner and review, then ask for a linked issue and a clean diff. | Avoids pulling undefined planning work into MVP. |

## Next-runs runner plan

Use one issue per run. This is the suggested dispatch order for the next
pickups. The anchored replacement has the full active queues.

1. **Lane 1 (small + large reviewer)** — #1099, #1118, #1093, #1102.
   Sequence #1093 and #1102 before Lane 3 changes to the orchestrator guide.
   #1036 (Lane 1) and #1075 (Lane 2) also edit that guide. The later PR rebases.
2. **Lane 2 (medium + large reviewer)** — #1059 first, then #1160 and #1113,
   followed by #1168, #1095, #1096 and #1141. #1059 holds both M6 acceptance runs.
   Finish #1160 before Lane 3 touches the launcher cleanup path for #1089.
   Take #1044 before Lane 3's #1158.
3. **Lane 3 (strong + large reviewer)** — #1107 once the Lane 1 guide
   changes land, then #1139 and #1114. Run #1091 after the wording decision.
   Sequence #1082, #1100 and #1108 when they share launcher permission code;
   align #1108 with the #1164 policy decision. Leave #1098 and #1164 gated
   by `investigation-needed`.
4. **Lane 4 (operator)** — #454 (**holds #1062 and #1063**) first. Then
   #1062 and #1063 after #1059, with #69 readiness for GitLab and #1035 as
   an optional companion. #1015 can proceed after its merged #1014
   prerequisite. Group #1092 and #1165 for native Windows. #1101, #1097,
   #1140, #1138 and #1125 are non-blocking; run the two Cline probes in the
   same host session where practical.

## Trial notes

- The inventory window and the creation-ordered backlog answer different
  questions. Document how to order and cap `untriaged` while keeping
  pre-window issues eligible, and use the full lane checker for closures
  outside `closed_since`.
- `check-labels` reports overlapping offender categories. Comparing the
  union of their issue numbers against the inventory makes the baseline
  check reproducible.
- The planner accepts one contiguous replacement and compares exact bytes.
  Disjoint edits require one spanning block for this trial. Record the
  newline convention with the blocks so the reviewer can recreate the
  candidate. The candidate is below the guide's approximate size target
  after removing completed dispatch history.
- The procedure says “zero GitHub mutations” in Phase 1 while requiring a
  proposal PR. This work file expressly allows publishing that PR. The
  docs-only checks in the procedure apply to this report.
