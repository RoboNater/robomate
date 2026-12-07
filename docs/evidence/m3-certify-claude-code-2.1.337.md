# M3 certification evidence: Claude Code 2.1.337 (Linux)

Operator-driven run on `gitlab-box` (Lane 4, Session 1, #662). The operator authorized the assistant running the session to start each attempt. **Status: blocked, not certified** (2026-12-07). Attempt 1 passed the idle hold (1780 s) but failed with "Unexpected question during cycle 2": cycle 2 tells the worker to use TaskOutput, which Claude Code 2.1.337 doesn't have. This is certify's own task text, not a harness defect ([proposed issue C](lane4-session1-gitlab-box-20261207.md#proposed-issue-c-certify-task-text-blocks-the-claude-code-and-codex-rows)); further attempts wait for that fix.

## OS and mode

- Ubuntu 24.04.5 LTS, kernel 6.8.0-151, x86_64.
- Claude Code 2.1.337, mode `print` (the mode ordinary runs auto-start with: `launch_mode(..., interactive=False)`).

## Tuple

| Field | Value |
|---|---|
| robomate | `506376b17b42eef007490871faa6112142d9b744` (installed with `scripts/install-tool.py --ref`) |
| Harness version | 2.1.337 |
| Mode | `print` |
| Model / effort | `claude-sonnet-5-5` / `medium` |
| Provider | `anthropic` |
| Grant profile | `claude-code-linux-sandbox-v1` |
| Token probe | `shell-deny` |
| GitLab host | `gitlab-box.local` (GitLab CE 19.6.2) |
| gh / glab / uv / git / Python | 2.106.0 / 1.135.0 / 0.13.7 / 2.43.0 / 3.12.3 |

`robomate install claude-code --list` and the native version command, recorded 2026-12-07T06:09:34Z (before the first attempt):

```
$ claude --version
2.1.337 (Claude Code)
$ robomate install claude-code --list
claude-code 2.1.337 (core), scopes user, project
  effective entry: user (~/.claude.json)
  timeout timeout=1900000; bridge budget 1900
  bridge: ~/.local/bin/robomate (~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/worker_mcp, version 0.1.0, 506376b17b42eef007490871faa6112142d9b744), 24 tools
  skill current: ~/.claude/skills/worker (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/worker)
  skill current: ~/.claude/skills/alice-orchestrator (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/alice-orchestrator)
  current. Approvals: Named project-server approval and tool permissions
```

## Commands

```sh
robomate certify claude-code --mode print --provider anthropic --model claude-sonnet-5-5 --effort medium \
  --grant-profile claude-code-linux-sandbox-v1 --token-probe shell-deny --gitlab-host gitlab-box.local
```

## Outcomes

| Attempt | Report | Result | Cycles / elapsed | Idle hold | Forge checks | Token read boundary | Notes |
|---|---|---|---|---|---|---|---|
| 1 | `claude-code-2.1.337-2026-12-07.md`, attempt `6dcfef39` (batch 1, 2026-12-07T12:09Z) | Failed: "Unexpected question during cycle 2" | Cycle 1 completed; stopped in cycle 2 | Passed (1780 s) | Not reached | Not reached | Tool errors 1 (the missing `TaskOutput`); listener closed |

## Excluded attempts

No passing attempts yet. Failed attempts on this tuple:

- Batch 1, attempt `6dcfef39` (12:09Z): failed in cycle 2 (see status). Idle hold passed (1780 s); tool errors 1.

## Cleanup

The scratch hub listener closed and the scratch directory was removed (report lines below). #664's Linux tree recording found nothing left running after a Claude Code process-group kill.

## Report excerpts

```text
Batch 1 (e15d4635e38e) — **failed**, 0/1 counted attempts passed (3 required), 0 setup failure(s).
```

- **Install audit** — Passed (portable MCP entry and skills)
- **Expected linked worktree identity** — Passed
- **Worker question timeout** — Observed before reply
- **Idle hold at profile limit** — Passed (1780 s)
- **Release** — Acknowledged during cleanup
- **Tool errors** — 1
- **Scratch hub cleanup** — Listener closed
- **Scratch directory** — Removed
- **Failure** — Unexpected question during cycle 2

Cycle 2's task text (from `endurance._long_work_action` for `claude-code`) begins: "Run exactly `sleep 210.0` once with Bash using run_in_background=true, then immediately call TaskOutput exactly once for that task with block=true …". Claude Code 2.1.337 has no `TaskOutput` tool. The agent didn't start the sleep and asked instead: "Cycle 2 requires TaskOutput(block=true), but no TaskOutput tool exists in this session … May I run `sleep 210.0` another way (e.g. one foreground Bash call), or should I report blocked?" Certify counts any question in cycle 2 as a failure.

