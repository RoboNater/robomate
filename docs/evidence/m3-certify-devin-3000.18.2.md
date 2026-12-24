# M3 evidence: Devin CLI 3000.18.2 (Linux) and 3000.11.3 (native Windows)

Lane 4 run for #663 and #235, 2026-12-22, driven by an assistant session the operator started. **Status: one live certification attempt, which passed (1 of the 3 required). This is not a certification claim**, which needs three passing attempts on one tuple.

## Hosts and versions

- Linux: Ubuntu 24.04.2 LTS under WSL2, kernel 6.18.58.1, x86_64. robomate 0.4.0 at `f567972a9e838304452962b6e223cecbf443b643`. gh 2.96.0, glab 1.36.0, uv 0.13.0, git 2.43.0, Python 3.12.3.
- Native Windows: 10.0.26300, PowerShell 7.6.11 and Windows PowerShell 5.1. robomate bridge 0.4.0 at `78797a43f76070a9f1fb625ff35a90bb52f9faf8`.
- Devin on Linux updated itself from 3000.17.27 to 3000.18.2 during the session. Each result below names the version it ran on. Later runs used a pinned 3000.18.2 binary.
- The account is on the free plan. `swe-2-flash-medium` and `swe-1.6-slow` work; `swe-2-flash-high` was refused with an upgrade message, which stopped one planned run before it joined.

## Certification attempt

| Field | Value |
|---|---|
| Mode | `cli` (`devin -p`) |
| Model / provider | `swe-2-flash-medium` / `cognition` |
| Grant profile | `devin-linux-dangerous-v1`: `--permission-mode dangerous --respect-workspace-trust=false` |
| Token probe | `guide-only` |
| GitLab host | `gitlab-box.local` |

```sh
robomate certify devin --mode cli --provider cognition --model swe-2-flash-medium \
  --grant-profile devin-linux-dangerous-v1 --token-probe guide-only --gitlab-host gitlab-box.local
```

| Attempt | Result | Checks |
|---|---|---|
| `80fb47a34610406bbcccb109f8a35328` | Passed, 3 cycles over 1808.17 s | Install audit, linked worktree identity, 100 s idle hold, GitHub and GitLab authentication, worktree commit, push to the disposable origin, and liveness through a 210 s task |

The report's batch line reads `partial`, 1 of 1 counted attempts passed, 3 required, 0 setup failures. The final database check found 3 assignments, 1 question, 1 reply and 3 results, with no duplicates.

## Real runs

All three ran in the disposable `RoboNater/robo-agents-sandbox` repository, started with `scripts/start-run.py` and one-line joins. Each ended `done` with a merged PR, a green `test` check, three closeout reports and clean worktrees.

| Run | Devin's role | Others | Result |
|---|---|---|---|
| `20261223_a5e5e5c8` | Bob | Alice Claude Code 2.1.357, Charlie OpenCode 2.6.6 | PR 54, merged as `e9ccabc33f4a` |
| `20261223_129867f7` | Alice | Bob OpenCode 2.6.6, Charlie AntiGravity 1.6.2 | PR 56, merged as `d66e1b37d2c0` |
| `20261223_1023631a` | Bob, killed mid-task | Alice Claude Code 2.1.357, Charlie Codex 0.175.0 | PR 57, merged as `2ac53d0f0bb8` |

The third run used a hub and launcher from an earlier commit of this change (`53d2569`, before a rebase). The launcher recorded the session 3 s after the start, the assistant session sent `kill -9` to Devin mid-task, and the automatic resume continued the same session 5 s later.

As Alice, Devin read all four guide pages before assigning work. Its tool output cut off the ends of pages 2 to 4, so it read those parts again.

## Issue #235 checks

| Check | Version | Result |
|---|---|---|
| Print mode exits at the end of the turn | 3000.17.27 | Pass |
| Export `session_id` matches `devin list`, and `--resume <id>` continues in print mode | 3000.17.27 | Pass |
| `--resume <id>` continues in interactive mode | 3000.18.2 | Pass |
| Silent MCP call of 100, 150, 200, 280 and 600 s | 3000.17.27 | All returned a result to Devin |
| Silent MCP call of 1800 s | 3000.17.27 | Returned a result to Devin; no client timeout seen |
| User, project and local MCP files | 3000.17.27, 3000.18.2 | Each loads alone. Project overrides user, and local overrides project |
| User skills | 3000.18.2 | Load |
| MCP call in print mode with no rule | 3000.18.2 | Rejected without a hang |
| MCP call with only an `mcp__<server>__*` allow rule, or in `smart` mode | 3000.18.2 | Allowed |
| Write outside the workspace, commit, `gh pr view` | 3000.18.2 | Pass in dangerous mode |
| Untrusted workspace without the trust flag | 3000.18.2 | Refused, exit 1 |
| Windows: prompt with spaces, apostrophe, comma and brackets, from both PowerShells | 3000.11.3 | Arrived exactly |
| Windows: launcher start, join and `agent-launcher.py stop` with a native hub | 3000.11.3 | Pass. The session was recorded before the join |
| Windows: join and `await_assignment` with the hub in WSL2 | 3000.11.3 | Pass |

The Windows checks stop at join and one wait. No task was completed by Devin on native Windows.

## Process trees (#664)

| Host | Tool process after the shipped stop | Notes |
|---|---|---|
| Linux, 3000.18.2 | 0 survivors; heartbeat stayed at 5 | Devin starts tool shells in their own session. A process-group kill alone left the shell running, and its heartbeat went from 5 to 35 |
| Native Windows, 3000.11.3 | 0 of 9 survivors at +10 s and +30 s; heartbeat stayed at 7 | Stopped through `start_in_job` and `stop_named_job` |

## Defects found

1. Devin writes its `--export` file only when a turn ends, so an agent stopped during its first turn had no recorded session and could not be resumed. The launcher now reads the session from `devin list` during the turn.
2. `--with-rules` installed rules that Devin did not apply. The project rule had no `trigger`, so Devin listed it as manual. The user rule went to `~/.config/devin/rules/`, which Devin ignores. The project rule now has `trigger: always_on`, and the user rule goes to `AGENTS.md` in Devin's config directory. Both forms were confirmed with marker rules, and the installed project rule lists as `always-on`.
3. Not fixed here: Devin on Linux reads its user configuration from `XDG_CONFIG_HOME` when it is set, but `robomate install` always uses `~/.config/devin`.

## Not covered

- Three-attempt certification on Linux, and any certification attempt on native Windows.
- Devin Local and Cline: see the status in [#663](https://github.com/RoboNater/robomate/issues/663).
