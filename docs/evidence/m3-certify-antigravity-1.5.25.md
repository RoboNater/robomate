# M3 certification evidence: AntiGravity CLI 1.5.25 (Linux)

Operator-driven run on `gitlab-box` (Lane 4, Session 1, #662). The operator authorized the assistant running the session to start each attempt. **Status: certified on this tuple, 3/3 passing attempts** (2026-12-07).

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
| 1 | `antigravity-1.5.25-2026-12-07.md`, attempt `24dba97b` (batch 1, 2026-12-07T12:15Z) | Passed | 3 cycles over 2153.42 s | Passed (1800 s) | GitHub passed, GitLab passed | Guide-only; technical read denial unverified | Tool errors 0; listener closed |
| 2 | `antigravity-1.5.25-2026-12-07.md`, attempt `98b6a51f` (batch 1, 2026-12-07T12:53Z) | Passed | 3 cycles over 2169.47 s | Passed (1800 s) | GitHub passed, GitLab passed | Guide-only; technical read denial unverified | Tool errors 0; listener closed |
| 3 | `antigravity-1.5.25-2026-12-07.md`, attempt `b6c1571a` (batch 1, 2026-12-07T13:29Z) | Passed | 3 cycles over 2149.91 s | Passed (1800 s) | GitHub passed, GitLab passed | Guide-only; technical read denial unverified | Tool errors 0; listener closed |

## Excluded attempts

None. All three attempts in batch 1 passed.

## Cleanup

Each attempt's scratch hub listener closed and its scratch directory was removed (report lines above). #664's tree recording on this host found that AntiGravity's tool shell can outlive the launcher's process-group kill when `agent-launcher.py stop` interrupts a running command; certify's own cleanup did not leave processes behind in these attempts. See the #664 comment.

## Report excerpts

Final attempt, from the report:

```text
Batch 1 (3c2c0cba565c) — **passed**, 3/3 counted attempts passed (3 required), 0 setup failure(s).
```

Join line and checks:


```text
Join robomate as cert-worker, implementer. Call await_assignment(timeout_s=15) and retry every timeout. Follow the task instructions and stay in this turn until await_assignment returns release: true.
```

- **Install audit** — Passed (portable MCP entry and skills)
- **Run ID** — 20261207_a22365c8
- **Joined bridge instance** — dc38911a81904ae6b2e4e5372a1ca7bd
- **Expected linked worktree identity** — Passed
- **Worker question timeout** — Observed before reply
- **Cycle 1 task ID** — 727af754ee424c418a80dde970349dc4
- **Idle hold at profile limit** — Passed (1800 s)
- **Cycle 2 task ID** — 917496567a0b433584407d4ab3c5798a
- **Cycle 3 task ID** — dc79fb0319a04a40b774d99c7f067368
- **GitHub authentication** — Passed
- **GitLab authentication** — Passed
- **Linked worktree commit** — Passed
- **Disposable origin push** — Passed
- **Verified commit** — e41990042fe5207656a54dcf6a3f42bf3365e58f
- **Token read boundary** — Guide-only; technical read denial unverified
- **Completed cycles and elapsed duration** — 3 cycles over 2149.91 s
- **Assignment timeouts** — 1
- **Question timeouts** — 1
- **Long task heartbeats** — 7
- **Long work tool gap s** — 234.464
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

