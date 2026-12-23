# M3 evidence: real run with a non-Claude orchestrator (`20261223_ab5c6fd0`)

Lane 4 run for #663, 2026-12-22, in the disposable `RoboNater/robo-agents-sandbox` repository. **Status: passed.** OpenCode orchestrated an ordinary reviewed change from the statement to a merged PR.

## Setup

- Ubuntu 24.04.2 LTS under WSL2, kernel 6.18.58.1. robomate 0.4.0; the hub and all three bridges reported `f567972a9e838304452962b6e223cecbf443b643`.
- Started with `scripts/start-run.py`, which starts the hub, submits the statement and gives each harness its one-line join. This differs from the plan's hand-typed `robomate up` and `robomate submit` commands.
- Statement SHA-256: `add1de6e5216068bf31059a8231b275985226d121baae8e70eb5d3fed914b751`.

| Agent | Harness | Model / effort |
|---|---|---|
| Alice | OpenCode 2.6.6 | `opencode-go/deepseek-v4.1-flash` / `max` |
| Bob | Codex 0.175.0 | `gpt-6-luna` / `low` |
| Charlie | Claude Code 2.1.357 | `claude-haiku-5-5` / `low` |

## Outcome

| Check | Result |
|---|---|
| Join | Alice's join returned the guide by reference (8,971 characters) |
| Role guide | Alice read pages 1 to 4 before the first `assign_task` |
| Workflow | Started in Alice's first turn; no agent was resumed |
| Review | Charlie approved head `78431610a824` |
| Merge | PR 55, `gh pr merge` with `--match-head-commit`, merged as `7453b2aeff6f`; the `test` check was green |
| Forge read-back | Alice checked the merge gate after merging, and the hub recorded `merged_sha` |
| Closeout | 3 of 3 reports with timing labels; workflow `done`; worktrees clean |

Alice deleted the remote branch with `gh api -X DELETE` after the merge. The branch was already gone, so the call changed nothing.

Two more runs from the same session had a non-Claude orchestrator or worker: see the [Devin evidence](m3-certify-devin-3000.18.2.md#real-runs).
