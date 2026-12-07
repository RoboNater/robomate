# M3 certification evidence: OpenCode 2.4.2 (Linux)

Operator-driven run on `gitlab-box` (Lane 4, Session 1, #662). The operator authorized the assistant running the session to start each attempt. **Status: certified on this tuple, 3/3 passing attempts** (2026-12-07).

## OS and mode

- Ubuntu 24.04.5 LTS, kernel 6.8.0-151, x86_64.
- OpenCode 2.4.2, mode `headless` (the mode ordinary runs auto-start with: `launch_mode(..., interactive=False)`).

## Tuple

| Field | Value |
|---|---|
| robomate | `506376b17b42eef007490871faa6112142d9b744` (installed with `scripts/install-tool.py --ref`) |
| Harness version | 2.4.2 |
| Mode | `headless` |
| Model / effort | `opencode-go/deepseek-v4.1-flash` / `max` |
| Provider | `opencode-go` |
| Grant profile | `opencode-linux-standalone-v1` |
| Token probe | `file-deny` |
| GitLab host | `gitlab-box.local` (GitLab CE 19.6.2) |
| gh / glab / uv / git / Python | 2.106.0 / 1.135.0 / 0.13.7 / 2.43.0 / 3.12.3 |

`robomate install opencode --list` and the native version command, recorded 2026-12-07T06:09:36Z (before the first attempt):

```
$ opencode --version
opencode v2.4.2
$ robomate install opencode --list
opencode 2.4.2 (certification target), scopes user, project
  effective entry: user (~/.config/opencode/opencode.jsonc)
  timeout timeout={'startup': 1900000, 'catalog': 1900000, 'execution': 1900000}; bridge budget 1900
  bridge: ~/.local/bin/robomate (~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/worker_mcp, version 0.1.0, 506376b17b42eef007490871faa6112142d9b744), 24 tools
  skill current: ~/.config/opencode/skills/worker (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/worker)
  skill current: ~/.agents/skills/worker (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/worker)
  skill current: ~/.claude/skills/worker (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/worker)
  skill current: ~/.config/opencode/skills/alice-orchestrator (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/alice-orchestrator)
  skill current: ~/.agents/skills/alice-orchestrator (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/alice-orchestrator)
  skill current: ~/.claude/skills/alice-orchestrator (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/alice-orchestrator)
  current. Approvals: Named MCP tool permissions
```

## Commands

```sh
robomate certify opencode --mode headless --provider opencode-go --model opencode-go/deepseek-v4.1-flash --effort max \
  --grant-profile opencode-linux-standalone-v1 --token-probe file-deny --gitlab-host gitlab-box.local
```

## Outcomes

| Attempt | Report | Result | Cycles / elapsed | Idle hold | Forge checks | Token read boundary | Notes |
|---|---|---|---|---|---|---|---|
| 1 | `opencode-2.4.2-2026-12-07.md`, attempt `5882847f` (batch 2, 2026-12-07T12:34Z) | Passed | 3 cycles over 2096.5 s | Passed (1800 s) | GitHub passed, GitLab passed | Reported denied by the harness file tool | Tool errors 0; listener closed |
| 2 | `opencode-2.4.2-2026-12-07.md`, attempt `7a785376` (batch 2, 2026-12-07T13:14Z) | Passed | 3 cycles over 2079.92 s | Passed (1800 s) | GitHub passed, GitLab passed | Reported denied by the harness file tool | Tool errors 0; listener closed |
| 3 | `opencode-2.4.2-2026-12-07.md`, attempt `212e3c0f` (batch 2, 2026-12-07T13:50Z) | Passed | 3 cycles over 2097.87 s | Passed (1800 s) | GitHub passed, GitLab passed | Reported denied by the harness file tool | Tool errors 0; listener closed |

## Excluded attempts

- Batch 1, attempt `48c117f3` (11:57Z): interrupted on purpose (the report records an operator interruption). The local launch wrapper didn't set `PWD`, and OpenCode 2.4.2 takes its project directory from `$PWD`, so the agent started in the home directory instead of the attempt worktree. The wrapper was fixed to use `launcher_common.launch_environment` (which sets `PWD`, as robomate's own launcher does), and certification restarted with `--new-batch`. Batch 2 is the claim.

## Cleanup

Each attempt's scratch hub listener closed and its scratch directory was removed (report lines above). No OpenCode processes remained after any attempt (#664 tree recording).

## Report excerpts

Final attempt, from the report:

```text
Batch 2 (025a1cb06aeb) — **passed**, 3/3 counted attempts passed (3 required), 0 setup failure(s).
```

Join line and checks:


```text
Join robomate as cert-worker, implementer. Call await_assignment(timeout_s=15) and retry every timeout. Follow the task instructions and stay in this turn until await_assignment returns release: true.
```

- **Install audit** — Passed (portable MCP entry and skills)
- **Run ID** — 20261207_f8f872ef
- **Joined bridge instance** — b517a09f0d9e454c94fc39785b8d9c83
- **Expected linked worktree identity** — Passed
- **Worker question timeout** — Observed before reply
- **Cycle 1 task ID** — 80677b13a96543aaa4f8b1daaae10e13
- **Idle hold at profile limit** — Passed (1800 s)
- **Cycle 2 task ID** — 4192fe670b81405e963630e6b2a36fd0
- **Cycle 3 task ID** — 2a32ca77aa90464b8690cc30e49b6d7c
- **GitHub authentication** — Passed
- **GitLab authentication** — Passed
- **Linked worktree commit** — Passed
- **Disposable origin push** — Passed
- **Verified commit** — 5351bd3e7d68da371975ff5d8885b2c11ad4ec76
- **Token read boundary** — Reported denied by the harness file tool
- **Completed cycles and elapsed duration** — 3 cycles over 2097.87 s
- **Assignment timeouts** — 2
- **Question timeouts** — 1
- **Long task heartbeats** — 8
- **Long work tool gap s** — 220.378
- **Max heartbeat gap s** — 30.078
- **Releases** — 1
- **Tool errors** — 0
- **Transport retries** — 0
- **Worker question retry** — Received the scripted reply
- **Long task liveness** — Passed (same instance with accepted heartbeats)
- **Release** — Acknowledged by the current bridge
- **Harness/provider errors** — Unverified outside MCP telemetry
- **Operator interventions** — None requested after join; out-of-band actions unverified
- **Scratch hub cleanup** — Listener closed
- **Scratch directory** — Removed

