# Issue triage proposal — 2027-01-01 (Trial 2)

## Snapshot and batch

Phase 1 snapshot at **2027-01-01 16:27:06 UTC**. Code and guide checks use
origin/main at `30e170c8899b71d179e08228cee226a144eb4cd9`. Trial 1
(PR #1180) proposals were applied on 2026-12-31. PR #1185 shipped the
procedure changes from that trial.

`inventory --since 2026-12-31 --format json` uses the window for updates,
closures and merges only. Sort the full open untriaged backlog by creation
time, oldest first, and take up to 20. All 12 Trial 1 deferrals were still
open and untriaged. There were zero new untriaged arrivals at the snapshot.

| Inventory measure | Count |
| --- | ---: |
| Open issues | 133 (127 non-tracking, 6 tracking) |
| Untriaged open issues | 12 |
| Missing a track / carrying `need-to-triage` | 9 / 5 (2 in both) |
| Multiple tracks / unknown tracks | 0 / 0 |
| Open issues updated since the cutoff | 36 |
| Issues closed since the cutoff | 2 |
| Open PRs / PRs merged since the cutoff | 7 / 3 |
| Tracks 1 through 6 (issues already labeled) | 39 / 6 / 26 / 27 / 17 / 3 |

The inventory reported no truncation. `check-labels --format json` exited
1 as expected. The union of its missing-track and `need-to-triage` issue
numbers matched the inventory's 12 untriaged issues.

- **Selected, oldest first** — #1142, #1143, #1153, #1154, #1156, #1157,
  #1171, #1172, #1173, #1175, #1176, #1177.
- **Deferred remainder** — none.

## Triaged issues and drafted comments

Read the issue body and all comments for each selected issue, checked the
referenced paths and behavior on origin/main, and compared the scopes
against the open issue and PR inventories. The label actions below are
proposals for owner review. Retain other existing labels. This run uses
no shared counter.

### #1142 — Replay accounting lock on Windows

Add `track-4-dev-speed` and `operator-run`. Lane 4, native Windows
reproduction under the original full-suite worker load. The test
`test_replay_runs_from_a_clone_lane_checkout` invokes
`dev/replay-m6-bytes.py` against a subprocess hub. Both Windows logs show
SQLite lock errors in the accounting writer, in the
[clone-lane replay](https://github.com/RoboNater/robomate/actions/runs/51497858099/job/159149015312)
and the
[Markdown replay](https://github.com/RoboNater/robomate/actions/runs/51232355811/job/158248728419).
The existing Windows rerun passed. Record a reproducer and bound any
subsequent unattended repair to the demonstrated fault. #1096 shares replay
fixtures and covers missing latency injection. #1095 reports a separate
stdio call-row wait. Both failures reported in #1142 stay on one issue.

```text
<Attribution line>

**Triage: Track 4, Lane 4, operator-run.** The Windows job logs show SQLite accounting writes failing in both the clone-lane and Markdown replay tests. Reproduce with the original native Windows full-suite load, then reduce to the replay case and record the contention. Coordinate any replay-fixture edit with #1096 and use the reproducer to scope a separate unattended repair if needed.
```

### #1143 — Escalated operator recovery

Add `track-1-runs`. Lane 3, strong model with a large-model reviewer.
`HubStore.replace_agent` re-admits a terminal task through `_assign_task`,
which uses the same escalation guard as normal assignment. Status
transitions and done have separate checks in `store.py`.
`OrchestratorBridge.check_merge_gate` also checks escalation.
The operation/actor matrix and fixture tests can run unattended. The owner
has to decide any change to Alice's authority before pickup. Sequence
overlapping hub files after #1059 and coordinate replacement admission with
#1044 and #1158.

```text
<Attribution line>

**Triage: Track 1, Lane 3, strong (tier 3) model with a large-model reviewer.** The operator's terminal-task replacement uses the same assignment guard as Alice. Evaluate the guards by actor and operation with unattended store/RPC fixtures, preserving the authorized operator path and the existing Alice safeguards pending any explicit owner decision. Work after #1059 in the shared hub files. If #1044 and this work overlap in replace_agent, the later PR rebases. Keep #1158 behind #1044.
```

### #1153 — Redeemed join-session revocation

Add `track-1-runs`. Lane 3, strong model with a large-model reviewer.
`HubStore.verify_grant_session` reads active rows with
`grant_session.revoked_at IS NULL`. Redemption inserts a row and
`revoke_join_grant` rejects a redeemed grant. No current session update
sets `revoked_at`. Lifecycle changes span release, replacement, rejoin,
completion and abandonment. Test the actor/session binding, trigger timing
and bearer rejection with isolated hub fixtures. No operator session is
required. Existing storage has the field. Work after #1154 in the shared
grant path and after #1143 in the shared replacement code.

```text
<Attribution line>

**Triage: Track 1, Lane 3, strong (tier 3) model with a large-model reviewer.** Sessions have a revocation field that current lifecycle operations leave unset, and explicit grant revocation rejects redeemed grants. Cover release, replacement, rejoin, workflow termination and operator revocation with isolated bearer and lifecycle tests. Sequence after #1154 and #1143 where the grant and replacement paths overlap.
```

### #1154 — Join redemption hardening

Add `track-1-runs`. Lane 2, medium model with a large-model reviewer.
`redeem_join_grant` in `app.py` has no per-hub failure throttle. In
`store.py`, the unknown-grant branch skips the existing `rpc_audit`
refusal insert and the scope-mismatch refusal distinguishes the mismatched
field. Use the frozen clock and an isolated app to test bounded audit
writes, refusal behavior and recovery after throttling. No live remote
grant or operator is needed. Do the bounded redemption changes before
#1153's session lifecycle work. If pickup introduces a DB migration,
claim its version on #409 before writing it.

```text
<Attribution line>

**Triage: Track 1, Lane 2, medium (tier 2) model with a large-model reviewer.** The redemption handler lacks failed-attempt throttling, unknown-grant refusals omit the existing audit write, and scope refusals expose field-specific detail. Add bounded defensive throttling and auditing with a uniform refusal, covered by isolated frozen-clock tests. Sequence the shared redemption code before #1153. If pickup requires a DB migration, claim its version on #409 before writing it.
```

### #1156 — Live proof of a home for checks removed by triage

Add `track-1-runs`. Retain `operator-run`. Lane 4. The #887 guide change
(`2c16f5b`, PR #961) is on origin/main. The implementer guide requires
an open home in the PR description and the orchestrator guide covers the
closeout item. The issue thread records two passes toward three in the
expired #800 entry. The operator selects a qualifying ordinary run. #1036
addresses worker guidance and can ride independently. #1157 measures
different behavior.

```text
<Attribution line>

**Triage: Track 1, Lane 4, operator-run.** Pick one ordinary run whose triage note removes a merge check. Confirm its PR description and Alice's closeout item identify the same open home and link the evidence here. This is the remaining #887 live observation and holds no merge or other lane.
```

### #1157 — Live validation and shared-body command use

Add `track-1-runs`. Retain `operator-run`. Lane 4 after #1091. The
commands exist in `dev/validate.py` and `dev/edit-shared-body.py`. #1091
records the owner choice to cover published PR descriptions and preserve
targeted-check exit statuses. That guide change is still open. The
operator selects real post-merge examples, three passing runs for each
applicable case. Evidence collection remains off the merge path.

```text
<Attribution line>

**Triage: Track 1, Lane 4, operator-run after #1091 (Lane 3).** After the guide and validation rules land, check implementer and reviewer commands in real runs for status-preserving validation and guarded shared-body edits. Record three passes for each applicable case using the rule as shipped. This evidence run holds no merge.
```

### #1171 — Original intent before restricting behavior

Retain `track-1-runs` and `documentation`. Remove `need-to-triage`.
Lane 1, small model with a large-model reviewer. The fast-exit cap is in
`internal/launcher_common.py`. Reviewer step 3 compares new branches and
inverse operations and implementer step 4 covers making the smallest
change. Neither point names the check requested here. Add the two
point-of-use lines and section pins for both forges. Run
`uv run --locked pytest tests/test_guides.py tests/test_doc_links.py`.
The launcher repair belongs to #1160. Coordinate guide and test edits with
#1036 and #1091. No operator or real harness run is required.

```text
<Attribution line>

**Triage: Track 1, Lane 1, small (tier 1) model with a large-model reviewer.** Add the original-intent check to reviewer step 3 and implementer step 4, and pin those sections for both forges in tests/test_guides.py. Run the guide and doc-link tests. Coordinate the shared guide edits with #1036 and #1091. #1160 owns the separate launcher repair.
```

### #1172 — Windows typing on the local and CI paths

Retain `track-4-dev-speed`. Remove `need-to-triage`. Lane 2, medium
model with a large-model reviewer. `dev/validate.py` and both CI jobs
currently use bare `mypy`. `test_agents_validation_commands_match_ci_jobs`
pins parity. The Linux check `uv run --locked mypy --platform win32`
passed on the baseline (184 files). Start with both jobs using the same
command as local validation. Use Windows CI to confirm the native step.
Schedule before #1071 and #1176 in the shared workflow file. No operator
host is needed.

```text
<Attribution line>

**Triage: Track 4, Lane 2, medium (tier 2) model with a large-model reviewer.** Add the passing Windows-targeted mypy check to AGENTS.md, dev/validate.py and both CI jobs, with the validation/parity pins. Use Windows CI for native proof and sequence the workflow work before #1071 and #1176.
```

### #1173 — Stable subprocess stdin exemptions

Retain `track-4-dev-speed`. Remove `need-to-triage`. Lane 2, medium
model with a large-model reviewer. `tests/test_test_hygiene.py` matches
`STDIN_EXEMPTIONS` by `path:line`. Its AST collector emits a call target
and line number, and its stale-key detection checks locations only. Keep
line diagnostics, add qualified function and call-target keys, and pin
count, relocation and stale-entry behavior locally. Land before #1177 in
the same test file. #1158 touches an exempt invocation in `cli.py`. If
that work changes the invocation's identity, update the exemption with it.

```text
<Attribution line>

**Triage: Track 4, Lane 2, medium (tier 2) model with a large-model reviewer.** Replace the current path-and-line exemptions with qualified enclosing-function and target keys, exact counts and line-number diagnostics. Pin shifted lines, stale keys and extra calls with unattended test fixtures. Land this before #1177 in the shared test file and coordinate changes to the exempt replacement launcher call with #1158.
```

### #1175 — Structured forge observations at closeout

Add `track-1-runs`. Priority Lane 2, medium model with a large-model
reviewer. `CloseoutClaim` in `agent_hub_common/models.py` has text,
verification and evidence. `CloseoutResult` has no typed observation list.
`run_report.py` still parses prose in `find_closeout_contradictions`. A
local call to its polarity helpers found both present and deleted for
“remote branch no longer exists on origin.” The closed #1155 thread
explicitly moves both incidents to this issue. PR #1169 closed without a
merge, leaving the prose parser on main.

Keep the implementation bounded to the named subject types, attributable
evidence, same-subject comparison, known hub-recorded transitions and
older-report compatibility. Prefer typed observations when available for
that subject and retain legacy evidence for older reports without
duplicating a warning. Exercise both submit paths and detection with
fixtures, older payloads and the latency probe from the issue. No live
forge mutation or operator session is needed. At pickup, verify wire and
storage compatibility. MVP spec §7.3 kept the wire version at 1 for an
additive closeout body. If the implementation needs a change to the wire
version under §3, claim it on #409 before writing it. #1059 touches tool
descriptions. #1093, #1102 and #1107 go first in the shared guides. Rebase against
contributor PR #1162 if it lands first in the same report and test files.
Its finding-disposition issue stays separate.

```text
<Attribution line>

**Triage: Track 1, priority Lane 2, medium (tier 2) model with a large-model reviewer.** Submit attributed typed forge observations and compare the same subject against peer evidence and recorded transitions, with compatibility and retry coverage for old reports. Check wire compatibility at pickup and claim a version on #409 only if the wire version must change. Sequence after #1059's tool changes and #1093, #1102 and #1107's guide edits. Exercise comparisons and submission paths unattended, and coordinate report-file changes if PR #1162 lands.
**Also covers:** #1155
```

### #1176 — PowerShell changed-test step and Windows test patterns

Add `track-4-dev-speed`. Remove `need-to-triage`. Lane 2, medium
model with a large-model reviewer. The Windows job reuses the Bash
`&changed-tests` step from the Linux job. Both log-extraction recipes and
`tests/test_runtime_content.py` pin the current Bash header.
`doctor_cleanup.py` drops inherited `PSModulePath` before launching
Windows PowerShell and explicitly handles ownership under an elevated
token. `tests/test_clean.py` covers inherited versus protected ACLs.
Keep the exact step name, selection semantics and pytest options while
porting the shell. Prove both recipes against the new Windows CI log.
No local native Windows host or live harness is needed. Sequence #1118
and #1038's log-recipe work and #1071's selection change first. Use
#1165's ACL results if available, with no host prerequisite for the port.

```text
<Attribution line>

**Triage: Track 4, Lane 2, medium (tier 2) model with a large-model reviewer.** Port the Bash changed-test step to pwsh with the named selection and pytest behavior, update both log recipes and pins, and document the confirmed Windows subprocess and ACL patterns. Use the Windows CI job and its real step log for acceptance. Sequence after #1118, #1038 and #1071, and incorporate available #1165 ACL evidence.
```

### #1177 — Directory-creation hygiene

Add `track-4-dev-speed`. Remove `need-to-triage`. Lane 2, medium
model with a large-model reviewer. The current hygiene suite has AST
subprocess checks and no directory-mode guard. `dev/edit-shared-body.py`
still uses `tempfile.mkdtemp` on its default plan path.
`dev/validate.py` uses `agent_dir_mode()` for its agent-readable
scratch directory. The scan must distinguish deliberately private
storage from agent-readable scratch and cover imported names and stale
exemptions. Do the targeted hygiene and scratch-copy mutation tests
after #1173. Native CI can check any directory-mode change. The native
Codex pytest scratch investigation stays in #1165.

```text
<Attribution line>

**Triage: Track 4, Lane 2, medium (tier 2) model with a large-model reviewer.** Add the AST directory-mode guard after #1173, with reasoned private-storage exemptions and mutation coverage for unexempt and stale cases. Evaluate the default shared-body plan directory against the existing agent-readable scratch pattern. Run the guard and fixtures unattended and use Windows CI for any filesystem behavior change. #1165 owns the separate live Codex scratch check.
```

## Schedule, closed-issue, and PR updates

### Roadmap and recent activity

- The live roadmap check exited 1. It found #1181 in Lane 1 and zero
  duplicates. Remove #1181 from both its Track 3 line and Lane 1 order.
  Its guide changes landed via PR #1185.
- #1178 also closed within the window (PR #1179) and has no roadmap entry
  to remove. #1155 was already closed as superseded and has no roadmap
  entry to remove. Its replacement is #1175.
- The three merges in the window are PRs #1179, #1180 and #1185. None
  adds or updates an MVP milestone plan. The updated-issue sweep carries
  forward Trial 1's owner dispositions, including the investigation
  holds and the open, non-gating #465 `ask` question.
- #454's #18, #249 and #663 prerequisites are closed. #1059 has the
  baseline from closed #1057. The [M6 baseline](../evidence/m6-baseline-20261223.md)
  triggers compact `get_state`, keeps the static catalog, and leaves
  the empty-wait payload candidate below threshold. #1058 and #1061
  are closed. #1062 and #1063 wait on #1059 and #454, and #1063 also
  checks #69 readiness. The live M6 runs can proceed in either order.
- The `operator-run` audits preserve the existing split between automated
  CI and actual hosts. #1165 and #1092 share a native Windows Codex
  session with distinct proofs. #1140 and #1138 share an IDE host
  session. #1166 and #1038 use Windows CI under their existing triage
  decisions. #1089 retains unattended Linux acceptance and any necessary
  later macOS proof goes to the owner. None of these checks holds MVP
  acceptance.

### Draft schedule updates for existing issues

#### #454

```text
<Attribution line>

**Schedule update (2027-01-01):** Start Lane 4 with M4 acceptance. #18, #249 and #663 are closed, so run in parallel with #1059 on Lane 2. This holds #1062 and #1063.
```

#### #1059

```text
<Attribution line>

**Schedule update (2027-01-01):** Start Lane 2 in parallel with #454. The #1057 baseline is in, triggers compact get_state and supports the static catalog without a live list_changed probe. Complete Step 5 and confirm the remaining #22 coverage alongside Step 4. This holds #1062 and #1063 and takes precedence over #1175 in shared tool descriptions and #1143 in shared hub files.
```

#### #1062

```text
<Attribution line>

**Schedule update (2027-01-01):** #1058, #1061 and #663 are closed. Run the GitHub M6 acceptance on Lane 4 once #1059 (Lane 2) and #454 (Lane 4) are complete. Either sequence with #1063 is valid.
```

#### #1063

```text
<Attribution line>

**Schedule update (2027-01-01):** #1058, #1061 and #663 are closed. Run the GitLab M6 acceptance on Lane 4 once #1059 (Lane 2) and #454 (Lane 4) are complete and #69 readiness is confirmed. Either sequence with #1062 is valid, and #1035 can share the operator's GitLab host session.
```

#### #1093

```text
<Attribution line>

**Schedule update (2027-01-01):** Start Lane 1 here, then #1102, before #1107 and #1175 touch the served guides. Reuse the existing access-confirmed read rules in the forge appendices and cover the remaining closeout and orchestrator guidance without a live forge run.
```

#### #1102

```text
<Attribution line>

**Schedule update (2027-01-01):** Run on Lane 1 after #1093 for the outstanding-findings guidance. Land both closeout guide changes before #1107 and the structured observations work in #1175.
```

#### #1168

```text
<Attribution line>

**Schedule update (2027-01-01):** Keep the CI-REPAIR steering regression at the front of Lane 2 after #1059 and #1160, ahead of unrelated test hygiene. Use the named regression cases and retain the real wait/confirm warning. If the change also edits shared guide text, the later PR rebases.
```

#### #1107

```text
<Attribution line>

**Schedule update (2027-01-01):** Keep first on Lane 3 after #1093 and #1102 on Lane 1. Land the point-of-use final-ack guidance and unattended fixture before #1175 edits the closeout guides. Carry that guidance into #1091's later changes.
```

#### #1091

```text
<Attribution line>

**Schedule update (2027-01-01):** Sequence shared guide edits after #1107 and #1175 and coordinate with #1171. Keep implementation and guide tests unattended. #1157 on Lane 4 waits for this change to merge before collecting its live samples.
```

#### #1096

```text
<Attribution line>

**Schedule update (2027-01-01):** Keep the replay and restart child-hub latency gap on Lane 2. #1142 now owns native Windows reproduction of the replay accounting lock. Coordinate any edits to the common replay test harness while keeping the two acceptance checks separate.
```

#### #1044

```text
<Attribution line>

**Schedule update (2027-01-01):** Keep the completed-task replacement refusal on Lane 2. Keep it ahead of #1158. If #1143 also edits replace_agent, the later PR rebases against the first. Preserve the independent check that a completed task is never re-admitted by default.
```

#### #1071

```text
<Attribution line>

**Schedule update (2027-01-01):** Keep the changed-file selection work on Lane 2 after the MVP chain and #1172's workflow edit. Land selection and its pins before #1176 ports the shared step and log recipe to pwsh.
```

#### #1138 and #1140

```text
<Attribution line>

**Schedule update (2027-01-01):** Keep these two Lane 4 checks together in one native Windows IDE session, with the Cline wait limit first and portable workspace selection second. Record each result on its own issue.
```

### Open PRs inspected

| PR | Snapshot and proposed disposition |
| --- | --- |
| #1020 | Open, owner hold continues. The planning PR still includes broader CI, installer and accounting diffs. The owner's scoping and review questions are still the basis for any later discussion. |
| #1162 | Open at `809358653209cf0106f141c152f8eb334dc4d8dc`, the same head as the 2026-12-30 changes-requested review, with no later fix commits or review replies. GitHub marks both threads unresolved. **Both P1s remain**: [per-finding disposition / unknown IDs](https://github.com/RoboNater/robomate/pull/1162#discussion_r5093956456) and [negated or conditional decisions](https://github.com/RoboNater/robomate/pull/1162#discussion_r5093956466). The diff still applies a single answer-level disposition to all matched IDs. All four required checks were green on that head. Leave #1159 with the contributor outside the lanes. This trial posted no comment. |
| #1182 | Open Dependabot MSYS2 setup bump. Installer workflow only, with no proposed lane change. |
| #1183 | Open Dependabot setup-uv bump in CI and installer tests. If it merges first, rebase the CI workflow changes for #1172, #1071 and #1176 as needed. |
| #1184 | Open Dependabot upload-artifact bump at `74c3ad4`. The required [Windows job](https://github.com/RoboNater/robomate/actions/runs/53089186011/job/164396514349) failed in `tests/test_agent_launcher.py::test_doctor_shares_opencode_login_and_removes_the_private_copy[False]` when Windows PowerShell timed out checking the private OpenCode login directory ACL. The diff only bumps the action in installer and release workflows. The failure appears unrelated, with causality unconfirmed. Searches by test name and error returned no issue. See Owner Decisions. |
| #908, #1079 | Open, owner-handled and excluded from dispatch. Issue #911 is also owner-handled. |

## Proposed #2 roadmap diff

Use a single replacement spanning the Track 1 line through the Lanes
line, inclusive. Copy the bytes inside each fence as UTF-8 without a BOM,
with LF between lines and **no newline after the last line** of either
block. The live body has LF line endings and **no terminal newline**.
The newline before `## Reservations` is outside the replacement and
stays in place. There are **10,644 characters** in the candidate (9,376
before) and **8 changed lines** (four removed and four added).

```sh
uv run --locked python dev/edit-shared-body.py plan --repo RoboNater/robomate --number 2 --old-file old.md --new-file new.md --max-changed-lines 8
uv run --locked python dev/issue-triage.py check-roadmap --body-file <plan-dir>/body.md
```

The read-only plan succeeded and its output matched the reconstructed
candidate byte for byte. The roadmap check exited **0**, with no closed or
duplicate active entries and counts of 14, 36, 18 and 19 in Lanes 1–4.

### Old

```markdown
- **Track 1: runs complete correctly** ([`track-1-runs`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-1-runs)): Lane 1: #1093 (branch verification), #1102 (outstanding findings), #1099 (modern-layout ACL repair docs), #1070 and #1036. Lane 2: #1160 (recoverable fast exits), #1168 (CI-repair steering), #689 (option 1), #684 (PowerShell recipe), #300, #1075, #1046 and #981. Lane 3: #1107 (final ack stall; owner confirmed guide fix first 2026-12-31), #1139 (bridge vs. turn liveness), #1114 (Git identity; owner confirmed scope 2026-12-31), #1091 (validation and shared-body rules; owner decided 2026-12-31), #1082 (GitLab branch evidence; owner decided read-only start 2026-12-31), #1098 (orchestrator telemetry; investigation-needed), #1100 (post-run permissions), #1164 (sandbox policy; investigation-needed), #1089 (detached tools), #1010 (interactive Claude Code waits) and #851 (Proactor accept; investigation-needed). Lane 4: #1035 (live GitLab forge probe), #1092 (native Windows logs and evidence), #1101 (wait-profile status), #1097 (live accounting), #1138 (Cline idle wait) and #1125 (Devin CLI hold). #1159 is contributor-owned while PR #1162 is under review. #286 is held aside. #939, #730 and #797 are post-MVP. #202 and #203 are unscheduled. #99 stays open.
- **Track 2: MVP** ([`track-2-mvp`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-2-mvp)): M2 and M3 acceptance are complete. Lane 2 starts #1059 (M6 Step 5; baseline available; finishes parent #22). Lane 4 starts #454 (M4 acceptance), then #1062 (GitHub) and #1063 (GitLab, with #69 readiness) once Step 5 and M4 acceptance finish. #465 stays open outside the lanes for the owner's `ask` decision.
- **Track 3: easier to run** ([`track-3-operator`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-3-operator)): #802 is the post-run review parent; the MVP spec now includes post-run review. Lane 1: #1181 (issue-triage procedure fixes from Trial 1), #944 and #1074. Lane 2: #1141 (certifier cleanup), #1151 (hub list filters), #1161 (Denise launch script), #1045, #1044, #941, #1007 and #745 (option a). Lane 3: #1108 (Denise permissions; owner decided read-only start 2026-12-31), #1158 (replacement relaunch; after #1044), #1047 and #1072. Lane 4: #1015 (doctor credentials), #1140 (portable Cline identity) and #783. #842, #524 and #529 are post-MVP. #298, #194, #185 and #186 are unscheduled.
- **Track 4: faster development** ([`track-4-dev-speed`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-4-dev-speed)): Required checks are `test`, `windows`, `probe` and `probe-100`. Lane 1: #1118 (step-log fallback), #1040, #1073, #943, #1028 and #1038. Lane 2: #1113 (test registry isolation), #1095 (Windows call-log flake), #1096 (replay DB latency), #1166 (Windows ACL-test flake), #1050, #1071, #751, #992, #733, #757, #899 (after #757), #774 (sandboxed Claude Code on Linux) and #506 last. Lane 3: #1167 (intermittent tests). Lane 4: #1165 (native Windows Codex scratch ACL). #921 and #700 are post-MVP. #576 is investigation-needed and #895 is on hold.
- **Track 5: everything else** ([`track-5-other`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-5-other)): #1086 (Git object-format investigation) is post-MVP; use Lane 3 when scheduled. #176 goes with recovery work. #389 is the owner's call (triage recommends post-MVP). #304, #404, #501 and #596 are post-MVP. #698, #336, #303 and #80 are unscheduled. Lane 4 evidence runs #359, #631 and #346 gate nothing; #182, #205 and #358 also ride along. #800 collects evidence during post-run reviews and gates nothing.
- **Track 6: rbm-bench** ([`track-6-rbm-bench`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-6-rbm-bench)): #337, #338 and #538 (post-MVP). Not scheduled.
- **Lanes**: Lanes 1–3 run unattended on Linux or WSL using small, medium, and strong models respectively, each with a large-model reviewer. Lane 4 takes native Windows, operator-driven runs, and special host setup. Finish the MVP alongside Lane 1–2 fixes that unblock runs or reduce stalls and noise. Use experimental harnesses cautiously until rbm-bench ranks candidates. Investigation-needed items keep their place but wait for the label to be removed. Waits across lanes: #1062 and #1063 (4) after #1059 (2) and #454 (4); #1158 (3) after #1044 (2). Sequence shared files: #1093 and #1102 (1) before #1107 and #1091 (3) in the orchestrator guide. #1036 (1) and #1075 (2) also edit that guide; the later PR rebases. Sequence #1160 (2) before #1089 (3) in launcher supervision. #1082 and #1100 (3) serialize with #1108 (3) where they touch launcher permissions; review #1108 alongside #1164 (3). Order on 1: #1181; #1093; #1102; #1099; #1118; #1070; #1036; #1040; #1073; #943; #944; #1074; #1028; #1038. On 2: #1059; #1160; #1113; #1168; #1095; #1096; #1141; #1151; #1161; #1166; #1050; #1071; #751; #992; #1045; #1044; #941; #1007; #745; #733; #757; #899; #774; #689; #684; #300; #1075; #1046; #981; #506. On 3: #1107; #1139; #1114; #1091; #1082; #1098; #1108; #1100; #1164; #1158; #1089; #1167; #1047; #1072; #1010; #851. On 4, the items that hold other work first: #454 (holds #1062, #1063); #1062; #1063; #1035; #1015; #1092; #1165; #1101; #1097; #1140; #1138; #1125; #783; #359; #631; #346. Out of the lanes: #22, #286, #465, #576, #802, #895, #1086, #1159.
```

### New

```markdown
- **Track 1: runs complete correctly** ([`track-1-runs`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-1-runs)): Lane 1: #1093 (branch verification), #1102 (outstanding findings), #1171 (guide retry/stop rule), #1099 (modern-layout ACL repair docs), #1070 and #1036. Lane 2: #1160 (recoverable fast exits), #1168 (CI-repair steering), #1175 (structured closeout claims; check wire version at pickup and claim on #409 if needed), #1154 (grant redemption hardening; claim DB version on #409 if a migration is needed), #689 (option 1), #684 (PowerShell recipe), #300, #1075, #1046 and #981. Lane 3: #1107 (final ack stall; guide fix first), #1143 (escalated operator recovery; owner decides any Alice-side policy change), #1153 (grant session revocation), #1139 (bridge vs. turn liveness), #1114 (Git identity; owner confirmed scope 2026-12-31), #1091 (validation and shared-body rules; owner decided 2026-12-31), #1082 (GitLab branch evidence; owner decided read-only start 2026-12-31), #1098 (orchestrator telemetry; investigation-needed), #1100 (post-run permissions), #1164 (sandbox policy; investigation-needed), #1089 (detached tools), #1010 (interactive Claude Code waits) and #851 (Proactor accept; investigation-needed). Lane 4: #1035 (live GitLab forge probe), #1092 (native Windows logs and evidence), #1101 (wait-profile status), #1097 (live accounting), #1156 (triage-removed checks), #1157 (live validation after #1091), #1138 (Cline idle wait) and #1125 (Devin CLI hold). #1159 is contributor-owned while PR #1162 is under review. #286 is held aside. #939, #730 and #797 are post-MVP. #202 and #203 are unscheduled. #99 stays open.
- **Track 2: MVP** ([`track-2-mvp`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-2-mvp)): M2 and M3 acceptance are complete. Lane 2 starts #1059 (M6 Step 5; baseline available; finishes parent #22). Lane 4 starts #454 (M4 acceptance), then #1062 (GitHub) and #1063 (GitLab, with #69 readiness) once Step 5 and M4 acceptance finish. #465 stays open outside the lanes for the owner's `ask` decision.
- **Track 3: easier to run** ([`track-3-operator`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-3-operator)): #802 is the post-run review parent; the MVP spec now includes post-run review. Lane 1: #944 and #1074. Lane 2: #1141 (certifier cleanup), #1151 (hub list filters), #1161 (Denise launch script), #1045, #1044, #941, #1007 and #745 (option a). Lane 3: #1108 (Denise permissions; owner decided read-only start 2026-12-31), #1158 (replacement relaunch; after #1044), #1047 and #1072. Lane 4: #1015 (doctor credentials), #1140 (portable Cline identity) and #783. #842, #524 and #529 are post-MVP. #298, #194, #185 and #186 are unscheduled.
- **Track 4: faster development** ([`track-4-dev-speed`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-4-dev-speed)): Required checks are `test`, `windows`, `probe` and `probe-100`. Lane 1: #1118 (step-log fallback), #1040, #1073, #943, #1028 and #1038. Lane 2: #1113 (test registry isolation), #1095 (Windows call-log flake), #1096 (replay DB latency), #1166 (Windows ACL-test flake), #1172 (Windows typing), #1173 (stable stdin exemptions), #1177 (directory-mode guard), #1050, #1071, #1176 (pwsh changed-test step), #751, #992, #733, #757, #899 (after #757), #774 (sandboxed Claude Code on Linux) and #506 last. Lane 3: #1167 (intermittent tests). Lane 4: #1165 (native Windows Codex scratch ACL) and #1142 (native Windows replay lock reproduction). #921 and #700 are post-MVP. #576 is investigation-needed and #895 is on hold.
- **Track 5: everything else** ([`track-5-other`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-5-other)): #1086 (Git object-format investigation) is post-MVP; use Lane 3 when scheduled. #176 goes with recovery work. #389 is the owner's call (triage recommends post-MVP). #304, #404, #501 and #596 are post-MVP. #698, #336, #303 and #80 are unscheduled. Lane 4 evidence runs #359, #631 and #346 gate nothing; #182, #205 and #358 also ride along. #800 collects evidence during post-run reviews and gates nothing.
- **Track 6: rbm-bench** ([`track-6-rbm-bench`](https://github.com/RoboNater/robomate/issues?q=is%3Aopen+label%3Atrack-6-rbm-bench)): #337, #338 and #538 (post-MVP). Not scheduled.
- **Lanes**: Lanes 1–3 run unattended on Linux or WSL using small, medium, and strong models respectively, each with a large-model reviewer. Lane 4 takes native Windows, operator-driven runs, and special host setup. Finish the MVP alongside Lane 1–2 fixes that unblock runs or reduce stalls and noise. Use experimental harnesses cautiously until rbm-bench ranks candidates. Investigation-needed items keep their place but wait for the label to be removed. Waits across lanes: #1062 and #1063 (4) after #1059 (2) and #454 (4), with #69 readiness for #1063. #1107 (3) after #1093 and #1102 (1). #1175 (2) follows #1107 (3) for served guide edits and #1059 (2) for tool descriptions. #1091 (3) follows #1175 (2) where the guides overlap; #1157 (4) waits for #1091 (3) to merge. #1143 (3) follows #1059 (2) where hub code overlaps. #1153 (3) follows #1154 (2) for the grant code. #1158 (3) follows #1044 (2). #1176 (2) follows #1118 and #1038 (1) for the log recipe; use any #1165 (4) ACL findings available at pickup. Sequence shared files: #1093 and #1102 before #1107 and #1175 in the closeout guides; serialize #1036 and #1075 with those guide edits. Sequence #1160 (2) before #1089 (3) in launcher supervision. #1082 and #1100 (3) serialize with #1108 (3) where they touch launcher permissions; review #1108 alongside #1164 (3). Sequence #1172, #1071 and #1176 in CI and #1173 before #1177 in test hygiene. Coordinate #1096 and #1142 if both edit the replay fixtures. Rebase #1175 and PR #1162 if both change run-report files. Rebase the later of #1044 and #1143 if both edit replacement admission. Order on 1: #1093; #1102; #1171; #1099; #1118; #1070; #1036; #1040; #1073; #943; #944; #1074; #1028; #1038. On 2: #1059; #1160; #1168; #1175; #1154; #1113; #1095; #1096; #1141; #1151; #1161; #1166; #1172; #1173; #1177; #1050; #1071; #1176; #751; #992; #1045; #1044; #941; #1007; #745; #733; #757; #899; #774; #689; #684; #300; #1075; #1046; #981; #506. On 3: #1107; #1143; #1153; #1139; #1114; #1091; #1082; #1098; #1108; #1100; #1164; #1158; #1089; #1167; #1047; #1072; #1010; #851. On 4, the items that hold other work first: #454 (holds #1062, #1063); #1062; #1063; #1035; #1015; #1092; #1165; #1142; #1101; #1097; #1156; #1138; #1140; #1125; #783; #1157; #359; #631; #346. Out of the lanes: #22, #286, #465, #576, #802, #895, #1086, #1159.
```

## Ranked Owner Decisions

| Rank | Issue / PR | Decision needed | Triage recommendation | Impact |
| ---: | --- | --- | --- | --- |
| 1 | #1143 | Which escalation guards, if any, should change for Alice? | Limit the initial remedy to authorized operator recovery, keep the existing Alice safeguards, and require separate approval for any Alice-side policy change. Evaluate question settlement against recorded operator actions. | Restores operator recovery while preserving the original escalation policy. |
| 2 | #1175 | Confirm typed observation rollout and old-report behavior. | Use optional typed fields with subject-level precedence and a documented legacy fallback. Preserve both new and historical report readability, attributed live evidence and verified transitions. | Unblocks a bounded priority implementation and its compatibility checks. |
| 3 | #1142 | Dispatch a separate code repair if native reproduction identifies one? | Reproduce first. File a scoped unattended repair only when logs and a test isolate the cause. | Avoids guessing at the fix or consuming an MVP host slot. |
| 4 | PR #1162 / #1159 | When should the owner revisit contributor handoff? | Keep contributor ownership while both findings are outstanding. Consider handoff only if the contributor stops work. | Avoids a competing PR in shared report files. |
| 5 | PR #1184 / #1166 | Track the Windows OpenCode login ACL timeout? | Compare the failure with #1166's different ACL test and reproduce under the original Windows suite load. Add the evidence to #1166 if it shares the cause or file a scoped follow-up if it is distinct. | Gives the reported CI failure a home once attributed and keeps the dependency bump review scoped. |
| 6 | #1158 | Decide foreground or background relaunch before changing the default. | Keep operator-visible control of the launcher and settle the foreground/background behavior during design after #1044. | Avoids another recovery handoff that leaves a replacement unlaunched. |
| 7 | #1164 / #1108 | Approve any permissions beyond the agreed narrow read-only start? | Preserve the current investigation hold on #1164 and require explicit consent for interventions. | Keeps sandbox and consultation changes within the approved scope. |
| 8 | #465 | Whether to pursue the remaining cross-harness `ask` request. | Keep outside the lanes with the supported per-launch tool-disable investigation as the next decision. Retain the existing refusal where there is no supported switch. | Keeps completed M3 acceptance and M4 pickup independent of this decision. |
| 9 | PR #1020 | Revisit the hold if a focused planning proposal returns? | Keep the hold and settle scope, the planning role and review before considering a clean issue-linked PR. | Keeps an undefined planning change off the MVP path. |

PR #1020's existing hold carries forward. The current batch proposes no
new milestone step issues and no reopening. The prior post-MVP and
evidence-only dispositions carry forward.

## Next-runs runner plan

**Lane 4 (operator, blocking items first).** Start #454 (holds #1062,
#1063), parallel with Lane 2's #1059. Run #1062 and #1063 once both
prerequisites finish, with #69 readiness for #1063. Follow with #1035
(can share the GitLab host session), #1015, #1092 and #1165 (shared
native Windows Codex session), #1142 (native Windows replay load),
#1101, #1097, #1156 on a qualifying run, #1138 and #1140 (shared IDE
session), #1125, #783, #1157 after #1091, then #359, #631 and #346
as available ride-alongs. No evidence run holds another lane.

**Lane 1 (small + large reviewer).** #1093, #1102, #1171, #1099,
#1118, #1070, #1036, #1040, #1073, #943, #944, #1074, #1028, #1038.
Start the served-guide changes #1093 and #1102 immediately so the
Lane 3 #1107 stall fix and Lane 2 #1175 follow without avoidable delay.
Coordinate later overlapping guide edits with #1036, #1075 and #1091.
#1118 and #1038 support the #1176 log-recipe update.

**Lane 2 (medium + large reviewer).** #1059, #1160, #1168, #1175,
#1154, #1113, #1095, #1096, #1141, #1151, #1161, #1166, #1172,
#1173, #1177, #1050, #1071, #1176, #751, #992, #1045, #1044,
#941, #1007, #745, #733, #757, #899, #774, #689, #684, #300,
#1075, #1046, #981, #506. Keep #1175 next in priority once the guide
prerequisites and #1059's overlapping tool edits finish. Keep #1154
ahead of #1153's grant work, #1173 ahead of #1177's hygiene guard, and
#1172 then #1071 ahead of #1176's workflow port. Keep #1096's replay
fixture edits separate from any fix based on #1142. #1044 can keep its
place. If it shares `replace_agent` edits with #1143, the later PR rebases.

**Lane 3 (strong + large reviewer).** #1107, #1143, #1153, #1139,
#1114, #1091, #1082, #1098, #1108, #1100, #1164, #1158, #1089,
#1167, #1047, #1072, #1010, #851. Start #1107 after #1093 and #1102
on Lane 1. Wait for #1059 before #1143 in shared hub files and for #1154
before #1153 in shared grant code. #1091 follows
#1175 where guides overlap, #1158 waits for #1044, and #1089 waits
for #1160 in launcher supervision. Condition any #1143 authority
change on the owner decision. Keep investigation-needed items in
place until their labels are removed.

Checked the lane order by hand against the stated priorities. #454
and #1059 are the first eligible picks in their lanes. Lane 1 guide
fixes #1093 and #1102 precede #1107, and that guide edit precedes #1175.
Lower-priority work can use an idle lane during those waits if it does
not contend for the priority work's files. The two remaining M6 live runs follow the blocking MVP work,
and no operator evidence is required for the new Lane 1–3 work.

## Trial 2 notes

The clarified backlog/date split, overlapping label sets and literal
attribution placeholder worked. Rebuilding the roadmap still required
explicit fence newline handling and manually checking that the track
summaries, lane order and cross-lane waits agree. The checker verifies
active issue state and uniqueness. Review still has to verify ordering,
placement and shared-file contention.

This procedure is ready for an opt-in Phase 2 trial after independent
review of this proposal and owner confirmation of Trial 2's application.
Use a small batch and the explicit Phase 2 / #408 authorization, and
exercise the documented fresh reads and stale-roadmap stop. This trial
authorizes no live triage mutations.
