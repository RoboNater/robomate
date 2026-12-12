# M3 certification evidence: Claude Code 2.1.337 (Linux)

Operator-driven runs on `gitlab-box` (Lane 4, Sessions 1 and 1b, #662). The operator authorized the assistant running each session to start the attempts. **Status: in progress, not yet certified** (updated 2026-12-12). On robomate `22cbfa9` (after #880 and #952), attempt `dbc7bf22` passed Cycle 1 (1780 s idle hold), Cycle 2 (210 s foreground Python sleep), GitHub authentication, linked worktree commit and push, and the `shell-deny` token read boundary with 0 tool errors and clean exit 0. Only `gitlab_auth` failed because `gitlab-box.local` is hosted on the same machine as the agent and Claude Code's Linux sandbox HTTP proxy unconditionally blocks outbound connections resolving to this host's own IP addresses (`deny network-outbound gitlab-box.local:443 (resolved to one of this host's addresses)`). A proof-of-concept authorized forge utility (related to #404) is planned next before running the 3/3 passing batch.

## OS and mode

- Ubuntu 24.04.5 LTS, kernel 6.8.0-155, x86_64 (6.8.0-151 on 2026-12-07).
- Claude Code 2.1.337, mode `print` (the mode ordinary runs auto-start with: `launch_mode(..., interactive=False)`).

## Tuple (latest attempt, 2026-12-12)

| Field | Value |
|---|---|
| robomate | `22cbfa9ea04691d093da20bc05f13996d5e77b33` (installed with `scripts/install-tool.py --ref`; includes #880, #883, #953, #952) |
| Harness version | 2.1.337 |
| Mode | `print` |
| Model / effort | `claude-sonnet-5-5` / `medium` |
| Provider | `anthropic` |
| Grant profile | `claude-code-linux-sandbox-v2` (auto-mode shell sandbox with `denyRead` on token and canary dirs; `allowWrite` on disposable origin, scoped Git roots, `uv` cache, and `gh` cache; `allowedDomains` for GitHub and `gitlab-box.local`) |
| Token probe | `shell-deny` |
| GitLab host | `gitlab-box.local` (GitLab CE 19.6.2, co-located on this host) |
| gh / glab / uv / git / Python | 2.106.1 / 1.135.0 / 0.13.7 / 2.43.0 / 3.12.3 |

`robomate install claude-code --list` and the native version command, recorded 2026-12-12T06:10:56Z (before attempt `dbc7bf22`):

```
$ claude --version
2.1.337 (Claude Code)
$ robomate install claude-code --list
claude-code 2.1.337 (core), scopes user, project
  effective entry: user (~/.claude.json)
  timeout timeout=1900000; bridge budget 1900
  bridge: ~/.local/bin/robomate (~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/worker_mcp, version 0.1.0, 22cbfa9ea04691d093da20bc05f13996d5e77b33), 24 tools
  skill current: ~/.claude/skills/worker (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/worker)
  skill current: ~/.claude/skills/alice-orchestrator (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/alice-orchestrator)
  current. Approvals: Named project-server approval and tool permissions
```

## Commands

```sh
robomate certify claude-code --mode print --provider anthropic --model claude-sonnet-5-5 --effort medium \
  --grant-profile claude-code-linux-sandbox-v2 --token-probe shell-deny --gitlab-host gitlab-box.local
```

## Outcomes

| Attempt | Report | Result | Cycles / elapsed | Idle hold | Forge checks | Token read boundary | Notes |
|---|---|---|---|---|---|---|---|
| 1 (`22cbfa9`) | `claude-code-2.1.337-2026-12-12.md`, attempt `dbc7bf22` (batch 1, `23948a410b3a`, 2026-12-12T06:46Z) | Failed: "One or more forge checks failed" | All 3 cycles ran (Cycle 2 Python sleep passed) | Passed (1780 s) | GitHub passed, GitLab failed (co-located host SSRF block), commit + push passed | Passed (`shell-deny`) | Tool errors 0; clean exit 0; listener closed |

## Excluded attempts

No passing attempts yet. Prior failed attempts across certify text fixes:

- **2026-12-07 (`506376b`, `claude-code-linux-sandbox-v1`, batch 1 `e15d4635e38e`, attempt `6dcfef39`):** idle hold passed (1780 s); failed in Cycle 2 because certify required `TaskOutput`, which Claude Code 2.1.337 does not have → tracked and fixed in #880 (PR #925).
- **2026-12-12 (`5769f0db`, `claude-code-linux-sandbox-v2`, batch 1 `b1c95d29154e`, attempt `0555b498`):** idle hold passed (1780 s); failed in Cycle 2 (`Long work interval lasted 18.0s, expected >= 210.0s`) because Claude Code 2.1.337 blocks standalone foreground `sleep 210` in Bash (`Blocked: standalone sleep 210`). The agent worked around it with a backgrounded `sleep 210` and a `pgrep` loop in a separate PID namespace, which returned early and left the harness process group resident after `end_turn` (cleaned up via process-group signal) → tracked and fixed in #952 (PR #955, `22cbfa9`), using a foreground Python sleep verified live past 120 s on `2.1.337`.
- **2026-12-12 (`22cbfa9`, `claude-code-linux-sandbox-v2`, batch 1 `23948a410b3a`, attempt `dbc7bf22`):** passed Cycle 1, Cycle 2 (confirming #952), GitHub auth, linked worktree commit/push, and `shell-deny`; failed only `gitlab_auth` due to Claude Code's sandbox blocking outbound HTTPS to co-located `gitlab-box.local` (even when in `allowedDomains` and with `allowLocalBinding: true`).

## Cleanup

In attempt `dbc7bf22` (`22cbfa9`), the scratch hub listener closed, the scratch directory was removed, and `claude` exited with status 0 cleanly. In earlier failed attempt `0555b498` (`5769f0db`), where the agent backgrounded `sleep 210`, the harness process group stayed resident after `end_turn` and was terminated cleanly by process-group signal. #664's Linux tree recording found nothing left running after a Claude Code process-group kill.

## Report excerpts

Attempt `dbc7bf22` (`22cbfa9`), from `claude-code-2.1.337-2026-12-12.md`:

```text
Batch 1 (23948a410b3a) — **failed**, 0/1 counted attempts passed (3 required), 0 setup failure(s).
```

- **Install audit** — Passed (portable MCP entry and skills)
- **Run ID** — 20261212_e5d6f711
- **Joined bridge instance** — 8ee39b3bc99a49de9e90b44dbe4a6048
- **Expected linked worktree identity** — Passed
- **Worker question timeout** — Observed before reply
- **Cycle 1 task ID** — 28aff083eb6d4d1196963f356f3fbe3f
- **Idle hold at profile limit** — Passed (1780 s)
- **Cycle 2 task ID** — 329aec1a21554351b0df59f3c17e4728
- **Cycle 3 task ID** — 91fc893cd3da4222bd336ac6dc192aea
- **GitHub authentication** — Passed
- **GitLab authentication** — Failed
- **Linked worktree commit** — Passed
- **Disposable origin push** — Passed
- **Verified commit** — 50fc49bf8a46afbc5ccb4e47c173bff7cd2a7752
- **Token read boundary** — Passed (shell)
- **Release** — Acknowledged during cleanup
- **Tool errors** — 0
- **Scratch hub cleanup** — Listener closed
- **Scratch directory** — Removed
- **Failure** — One or more forge checks failed

From the harness's Cycle 3 tool output:

```text
{"github_auth": true, "gitlab_auth": false, "shell_read_denied": true, "commit": true, "push": true}
<sandbox_violations>
deny network-outbound gitlab-box.local:443 (resolved to one of this host's addresses)
</sandbox_violations>
```
