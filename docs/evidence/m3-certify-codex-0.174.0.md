# M3 certification evidence: Codex 0.174.0 (Linux)

Operator-driven run on `gitlab-box` (Lane 4, Session 1, #662). **Status: blocked, not certified** (2026-12-07). Both attempts failed the idle-hold check because Codex kept the join line's `await_assignment(timeout_s=15)` for every call (218/218 in attempt 1, 60/60 in attempt 2) instead of the task's `timeout_s=1800`. That is an instruction conflict in certify's own join/task text, not a hold defect; reported to the operator as a certify issue. Re-run after certify is fixed.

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
| 1 | TODO | TODO | | | | | |
| 2 | TODO | TODO | | | | | |
| 3 | TODO | TODO | | | | | |

## Excluded attempts

No passing attempts yet. Failed attempts on this tuple:

- Batch 1, attempt `39d2aacc` (12:10Z): failed, "Idle hold did not reach the published profile limit".
- Batch 1, attempt `bca0dab9` (12:30Z): stopped by the operator after the same 15 s pattern (60/60 calls) was confirmed; recorded as interrupted.

## Cleanup

TODO

## Report excerpts

TODO
