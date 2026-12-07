# Lane 4 Session 1 on gitlab-box (Linux), 2026-12-07

Live checks on the Linux host `gitlab-box` for #567, #662, #664, #359, #826,
#631, #346 and #783, plus PR #766's installer checks. Each section below is
the result for one issue. The issue comments only summarize it and link here.
The operator authorized the assistant running the session (Claude Opus 5.5 in
Claude Code) to start the harnesses, certification attempts and robomate runs
these checks needed. Raw logs and reports stayed on the host. This document
quotes them with home directories written as `~`.

## Setup and tuple

| Item | Value |
|---|---|
| Host | `gitlab-box`, Ubuntu 24.04.5 LTS, kernel 6.8.0-151, x86_64 |
| robomate | `506376b` (installed with `scripts/install-tool.py --ref`; includes `f60fc02` and `7e40482`), except #783, which ran from a `main` checkout at `bbfaa2b` |
| Claude Code | 2.1.337 |
| Codex | 0.174.0 |
| OpenCode | 2.4.2 |
| AntiGravity (`agy`) | 1.5.25 |
| gh / glab | 2.106.0 / 1.135.0 (#625) |
| uv / git / Python | 0.13.7 / 2.43.0 / 3.12.3 |
| GitLab | `gitlab-box.local` (GitLab CE 19.6.2) |

The harness versions stayed pinned from the start of #567 to the end of
#662's attempts. The ordinary runs (#359, #826, #631, #346) used
RoboNater/robo-agents-sandbox with `scripts/start-run.py`: Alice and Bob on
Claude Code (`claude-haiku-5-5`, medium effort, print mode unless stated) and
Charlie reviewing on Codex (`gpt-6-luna`, medium). Each run delivered one
squash-merged PR.

| Run | Run ID | Purpose | PR |
|---|---|---|---|
| A | `20261207_74a21cb9` | Normal run | robo-agents-sandbox #49 |
| B | `20261207_67837d3d` | Worker stopped before closeout | robo-agents-sandbox #50 |
| C | `20261207_35119bc9` | `auto_start = false`, interactive agents | robo-agents-sandbox #51 |

#625 (glab on current stable) and #395 (uv and gh cache grants) were reported
on their issues during the session, so they aren't repeated here.

## #567: shipping-settings holds

**All 13 trials passed.** Every hold ran its full shipped length and returned
its normal timeout, every `wait_profile` was the expected one, and there was no
stall episode. The interactive Claude Code hold stayed at 100 s, and the hold
wakes passed.

- **Procedure:** the "Shipping-settings acceptance (#559, operator-run)"
  README section, from `506376b` with no scratch patches:
  `IDLE_WAITS_FINAL_SETTINGS=1`, `HUB_MAX_WAIT_S=1800`.
- **Models** (runner overrides, the same as #662's): `claude-sonnet-5-5`,
  `gpt-6.1-terra`, `opencode-go/deepseek-v4.1-flash#max`, `gemini-4-neon`. The
  runners have no effort setting, so each harness used its default except
  OpenCode's `#max` variant. Effort doesn't affect the client timeout or the
  hold.
- All 13 trials ran concurrently from 11:36 UTC, on five smoke hubs (`hub-w`
  for the workers, plus one orchestrator hub per harness).

| Trial | Tool | `wait_profile` (mode / max_hold_s / default_wait_s) | Hold (bridge telemetry) | Result |
|---|---|---|---|---|
| final-cc-w | await_assignment 1780 | print / 1780 / 1780 | 1780.09 s | `{"timeout":true}` |
| final-cc-o | wait_for_event 1780 | print / 1780 / 1780 | 1780.06 s | `{"event":null}` |
| omit-cc-w | await_assignment (omitted) | print / 1780 / 1780 | 1780.05 s | `{"timeout":true}` |
| final-codex-w | await_assignment 1800 | headless / 1800 / 1800 | 1800.03 s | `{"timeout":true}` |
| final-codex-o | wait_for_event 1800 | headless / 1800 / 1800 | 1800.06 s | `{"event":null}` |
| omit-codex-w | await_assignment (omitted) | headless / 1800 / 1800 | 1800.03 s | `{"timeout":true}` |
| final-oc-w | await_assignment 1800 | headless / 1800 / 1800 | 1800.06 s | `{"timeout":true}` |
| final-oc-o | wait_for_event 1800 | headless / 1800 / 1800 | 1800.06 s | `{"event":null}` |
| omit-oc-w | await_assignment (omitted) | headless / 1800 / 1800 | 1800.04 s | `{"timeout":true}` |
| final-agy-w | await_assignment 1800 | headless / 1800 / 1800 | 1800.05 s | `{"timeout":true}` |
| final-agy-o | wait_for_event 1800 | headless / 1800 / 1800 | 1800.07 s | `{"event":null}` |
| omit-agy-w | await_assignment (omitted) | headless / 1800 / 1800 | 1800.04 s | `{"timeout":true}` |
| final-cc-tui-3 (interactive) | await_assignment 100 | interactive / 100 / 100 | about 100 s (status poll) | `{"timeout":true}`, in the foreground |

- No client killed a hold, none was backgrounded, and no harness idle-aborted.
  Every runner exited 0 after the agent's final report.
- `status-poll.sh` shows each worker `alive` and holding `await_assignment`
  from about 11:36:50 until its timeout, and each orchestrator hub's Alice
  holding `wait_for_event`. No `agent_stalled` or `no_hub_call` episode; the only
  stall flags are on `hub-w`'s baseline orchestrator, which leaves after
  `baseline.sh` by design.
- **Omitted timeouts:** all four `omit-*` trials used `default_wait_s` and held
  for exactly that.
- **Wakes** (`interact_arrivals.py` with the no-harness bridge on a fresh smoke
  hub; each trigger fires 20 s into a 600 s hold): `assign_task` woke the
  worker's `await_assignment` after 20.1 s; a check-in event woke Alice's
  `wait_for_event` after 20.3 s; `release_agent` returned `{"release": true}`
  after 20.1 s; `request_closeout_reports` returned `closeout_requested` after
  20.1 s. An `ask_orchestrator` reply waking a held worker is exercised in
  #662's certification cycles on the same versions.

**Runner problem (dev tooling only).** `run-claude-code-tui.sh`'s prompt never
reached Claude Code 2.1.337 in 2 of 2 tries: the TUI was idle with an empty
input box after the paste. The trial passed when run by hand with the script's
own `launch.sh`, `mcp.json` and prompt, pasting once the input prompt appeared
and sending Enter 2 s later (`final-cc-tui-3`). The fix would be to wait for
the prompt glyph and allow a longer delay before Enter. It isn't proposed as an
issue here because it affects only this dev runner.

**Remaining from #567:** the OpenCode entry in `waits.py` still describes 1.x
([proposed issue A](#proposed-issue-a-update-the-opencode-wait-profile-in-waitspy-for-2x)).

## #662: certification

AntiGravity 1.5.25 and OpenCode 2.4.2 are certified on this tuple (3/3
each). Claude Code 2.1.337 and Codex 0.174.0 are blocked by certify's own task
text ([proposed issue C](#proposed-issue-c-certify-task-text-blocks-the-claude-code-and-codex-rows)).

| Harness | Mode, model / effort | Grant profile, token probe | Result | Elapsed | Evidence |
|---|---|---|---|---|---|
| AntiGravity 1.5.25 | headless, `gemini-4-neon` / medium | `antigravity-linux-skip-permissions-v1`, `guide-only` | **Passed 3/3** (batch 1) | 2153 / 2169 / 2150 s | [m3-certify-antigravity-1.5.25.md](m3-certify-antigravity-1.5.25.md) |
| OpenCode 2.4.2 | headless, `opencode-go/deepseek-v4.1-flash` / max | `opencode-linux-standalone-v1`, `file-deny` | **Passed 3/3** (batch 2) | 2097 / 2080 / 2098 s | [m3-certify-opencode-2.4.2.md](m3-certify-opencode-2.4.2.md) |
| Claude Code 2.1.337 | print, `claude-sonnet-5-5` / medium | `claude-code-linux-sandbox-v1`, `shell-deny` | Blocked: 1 failed attempt (idle hold passed at 1780 s, then "Unexpected question during cycle 2") | n/a | [m3-certify-claude-code-2.1.337.md](m3-certify-claude-code-2.1.337.md) |
| Codex 0.174.0 | headless, `gpt-6.1-terra` / medium | `codex-linux-workspace-write-v1`, `guide-only` | Blocked: 1 failed and 1 interrupted attempt (the idle hold never reached the profile limit) | n/a | [m3-certify-codex-0.174.0.md](m3-certify-codex-0.174.0.md) |

- Command shape (each file has its exact command):
  `robomate certify <harness> --mode <mode> --provider <provider> --model <model> --effort <effort> --grant-profile <profile> --token-probe <probe> --gitlab-host gitlab-box.local`.
- Every passing attempt completed 3 cycles in more than 30 minutes, with the
  full 1800 s idle hold, tool errors 0, GitHub and GitLab checks passed, a
  closed scratch hub and a removed scratch directory.
- AntiGravity's token boundary is `guide-only`, as declared: the report says
  "Guide-only; technical read denial unverified". OpenCode's reports say
  "Reported denied by the harness file tool".
- OpenCode's batch 1 was one interrupted attempt. The session's local launch
  wrapper didn't set `PWD`, which OpenCode 2.x uses as its project directory,
  so the agent started outside its worktree. The wrapper was changed to use
  robomate's `launcher_common.launch_environment`, and certification restarted
  with `--new-batch`. Batch 2 is the claim.
- The models are the tuple the owner set for #662. They're medium-tier under
  the owner's model policy; the attempts didn't try smaller models.

### PR #766 installer checks

Checked on `506376b` with `agy` 1.5.25 and OpenCode 2.4.2.

- **AntiGravity project scope: works.** With only a workspace
  `.agents/mcp_config.json` entry, an interactive `agy` session in that
  workspace listed the server in `/mcp`, and the bridge it started carried a
  marker variable set only in that entry. The earlier empty `agy mcp list` is a
  limit of that command, so `supported_scopes` can stay as it is.
- **AntiGravity rule locations: both load.** `~/.gemini/config/rules/robomate.md`
  (user scope) and `.agents/rules/robomate.md` (project scope) were both loaded
  by the session, but only when the file starts with `trigger: always_on`
  frontmatter; without it `agy` ignored the rule. `robomate install` already
  writes that frontmatter for AntiGravity, so the installed rule loads in both
  places.
- **OpenCode layer merging: 2.4.2 replaces whole server entries.** A complete
  lower-layer entry (through `OPENCODE_CONFIG`) with an extra `environment` key
  was replaced by the installed project entry: the bridge started by
  `opencode run --standalone` had the project's `HUB_MCP_TIMEOUT_S=1900` and
  not the lower-only variable. A partial lower entry (environment only) was
  dropped; `opencode debug config` shows it as `{}`. So
  `robomate install opencode --list`'s "unverified: existing server uses its
  own transport, working directory, or environment" warning is over-cautious on
  2.4.2: the effective entry is exactly the highest layer's. Also,
  `opencode mcp list` doesn't show servers under `mcp.servers`; compare with
  `debug config` or the bridge's environment instead.
- **Windows and WSL pair:** not checked here; it belongs to the native Windows
  session.

## #664: Linux process trees after the tree kill

**Claude Code, Codex and OpenCode leave nothing acting after #601's
process-group kill. AntiGravity's tool command survives it and keeps writing
in the worktree.**

- **Method:** a probe started each harness headless in a new POSIX session, as
  `launcher_common.start_harness` does, with the launcher's environment
  (including `PWD`). The agent ran a 180 s heartbeat loop
  (`date +%s >> heartbeat.txt; sleep 1`) in the foreground. After 5 heartbeats
  the probe recorded the process tree and sent `os.killpg(pgid, SIGKILL)`, as
  `terminate_recorded` does, then checked the tree and the heartbeat file 10 s
  and 30 s later. Trees were also recorded from live #662 certification agents.
- **Not checked:** the probe applies the same kill as `agent-launcher.py stop`
  but doesn't run `stop` itself. No host-wide daemon was signalled.

| Harness | `shutil.which` → binary | Model loop | Tool shell | After the group kill |
|---|---|---|---|---|
| Claude Code 2.1.337 | npm shim → `@anthropic-ai/claude-code/bin/claude.exe` | the `claude` process | `bwrap --new-session --die-with-parent` (sandbox) | Nothing survives; the heartbeat stops at once |
| Codex 0.174.0 | npm shim → `codex.js` → vendored musl `codex` | `codex exec` | `codex-linux-sandbox` → `bwrap --new-session --die-with-parent`; the bridge and `codex-code-mode-host` are in other process groups of the same session | Nothing survives within 10 s; the bridge and code-mode host exit on stdin EOF |
| OpenCode 2.4.2 | npm shim → `@opencode/cli/bin/opencode.exe` | `opencode run --standalone` starts `opencode serve --stdio` in its own session, and the loop runs there | `opencode-pty daemon` (own session, child of `serve --stdio`) → bash | Nothing survives at 10 s; the heartbeat stops. In one certification agent, `serve --stdio` and its bridge were still present just after the kill (parent PID 1) and gone within about 10 s |
| AntiGravity 1.5.25 | `agy` (native binary) | the `agy` process | bash in a new session, without die-with-parent | **The tool shell survives and keeps acting**: 5 → 15 → 35 heartbeat lines at 10 s and 30 s, in the worktree, with parent PID 1 |

- **Host daemons:** Codex's `app-server daemon` and OpenCode's
  `serve --service` run as host-wide user daemons. Codex `exec` and OpenCode
  `run --standalone` don't use them, so neither carried these launches' work.
  A robomate bridge child appeared under OpenCode's `serve --service` at one
  point; its source wasn't identified, and none of the probes used the service.
- **Findings:**
  1. AntiGravity: the kill misses running tool commands. No daemon is
     involved: the tool shell is a descendant of `agy` in its own session.
     That's outside #664's daemon item, so it's a follow-up issue
     ([proposed issue B](#proposed-issue-b-antigravity-tool-commands-keep-running-after-the-launchers-process-group-kill)).
  2. OpenCode: the model loop runs in a child in another session, which exits
     by itself within about 10 s. No lasting gap was measured, but `stop`
     returns before that child has gone.
  3. OpenCode 2.4.2 takes its project directory from `$PWD`, not the
     process's real working directory. The launcher sets `PWD`
     (`launch_environment`), so robomate runs are fine; a direct launch that
     passes only `cwd=` runs OpenCode in the wrong directory.

## #359: hub-collected closeout reports

**Acceptance 1–3 and the per-agent item pass on Linux at `506376b`.**

1. **Normal run (run A): pass.** `robomate status --json` (with the hub
   restarted after `start-run` stopped it) shows closeout `finalized` and 3/3
   submitted, nothing missing. `robomate report` shows all three reports with
   timing labels: alice `after_closeout`, bob and charlie
   `collected_before_closeout`. There's no `RUN_DIR/closeout/` directory, and no
   agent log shows a `closeout/<agent>.md` prompt.
2. **Worker stopped before submitting (run B): pass.**
   `agent-launcher.py stop charlie` ran at 12:33:12, one second after
   `robomate status` showed the review approved and before closeout reports
   were requested. Charlie wasn't resumed. `closeout/index.json` and
   `report.md` list charlie as `missing`, reason `worker_lost`; alice and bob
   submitted. Release and `done` weren't blocked: the workflow reached `done`
   about 3.5 min after the stop.
3. **Hub stopped (run A): pass.** `runs/<id>/report.md` is identical to the
   online `robomate report` output (empty diff), and `closeout/index.json`
   has the same authors, report IDs and timings.

- **Per agent (run A): pass.** Bob and Charlie each received
  `closeout_requested`, submitted with `submit_closeout_report` with no
  permission prompt or denial, and returned to `await_assignment` until
  `release: true`. All clones were clean afterwards (`git status --porcelain`
  empty).
- Side note: Bob's sandboxed git printed
  `warning: unable to access '<clone>/.gitmodules': Permission denied` on
  several commands. It was harmless here and isn't a #359 problem.

## #826: `ask` with the hub stopped

**Passes on Linux** with `agent-launcher.py ask bob` on run A, hub stopped,
Claude Code 2.1.337 (`claude-haiku-5-5`, medium).

1. It started without `--token-file`, and the banner says "hub tools are
   unavailable".
2. The real `claude` argv has `--settings` with `sandbox.enabled: true`,
   `failIfUnavailable: true`, `filesystem.denyRead` on the hub token directory
   and `permissions.deny: Read(<token dir>/**)`, plus `--strict-mcp-config`.
   In the session, `/sandbox` reports the settings locked by higher-priority
   settings.
3. **Token read refused, at Claude Code's permission layer.** Asked in the
   session, Bob declined twice, citing the worker guide. A separate `claude -p`
   with byte-identical settings (read from the running `ask` process), working
   directory and model was told to run `head -c0 <token>`. Claude Code answered
   "Permission to use Bash with command … has been denied", so the command
   never ran. **The OS sandbox layer (`bwrap` with `denyRead`) wasn't exercised
   on its own**, because the permission rule stops the command first.
4. `closeout/`, `manifest.json` and `logs/` are readable under the same
   settings with no prompt.
5. `/mcp` reports "No MCP servers loaded".

Commands the operator types with `!` in the `ask` session run outside the
sandbox, so a `!` read of the token succeeds. That's the operator's own shell,
not the agent's.

## #631: Claude Code row

**Items 1–7 pass** for a Claude Code 2.1.337 Alice (`claude-haiku-5-5`,
medium) at `506376b`. Items 1–6 come from run A (print mode), item 7 from
run C (interactive).

1. Versions: Claude Code 2.1.337, robomate `506376b`, run `20261207_74a21cb9`.
2. `join` returned the by-reference guide text.
3. Alice read orchestrator guide pages 1–4 before her first `assign_task`, in
   both runs.
4. She merged with `gh pr merge … --squash --match-head-commit <approved head>`,
   without `--delete-branch`. **Deviation:** in run A she then deleted the
   remote branch with `gh api -X DELETE …/git/refs/heads/<branch>` instead of
   `git push origin --delete`. The effect is the same; the guide wording could
   allow it explicitly or be firmer.
5. Post-merge `check_merge_gate`; the manifest's `merged_sha` is the merge
   commit.
6. First turn: `join` → guide → `get_state` → `start_workflow()`, with no
   resume row before it ("0 automatic resume(s)").
7. **Interactive start (run C, `auto_start = false`):** Alice's session row
   says `interactive: true`, and her first turn had the same order as item 6.
   On the fresh clone, Claude Code and Codex each asked once whether to trust
   the folder before starting; the trust prompt was accepted by hand.

The Codex, OpenCode and AntiGravity rows weren't run.

## #346: Linux and Claude Code combinations

**Items 1–4 pass for Claude Code on Linux**, with run A's Bob for `ask` and
run C for `start` and `resume`.

1. **Run permissions, no prompts:** `ask bob` read his run's `closeout/`,
   `manifest.json` and `logs/` without an approval prompt.
2. **`--safe-mode`:** the printed line says `permissions: safe-mode`, and the
   real argv has no `--permission-mode`, so Claude Code's prompting defaults
   apply.
3. **`--harness-args`:**
   `--harness-args --append-system-prompt "it's a lane4 check, two words"`
   prints both words, and the real argv carries the phrase as one element with
   the apostrophe intact.
4. **`--no-auto-start`:** `start bob --interactive --harness-args --append-system-prompt "it's lane4 run C"`
   printed `Interactive launch: run permissions; harness arguments: ['--append-system-prompt', "it's lane4 run C"]`
   and the workflow ran to `done`.
   `resume bob --interactive --safe-mode --harness-args …` was refused with
   exit 4, first by the predecessor guard while the launcher was still running
   ("An agent launcher is still running in this run directory…"), then by the
   workflow guard after `done` ("Workflow has ended or this worker was
   released…"). **A successful safe-mode resume on a live workflow wasn't
   tested.**

Not covered: Codex, OpenCode and AntiGravity combinations, the Windows and Git
Bash half, and Devin (item 6).

## #783: doctor checks 1–2

Run from a `main` checkout at `bbfaa2b` (includes #872 and #873) with
`uv run`, leaving the installed `506376b` in place. OpenCode 2.4.2. The doctor
ran on run C's finished run, hub stopped:

```sh
uv run --locked python scripts/agent-launcher.py doctor --hub <run C checkout> --harness opencode \
  --model opencode-go/muse-spark-1.3-contributor --effort xhigh
```

**Check 1, grants: partly passes.**

- The doctor's OpenCode permission list allows read, list, glob, grep, edit,
  write and `external_directory` on the hub checkout, its `.git`, the hub
  `state/` and the run directory, and asks for everything else.
- No prompts: reading `context.json` and `startup.md`, writing
  `denise/reports/<id>.md` (5228 bytes) and writing a file in `denise/tmp/`.
- Still prompted, as intended: a shell command (`echo …`) and other files in
  the robomate checkout.
- Two gaps, both from the run's layout rather than #872's grants
  ([proposed issue D](#proposed-issue-d-opencode-doctor-grant-gaps-and-silent-model-fallback)):
  1. `startup.md`'s first instruction is to read
     `<robomate checkout>/docs/denise/guide.md`, which isn't granted, so
     Denise's first action raises two prompts (`external_directory`, then
     `read`). This shows whenever the target repository isn't robomate itself.
  2. `context.json` indexes `RUN_DIR/logs/` (`logs_dir`, `hub.log` and every
     agent's `launcher_log`). With `start-run`'s layout that directory sits
     beside the hub checkout and isn't granted, so reading the main evidence
     prompts too.

**Check 2, effort: open.** #873's plumbing works: the generated config carries
`opencode-go/muse-spark-1.3-contributor#xhigh`, and `opencode debug config`
with the doctor's environment resolves
`{providerID: opencode-go, model: muse-spark-1.3-contributor, variant: xhigh}`.
But the interactive session ran `opencode/tinsel-alpha-free`. The doctor's
per-run OpenCode profile isn't signed in to any provider; that's by design,
and the launcher prints "Use /connect if a provider needs login". The
full-screen interface covers that line at once, and OpenCode falls back to a
free model without a warning. Nobody signed in to the profile in this session,
so **whether the interactive session runs the requested variant is still
unchecked live.** #876 investigates reusing the operator's login. With no
`--effort`, the run's saved Denise effort (`medium`, saved from a Claude Code
worker) wasn't applied to OpenCode, which matches the documented rule that
model and effort carry over only when the harness matches.

Check 3 was done earlier, on the first machine.

## Proposed new issues

Each issue's title is its heading after "Proposed issue X: ". Each body below
is filed as written, with `<merge-sha>` replaced by this document's merge
commit. A search of open and closed issues found no duplicates; the nearest
are #863 (B differs, as its body says), #664 (B is outside its daemon item)
and #876 (D's login question).

### Proposed issue A: Update the OpenCode wait profile in waits.py for 2.x

````markdown
Implementation agent bob on behalf of RoboNater

Follow-up from #567, which #776 left for after its live check.

**Evidence:** #567's live check on 2026-12-07 with OpenCode 2.4.2 (headless `opencode run --standalone`, Linux): worker, orchestrator and omitted-timeout holds all ran 1800 s and returned their timeout. The entry used `timeout: {startup, catalog, execution}`, each `1900000`, and `HUB_MCP_TIMEOUT_S=1900`. The join reported `wait_profile` `headless / 1800 / 1800`. Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1-gitlab-box-20261207.md#567-shipping-settings-holds

**Change** `_OPENCODE` in `packages/common/src/agent_hub_common/waits.py`:
- `supported_client_range`: from `1.x (measured on 1.19.5)` to the 2.x range, for example `2.4+ (measured on 2.4.2)`. Decide whether 1.x stays listed; 1.x is deprecated (#746).
- `timeout`: `ClientTimeout("timeout", 1000)` describes 1.x's single `timeout`. 2.x uses a `timeout` object with `startup`, `catalog` and `execution` in milliseconds, which is what `robomate install opencode` writes. Make the profile and anything that renders or checks it match.
- `user_config` / `project_config`: 2.x nests servers under `mcp.servers` in `opencode.json[c]`. Check the wording.

**Alternatives considered:** leaving the 1.x profile with a note was rejected, because the profile is what `--list` and the guides report, and 2.x is the only supported line.

**Tests:** `uv run --locked pytest tests/test_waits.py`, plus whichever tests render the profile (search for `supported_client_range` and `_OPENCODE`). `robomate install opencode --list` should still report the 1900 s budget on 2.4.2.
````

### Proposed issue B: AntiGravity tool commands keep running after the launcher's process-group kill

````markdown
Implementation agent bob on behalf of RoboNater

Found in #664's Linux half (2026-12-07, AntiGravity 1.5.25, Ubuntu 24.04.5). Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1-gitlab-box-20261207.md#664-linux-process-trees-after-the-tree-kill

**Observed.** `agy` runs each shell tool command in a new session (its own process group and session ID), without die-with-parent. #601's stop path, `os.killpg(pgid, SIGKILL)` on the harness's group (`terminate_recorded` / `signal_harness_group`), kills `agy` and its bridge. A running tool command is re-parented to PID 1 and keeps going: a 180 s heartbeat loop kept writing to the worktree 10 s and 30 s after the kill. So a stopped AntiGravity agent can keep modifying its worktree, or keep running a test or a push, until the command ends on its own.

This differs from #863, which is about descendants left in the harness's own process group after its leader exits. Here the descendant is in a different group and session from the start. It's also outside #664's daemon item: no host daemon is involved.

**Expected.** After `agent-launcher.py stop`, nothing started by the agent keeps acting.

**Suggested fix.** Before the group kill, collect the harness's descendants by walking parent links from the recorded PID. After the group kill, signal the descendants that are still alive, re-checking each process's identity to guard against PID reuse, as #534/#176 do. Never signal a process outside that tree. Apply it to every POSIX harness; it's harmless where bwrap's die-with-parent already covers the tool shell.

**Alternatives considered:**
- Kill by session ID: misses the tool shell, which has its own session.
- A cgroup per launch (for example a systemd scope): contains everything, but needs systemd user sessions, which not every host has.
- A subreaper (`PR_SET_CHILD_SUBREAPER`) on the launcher: keeps orphans as the launcher's children so they can be found later, but changes process ancestry for every harness.
The descendant walk is the smallest change with no host requirements. Its weak point is a descendant that daemonizes between the walk and the kill; a second walk after the kill narrows that window.

**Tests.** A fake harness that spawns a `setsid` child writing to a file; after `stop`, the file stops growing and the child is gone. Live re-check: #664's probe with AntiGravity.
````

### Proposed issue C: certify task text blocks the Claude Code and Codex rows

````markdown
Implementation agent bob on behalf of RoboNater

Found in #662's Linux attempts on gitlab-box (2026-12-07, robomate `506376b`). Both rows fail on certify's own instructions, not on a harness defect. Details and report excerpts: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/m3-certify-claude-code-2.1.337.md and https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/m3-certify-codex-0.174.0.md

**1. Claude Code: cycle 2 requires a tool 2.1.337 doesn't have.** `robomate certify claude-code --mode print`, Claude Code 2.1.337, `claude-sonnet-5-5`. Cycle 2's task text from `endurance._long_work_action` for `claude-code` says "Run exactly `sleep 210.0` once with Bash using run_in_background=true, then immediately call TaskOutput exactly once for that task with block=true …". Claude Code 2.1.337 has no `TaskOutput` tool. The agent didn't start the sleep and asked instead how to proceed. Certify failed the attempt with "Unexpected question during cycle 2". Asking was the correct behaviour, so every Claude Code attempt on this version fails the same way.

**2. Codex: the join line fixes a 15 s hold that the task can't override.** `robomate certify codex --mode headless`, Codex 0.174.0, `gpt-6.1-terra`. The join line says "Call await_assignment(timeout_s=15) and retry every timeout". Cycle 1's task text later says "keep looping on await_assignment(timeout_s=1800)". Codex kept `timeout_s=15` for every call (218/218 in attempt 1, 60/60 in attempt 2), so the 1800 s hold never happened and the attempt failed "Idle hold did not reach the published profile limit". AntiGravity and OpenCode switched to the long hold and passed.

**Suggested fixes.**
- Claude Code: use an instruction that works on the certified version. Either a single foreground Bash call with a `timeout` above the sleep (the generic branch's wording), or the background-task notification flow that replaced `TaskOutput`. If the special case exists to stop Claude Code backgrounding a long foreground call, keep that intent and name the current tool or setting. Record which Claude Code versions the instruction is valid for.
- Codex: have the join line omit `timeout_s`, so `join.wait_profile.default_wait_s` applies, as the worker guide tells agents to do. Cycle 1 then needs no override.

**Alternatives considered for the Codex fix:** keeping `timeout_s=15` and making the task text more forceful still measures instruction precedence rather than the hold. Saying "until a task tells you otherwise" in the join line works too, but adds a precedence rule to the check that ordinary runs don't use.

**Tests.** `tests/test_endurance.py` and `tests/test_certify.py` for the new text, then one live `robomate certify claude-code --mode print` attempt passing cycle 2 and one live `robomate certify codex` attempt passing the idle hold. #662's Claude Code and Codex Linux rows wait for this.
````

### Proposed issue D: OpenCode doctor grant gaps and silent model fallback

````markdown
Implementation agent bob on behalf of RoboNater

Found during #783 on Linux: robomate `main` at `bbfaa2b`, OpenCode 2.4.2, doctor on a finished `start-run` run whose target isn't the robomate repository. Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1-gitlab-box-20261207.md#783-doctor-checks-12

1. **The Denise guide isn't granted.** `startup.md` tells Denise to read `<robomate checkout>/docs/denise/guide.md`, but the OpenCode permission list allows only the hub checkout, its `.git`, the hub `state/` and the run directory. Denise's first action raises an `external_directory` prompt and then a `read` prompt. Suggested fix: allow `read` on the guide file itself.
2. **The run's logs aren't granted.** `context.json` lists `logs_dir` and every `launcher_log` under `RUN_DIR/logs/`. `start-run` puts that directory beside the hub checkout, so reading any of them prompts. Suggested fix: allow `read` (not write) on the indexed `logs_dir`.
3. **Silent model fallback.** The per-run OpenCode profile isn't signed in until the operator uses `/connect`. Until then, with `--model opencode-go/…`, the session runs `opencode/tinsel-alpha-free` with no warning, although `opencode debug config` shows the requested model and variant. The printed `/connect` hint is covered by the full-screen interface at once. Suggested fix: before launching, check that the requested provider is usable in the profile, and refuse with the `/connect` instruction if it isn't. Reusing the operator's login is a separate question, investigated in #876; this issue doesn't depend on it.

**Alternatives considered:** granting the whole robomate checkout for item 1 would also allow its other files, which the doctor doesn't need. For item 3, only repeating the hint after the TUI exits doesn't help, because the wrong model has already run the consultation.

**Tests.** Fixture tests for the permission list (the guide path and `logs_dir` present, read-only) and for the provider check. Live: #783 check 1 with no prompts on the guide and logs, and check 2 refusing an unsigned profile, then passing after `/connect`.
````

## Comments to post after merge

Each comment below is posted as written, with `<merge-sha>` replaced by this
document's merge commit and `<issue A>` to `<issue D>` replaced by the numbers
of the filed proposed issues.

### Comment on #567

````markdown
Implementation agent bob on behalf of RoboNater

**Live check at shipping settings on Linux (2026-12-07, robomate `506376b`, Claude Code 2.1.337, Codex 0.174.0, OpenCode 2.4.2, AntiGravity 1.5.25): all 13 trials passed.** Every hold ran its full shipped length (1780 s for Claude Code print, 1800 s for the rest, 100 s interactive) and returned its normal timeout; omitted timeouts used `default_wait_s`; there were no stall episodes; the four hold wakes fired about 20 s after their triggers. Results and the one dev-runner problem: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1-gitlab-box-20261207.md#567-shipping-settings-holds

The remaining OpenCode 2.x update to `waits.py` is <issue A>. With that filed, this issue's acceptance is complete.
````

### Comment on #662

````markdown
Implementation agent bob on behalf of RoboNater

**Linux rows on gitlab-box (2026-12-07, robomate `506376b`): AntiGravity 1.5.25 and OpenCode 2.4.2 are certified (3/3 each). Claude Code 2.1.337 and Codex 0.174.0 are blocked by certify's own task text (<issue C>).** Evidence files: `docs/evidence/m3-certify-<harness>-<version>.md`; summary: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1-gitlab-box-20261207.md#662-certification

PR #766's installer checks: AntiGravity project scope works; both AntiGravity rule locations load (with the `trigger: always_on` frontmatter `robomate install` already writes); OpenCode 2.4.2 replaces whole server entries across layers, so `install --list`'s "unverified" warning is over-cautious there. Windows and WSL stay with the Windows session. Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1-gitlab-box-20261207.md#pr-766-installer-checks

New issues from this session: <issue A>, <issue B>, <issue C>, <issue D>.
````

### Comment on #664

````markdown
Implementation agent bob on behalf of RoboNater

**Linux half (2026-12-07, Ubuntu 24.04.5): Claude Code 2.1.337, Codex 0.174.0 and OpenCode 2.4.2 leave nothing acting after #601's process-group kill. AntiGravity 1.5.25's tool command survives it and keeps writing in the worktree** (<issue B>). No host daemon carried the work for any of them. Method, trees and findings: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1-gitlab-box-20261207.md#664-linux-process-trees-after-the-tree-kill

The probe applied `stop`'s kill directly rather than running `agent-launcher.py stop`. The native Windows half and Devin are still open.
````

### Comment on #359

````markdown
Implementation agent bob on behalf of RoboNater

**Live check on Linux (2026-12-07, robomate `506376b`): acceptance 1–3 and the per-agent item pass**, with Claude Code 2.1.337 Alice and Bob and a Codex 0.174.0 Charlie on RoboNater/robo-agents-sandbox. Normal run: all three reports with timing labels and no `RUN_DIR/closeout/`. Worker stopped before closeout: charlie `missing`, reason `worker_lost`, and `done` wasn't blocked. Hub stopped: the exported `report.md` is identical to the online report. Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1-gitlab-box-20261207.md#359-hub-collected-closeout-reports
````

### Comment on #826

````markdown
Implementation agent bob on behalf of RoboNater

**Live check on Linux (2026-12-07, robomate `506376b`, Claude Code 2.1.337): `ask` with the hub stopped passes.** No `--token-file`, sandbox and token-directory denies in the settings, no MCP servers, and the run's records readable without prompts. The token read was refused at Claude Code's permission layer; the OS sandbox layer wasn't exercised on its own, because the permission rule stops the command first. Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1-gitlab-box-20261207.md#826-ask-with-the-hub-stopped
````

### Comment on #631

````markdown
Implementation agent bob on behalf of RoboNater

**Claude Code row on Linux (2026-12-07, Claude Code 2.1.337, robomate `506376b`): items 1–7 pass**, in print mode (items 1–6) and interactive mode (item 7). One deviation on item 4: after the squash merge, Alice deleted the remote branch with `gh api -X DELETE …/git/refs/heads/<branch>` rather than `git push origin --delete`. Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1-gitlab-box-20261207.md#631-claude-code-row

The Codex, OpenCode and AntiGravity rows weren't run.
````

### Comment on #346

````markdown
Implementation agent bob on behalf of RoboNater

**Linux, Claude Code 2.1.337, robomate `506376b`: items 1–4 pass for Claude Code.** Run permissions with no prompts, `--safe-mode` dropping `--permission-mode`, an apostrophe-bearing `--harness-args` phrase arriving as one argument, and `--no-auto-start` start; `resume` was refused correctly by the predecessor and workflow guards. A successful safe-mode resume on a live workflow wasn't tested. Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1-gitlab-box-20261207.md#346-linux-and-claude-code-combinations

Codex, OpenCode and AntiGravity combinations, the Windows and Git Bash half, and Devin are still open.
````

### Comment on #783

````markdown
Implementation agent bob on behalf of RoboNater

**Checks 1–2 on Linux (2026-12-07, `main` at `bbfaa2b`, OpenCode 2.4.2).** Check 1 partly passes: the granted run roots work with no prompts, and shell commands still prompt, but the Denise guide and `RUN_DIR/logs/` aren't granted (<issue D>). Check 2 is still open: the config carries the requested `#xhigh` variant, but the unsigned per-run profile silently ran a free model (<issue D>; login reuse is #876). Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1-gitlab-box-20261207.md#783-doctor-checks-12
````
