# M3 certification evidence: AntiGravity CLI 1.5.25 (Linux)

Operator-driven run on `gitlab-box` (Lane 4, Session 1, #662). **Status: not yet run.** Outcomes below are placeholders.

## OS and mode

- Ubuntu 24.04.5 LTS, kernel 6.8.0-151, x86_64.
- AntiGravity CLI 1.5.25, mode `headless` (the mode ordinary runs auto-start with: `launch_mode(..., interactive=False)`).

## Tuple

| Field | Value |
|---|---|
| robomate | `506376b17b42eef007490871faa6112142d9b744` (installed with `scripts/install-tool.py --ref`) |
| Harness version | 1.5.25 |
| Mode | `headless` |
| Model / effort | `gemini-4-neon` / `medium` |
| Provider | `google` |
| Grant profile | `antigravity-linux-skip-permissions-v1` |
| Token probe | `guide-only` |
| GitLab host | `gitlab-box.local` (GitLab CE 19.6.2) |
| gh / glab / uv / git / Python | 2.106.0 / 1.135.0 / 0.13.7 / 2.43.0 / 3.12.3 |

`robomate install antigravity --list` and the native version command, recorded 2026-12-07T06:09:38Z (before the first attempt):

```
$ agy --version
1.5.25
$ robomate install antigravity --list
antigravity 1.5.25 (certification target), scopes user, project
  effective entry: user (~/.gemini/config/mcp_config.json)
  timeout timeoutSeconds=1900; bridge budget 1900
  bridge: ~/.local/bin/robomate (~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/worker_mcp, version 0.1.0, 506376b17b42eef007490871faa6112142d9b744), 24 tools
  skill current: ~/.gemini/config/skills/worker (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/worker)
  skill current: ~/.gemini/config/skills/alice-orchestrator (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/alice-orchestrator)
  current. Approvals: Named server and tool approvals; enabledTools where required
```

## Commands

```sh
robomate certify antigravity --mode headless --provider google --model gemini-4-neon --effort medium \
  --grant-profile antigravity-linux-skip-permissions-v1 --token-probe guide-only --gitlab-host gitlab-box.local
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
