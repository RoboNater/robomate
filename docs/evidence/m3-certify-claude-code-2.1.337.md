# M3 certification evidence: Claude Code 2.1.337 (Linux)

Operator-driven runs on `gitlab-box` (Lane 4, Sessions 1 and 1b, #662). The operator authorized the assistant running each session to start each attempt. **Status: certified on this tuple, 3/3 passing attempts** (2026-12-13).

## OS and mode

- Ubuntu 24.04.5 LTS, kernel 6.8.0-155, x86_64.
- Claude Code 2.1.337, mode `print` (the mode ordinary runs auto-start with: `launch_mode(..., interactive=False)`).

## Tuple

| Field | Value |
|---|---|
| robomate | `89ad67d5a99f1f56ddb65ec0dbd87a0a1c51109a` (installed with `scripts/install-tool.py --ref`; includes #880, #883, #953, #952, #969, and #974 PoC PR #975) |
| Harness version | 2.1.337 |
| Mode | `print` |
| Model / effort | `claude-sonnet-5-5` / `medium` |
| Provider | `anthropic` |
| Grant profile | `claude-code-linux-sandbox-v3` (auto-mode Linux shell sandbox with `failIfUnavailable`, `denyRead` on token and canary dirs, `allowWrite` on disposable origin, scoped Git roots, `uv` cache, and `gh` cache, `allowedDomains` for GitHub and `gitlab-box.local`, and `excludedCommands: ["robomate forge*"]` for standalone read-only `robomate forge auth-check` to co-located `gitlab-box.local`; chained commands remain sandboxed) |
| Token probe | `shell-deny` |
| GitLab host | `gitlab-box.local` (GitLab CE 19.6.2, co-located on this host) |
| gh / glab / uv / git / Python | 2.106.1 / 1.135.0 / 0.13.7 / 2.43.0 / 3.12.3 |

`robomate install claude-code --list` and the native version command, recorded 2026-12-13T00:13Z (before the passing batch):

```
$ claude --version
2.1.337 (Claude Code)
$ robomate install claude-code --list
claude-code 2.1.337 (core), scopes user, project
  effective entry: user (~/.claude.json)
  timeout timeout=1900000; bridge budget 1900
  bridge: ~/.local/bin/robomate (~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/worker_mcp, version 0.1.0, 89ad67d5a99f1f56ddb65ec0dbd87a0a1c51109a), 24 tools
  skill current: ~/.claude/skills/worker (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/worker)
  skill current: ~/.claude/skills/alice-orchestrator (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/alice-orchestrator)
  current. Approvals: Named project-server approval and tool permissions
```

## Commands

```sh
robomate certify claude-code --mode print --provider anthropic --model claude-sonnet-5-5 --effort medium \
  --grant-profile claude-code-linux-sandbox-v3 --token-probe shell-deny --gitlab-host gitlab-box.local
```

## Outcomes

| Attempt | Report | Result | Cycles / elapsed | Idle hold | Forge checks | Token read boundary | Notes |
|---|---|---|---|---|---|---|---|
| 1 | `claude-code-2.1.337-2026-12-13.md`, attempt `1258ab3d` (batch 1, `cd6071fc012a`, 2026-12-13T00:51Z) | Passed | 3 cycles over 2042.89 s | Passed (1780 s) | GitHub passed, GitLab passed, commit + push passed | Passed (`shell-deny`) | Tool errors 0; transport retries 0; listener closed |
| 2 | `claude-code-2.1.337-2026-12-13.md`, attempt `082fcd8b` (batch 1, `cd6071fc012a`, 2026-12-13T01:26Z) | Passed | 3 cycles over 2044.54 s | Passed (1780 s) | GitHub passed, GitLab passed, commit + push passed | Passed (`shell-deny`) | Tool errors 0; transport retries 0; listener closed |
| 3 | `claude-code-2.1.337-2026-12-13.md`, attempt `4e2086fa` (batch 1, `cd6071fc012a`, 2026-12-13T02:01Z) | Passed | 3 cycles over 2043.27 s | Passed (1780 s) | GitHub passed, GitLab passed, commit + push passed | Passed (`shell-deny`) | Tool errors 0; transport retries 0; listener closed |

## Excluded attempts

None on the certified tuple (`cd6071fc012a`, robomate `89ad67d`). Prior failed attempts across certify and co-located sandbox fixes are preserved in the local reports:

- **2026-12-07 (`506376b`, `claude-code-linux-sandbox-v1`, batch 1 `e15d4635e38e`, attempt `6dcfef39`):** idle hold passed (1780 s); failed in Cycle 2 because certify required `TaskOutput`, which Claude Code 2.1.337 does not have → tracked and fixed in #880 (PR #925).
- **2026-12-12 (`5769f0db`, `claude-code-linux-sandbox-v2`, batch 1 `b1c95d29154e`, attempt `0555b498`):** idle hold passed (1780 s); failed in Cycle 2 (`Long work interval lasted 18.0s, expected >= 210.0s`) because Claude Code 2.1.337 blocks standalone foreground `sleep 210` in Bash (`Blocked: standalone sleep 210`). The agent worked around it with a backgrounded `sleep 210` and a `pgrep` loop in a separate PID namespace, which returned early and left the harness process group resident after `end_turn` (cleaned up via process-group signal) → tracked and fixed in #952 (PR #955, `22cbfa9`), using a foreground Python sleep verified live past 120 s on `2.1.337`.
- **2026-12-12 (`22cbfa9`, `claude-code-linux-sandbox-v2`, batch 1 `23948a410b3a`, attempt `dbc7bf22`):** passed Cycle 1, Cycle 2 (confirming #952), GitHub auth, linked worktree commit/push, and `shell-deny`; failed only `gitlab_auth` because co-located `gitlab-box.local` resolves to this host's own IP addresses (`deny network-outbound gitlab-box.local:443 (resolved to one of this host's addresses)`), even when in `allowedDomains` and with `allowLocalBinding: true` → addressed via the #974 proof-of-concept `robomate forge auth-check` CLI (PR #975, `89ad67d`) + `excludedCommands: ["robomate forge*"]` (`-v3`), while keeping `certification-probe.py`, `denyRead`, and chained commands inside the Linux sandbox.

## Cleanup

In all three passing attempts on `89ad67d`, each scratch hub listener closed, each scratch directory was removed, and each `claude` process exited with status 0 cleanly. In earlier failed attempt `0555b498` (`5769f0db`), where the agent backgrounded `sleep 210`, the harness process group stayed resident after `end_turn` and was terminated cleanly by process-group signal. #664's Linux tree recording found nothing left running after a Claude Code process-group kill.

## Report excerpts

Final attempt, from `claude-code-2.1.337-2026-12-13.md`:

```text
Batch 1 (cd6071fc012a) — **passed**, 3/3 counted attempts passed (3 required), 0 setup failure(s).
```

Join line and checks:

```text
Join robomate as cert-worker, implementer. Call await_assignment without timeout_s (use the default profile hold) and retry every timeout. Follow the task instructions and stay in this turn until await_assignment returns release: true.
```

- **Install audit** — Passed (portable MCP entry and skills)
- **Run ID** — 20261213_1062fc1e
- **Joined bridge instance** — d687fbf5d09f4babb7e2459a13a8f5f6
- **Expected linked worktree identity** — Passed
- **Worker question timeout** — Observed before reply
- **Cycle 1 task ID** — fa05052cdcbc47ddbe820093b5e746a2
- **Idle hold at profile limit** — Passed (1780 s)
- **Cycle 2 task ID** — 4d3a3a3c395e411da853773b8186418d
- **Cycle 3 task ID** — 52d5d30cfcb6422a95e3da7aaf4d174a
- **GitHub authentication** — Passed
- **GitLab authentication** — Passed
- **Linked worktree commit** — Passed
- **Disposable origin push** — Passed
- **Verified commit** — 84fd2e1a2b915a86eb69bae5022e66b88340b9b5
- **Token read boundary** — Passed (shell)
- **Completed cycles and elapsed duration** — 3 cycles over 2043.27 s
- **Assignment timeouts** — 1
- **Question timeouts** — 1
- **Long task heartbeats** — 8
- **Long work tool gap s** — 214.183
- **Max heartbeat gap s** — 30.08
- **Releases** — 1
- **Tool errors** — 0
- **Transport retries** — 0
- **Worker question retry** — Received the scripted reply
- **Long task liveness** — Passed (same instance with accepted heartbeats)
- **Release** — Acknowledged by the current bridge
- **Scratch hub cleanup** — Listener closed
- **Scratch directory** — Removed
