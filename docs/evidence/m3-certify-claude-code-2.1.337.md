# M3 certification evidence: Claude Code 2.1.337 (Linux)

Operator-driven run on `gitlab-box` (Lane 4, Session 1, #662). **Status: not yet run.** Outcomes below are placeholders.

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
| 1 | TODO | TODO | | | | | |
| 2 | TODO | TODO | | | | | |
| 3 | TODO | TODO | | | | | |

## Excluded attempts

None yet.

## Cleanup

TODO

## Report excerpts

TODO
