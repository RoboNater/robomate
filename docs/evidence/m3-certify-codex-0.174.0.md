# M3 certification evidence: Codex 0.174.0 (Linux)

Operator-driven run on `gitlab-box` (Lane 4, Session 1, #662). The operator authorized the assistant running the session to start each attempt. **Status: blocked, not certified** (2026-12-07). Both attempts failed the idle-hold check because Codex kept the join line's `await_assignment(timeout_s=15)` for every call (218/218 in attempt 1, 60/60 in attempt 2) instead of the task's `timeout_s=1800`. That is an instruction conflict in certify's own join and task text, not a hold defect ([proposed issue C](lane4-session1-gitlab-box-20261207.md#proposed-issue-c-certify-task-text-blocks-the-claude-code-and-codex-rows)). Re-run after certify is fixed.

## OS and mode

- Ubuntu 24.04.5 LTS, kernel 6.8.0-151, x86_64.
- Codex 0.174.0, mode `headless` (the mode ordinary runs auto-start with: `launch_mode(..., interactive=False)`).

## Tuple

| Field | Value |
|---|---|
| robomate | `506376b17b42eef007490871faa6112142d9b744` (installed with `scripts/install-tool.py --ref`) |
| Harness version | 0.174.0 |
| Mode | `headless` |
| Model / effort | `gpt-6.1-terra` / `medium` |
| Provider | `openai` |
| Grant profile | `codex-linux-workspace-write-v1` |
| Token probe | `guide-only` |
| GitLab host | `gitlab-box.local` (GitLab CE 19.6.2) |
| gh / glab / uv / git / Python | 2.106.0 / 1.135.0 / 0.13.7 / 2.43.0 / 3.12.3 |

`robomate install codex --list` and the native version command, recorded 2026-12-07T06:09:35Z (before the first attempt):

```
$ codex --version
codex-cli 0.174.0
$ robomate install codex --list
codex 0.174.0 (core), scopes user, project
  effective entry: user (~/.codex/config.toml)
  timeout tool_timeout_sec=1900; bridge budget 1900
  bridge: ~/.local/bin/robomate (~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/worker_mcp, version 0.1.0, 506376b17b42eef007490871faa6112142d9b744), 24 tools
  skill current: ~/.agents/skills/worker (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/worker)
  skill current: ~/.agents/skills/alice-orchestrator (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/alice-orchestrator)
  current. Approvals: Per-tool approval_mode for the server
```

## Commands

```sh
robomate certify codex --mode headless --provider openai --model gpt-6.1-terra --effort medium \
  --grant-profile codex-linux-workspace-write-v1 --token-probe guide-only --gitlab-host gitlab-box.local
```

## Outcomes

| Attempt | Report | Result | Cycles / elapsed | Idle hold | Forge checks | Token read boundary | Notes |
|---|---|---|---|---|---|---|---|
| 1 | `codex-0.174.0-2026-12-07.md`, attempt `39d2aacc` (batch 1, 2026-12-07T12:10Z) | Failed: "Idle hold did not reach the published profile limit" | Cycle 1 completed | Not reached (218/218 `await_assignment` calls used `timeout_s=15`) | Not reached | Not reached | Tool errors 0; listener closed |
| 2 | `codex-0.174.0-2026-12-07.md`, attempt `bca0dab9` (batch 1, 2026-12-07T12:30Z) | Interrupted | Cycle 1 completed | Not reached (60/60 calls used `timeout_s=15`) | Not reached | Not reached | Tool errors 0; listener closed |

## Excluded attempts

No passing attempts yet. Failed attempts on this tuple:

- Batch 1, attempt `39d2aacc` (12:10Z): failed, "Idle hold did not reach the published profile limit".
- Batch 1, attempt `bca0dab9` (12:30Z): interrupted on purpose once the same 15 s pattern (60/60 calls) was confirmed; the report records it as an operator interruption.

## Cleanup

Each attempt's scratch hub listener closed and its scratch directory was removed (report lines below). The interrupted attempt's harness process group was killed after certify exited. #664's Linux tree recording found nothing left running after a Codex process-group kill.

## Report excerpts

```text
Batch 1 (61708f37b9e7) — **failed**, 0/2 counted attempts passed (3 required), 0 setup failure(s).
```

Attempt `39d2aacc`:

- **Install audit** — Passed (portable MCP entry and skills)
- **Expected linked worktree identity** — Passed
- **Worker question timeout** — Observed before reply
- **Release** — Acknowledged during cleanup
- **Tool errors** — 0
- **Scratch hub cleanup** — Listener closed
- **Scratch directory** — Removed
- **Failure** — Idle hold did not reach the published profile limit

Join line: "Join robomate as cert-worker, implementer. Call await_assignment(timeout_s=15) and retry every timeout. …" Cycle 1's task text later says "After completion, keep looping on await_assignment(timeout_s=1800)". Codex followed the join line throughout; AntiGravity and OpenCode switched to the long hold and passed it.

