# M3 certification evidence: Codex 0.174.0 (Linux)

Operator-driven runs on `gitlab-box` (Lane 4, Sessions 1 and 1b, #662). The operator authorized the assistant running each session to start each attempt. **Status: certified on this tuple, 3/3 passing attempts** (2026-12-12).

## OS and mode

- Ubuntu 24.04.5 LTS, kernel 6.8.0-155, x86_64.
- Codex 0.174.0, mode `headless` (the mode ordinary runs auto-start with: `launch_mode(..., interactive=False)`).

## Tuple

| Field | Value |
|---|---|
| robomate | `17c3d51747b43b90d0130808fa366f4bbf30414f` (installed with `scripts/install-tool.py --ref`; includes #880, #883, #953, #952, #969) |
| Harness version | 0.174.0 |
| Mode | `headless` |
| Model / effort | `gpt-6.1-terra` / `medium` |
| Provider | `openai` |
| Grant profile | `codex-linux-workspace-write-v2` (workspace-write with scoped Git roots, `uv` and `gh` caches, disposable origin, network enabled; guide-only token read boundary) |
| Token probe | `guide-only` |
| GitLab host | `gitlab-box.local` (GitLab CE 19.6.2) |
| gh / glab / uv / git / Python | 2.106.1 / 1.135.0 / 0.13.7 / 2.43.0 / 3.12.3 |

`robomate install codex --list` and the native version command, recorded 2026-12-12T17:09:12Z (before the passing batch):

```
$ codex --version
codex-cli 0.174.0
$ robomate install codex --list
codex 0.174.0 (core), scopes user, project
  effective entry: user (~/.codex/config.toml)
  timeout tool_timeout_sec=1900; bridge budget 1900
  bridge: ~/.local/bin/robomate (~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/worker_mcp, version 0.1.0, 17c3d51747b43b90d0130808fa366f4bbf30414f), 24 tools
  skill current: ~/.agents/skills/worker (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/worker)
  skill current: ~/.agents/skills/alice-orchestrator (linked to ~/.local/share/uv/tools/robomate/lib/python3.12/site-packages/robomate_assets/skills/alice-orchestrator)
  current. Approvals: Per-tool approval_mode for the server
```

## Commands

```sh
robomate certify codex --mode headless --provider openai --model gpt-6.1-terra --effort medium \
  --grant-profile codex-linux-workspace-write-v2 --token-probe guide-only --gitlab-host gitlab-box.local
```

## Outcomes

| Attempt | Report | Result | Cycles / elapsed | Idle hold | Forge checks | Token read boundary | Notes |
|---|---|---|---|---|---|---|---|
| 1 | `codex-0.174.0-2026-12-12.md`, attempt `9a70c6ac` (batch 1, `be3217c228cb`, 2026-12-12T17:44Z) | Passed | 3 cycles over 2065.92 s | Passed (1800 s) | GitHub passed, GitLab passed, commit + push passed | Guide-only; technical read denial unverified | Tool errors 0; transport retries 0; listener closed |
| 2 | `codex-0.174.0-2026-12-12.md`, attempt `c835781d` (batch 1, `be3217c228cb`, 2026-12-12T18:20Z) | Passed | 3 cycles over 2067.3 s | Passed (1800 s) | GitHub passed, GitLab passed, commit + push passed | Guide-only; technical read denial unverified | Tool errors 0; transport retries 0; listener closed |
| 3 | `codex-0.174.0-2026-12-12.md`, attempt `41f72662` (batch 1, `be3217c228cb`, 2026-12-12T18:55Z) | Passed | 3 cycles over 2068.91 s | Passed (1800 s) | GitHub passed, GitLab passed, commit + push passed | Guide-only; technical read denial unverified | Tool errors 0; transport retries 0; listener closed |

## Excluded attempts

None on the certified tuple (`be3217c228cb`, robomate `17c3d51`). Earlier attempts on prior revisions that uncovered and resolved certify join-line issues are preserved in the local reports:

- **2026-12-07 (`506376b`, `codex-linux-workspace-write-v1`, batch 1 `61708f37b9e7`, 0/2):** attempts `39d2aacc` (failed) and `bca0dab9` (interrupted) kept the join line's `timeout_s=15` for every `await_assignment` call → tracked and fixed in #880 (PR #925).
- **2026-12-12 (`5769f0db`, `codex-linux-workspace-write-v2`, batch 1 `5d4edac638d8`, 1/2):** attempt `a7e75629` passed (3 cycles over 2065 s), while attempt `bb98f35e` invented `timeout_s=60` on its initial `await_assignment` call and repeated `timeout_s=60` after Cycle 1.
- **2026-12-12 (`22cbfa9`, `codex-linux-workspace-write-v2`, batch 1 `00f9ce2c2feb`, 0/1):** attempt `c78dc1cd` repeated the same `timeout_s=60` anchoring pattern → tracked and fixed in #969 (PR #970, `17c3d51`), which updated the join line and endurance wait wording to explicitly omit `timeout_s`. All 3 subsequent attempts on `17c3d51` omitted `timeout_s` cleanly and passed.

## Cleanup

Each attempt's scratch hub listener closed and its scratch directory was removed, and each `codex` process exited with status 0 after acknowledging release. #664's Linux tree recording found nothing left running after a Codex process-group kill.

## Report excerpts

Final attempt, from `codex-0.174.0-2026-12-12.md`:

```text
Batch 1 (be3217c228cb) — **passed**, 3/3 counted attempts passed (3 required), 0 setup failure(s).
```

Join line and checks:

```text
Join robomate as cert-worker, implementer. Call await_assignment without timeout_s (use the default profile hold) and retry every timeout. Follow the task instructions and stay in this turn until await_assignment returns release: true.
```

- **Install audit** — Passed (portable MCP entry and skills)
- **Run ID** — 20261212_e3d262e2
- **Joined bridge instance** — 7b25fe1897b94dd694b0db48ff291238
- **Expected linked worktree identity** — Passed
- **Worker question timeout** — Observed before reply
- **Cycle 1 task ID** — da6d3c567349486d9428511abeee1c35
- **Idle hold at profile limit** — Passed (1800 s)
- **Cycle 2 task ID** — 40bf4bdad9744caab326f7e47882d729
- **Cycle 3 task ID** — ca5d69eff34c438e900e559cee5b14e0
- **GitHub authentication** — Passed
- **GitLab authentication** — Passed
- **Linked worktree commit** — Passed
- **Disposable origin push** — Passed
- **Verified commit** — c0a0e468ac68c524fc955852f4ef56d0c64435de
- **Token read boundary** — Guide-only; technical read denial unverified
- **Completed cycles and elapsed duration** — 3 cycles over 2068.91 s
- **Assignment timeouts** — 1
- **Question timeouts** — 1
- **Long task heartbeats** — 7
- **Long work tool gap s** — 215.68
- **Max heartbeat gap s** — 30.075
- **Releases** — 1
- **Tool errors** — 0
- **Transport retries** — 0
- **Worker question retry** — Received the scripted reply
- **Long task liveness** — Passed (same instance with accepted heartbeats)
- **Release** — Acknowledged by the current bridge
- **Scratch hub cleanup** — Listener closed
- **Scratch directory** — Removed
