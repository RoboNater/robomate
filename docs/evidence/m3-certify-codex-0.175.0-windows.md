# M3 certification evidence: Codex 0.175.0 (Native Windows)

Operator-driven runs on native Windows (Lane 4, Session 2, #662). The operator authorized the assistant running the session to start each attempt. **Status: certified on this tuple, 3/3 passing attempts** (2026-12-15).

## OS and mode

- Windows 11 (`Windows-11-10.0.26300-SP0`), PowerShell `7.6.11`, Git Bash `5.2.37(1)-release`.
- Codex `0.175.0`, mode `headless` (the mode ordinary runs auto-start with: `launch_mode(..., interactive=False)`).

## Tuple

| Field | Value |
|---|---|
| robomate | `627f6c1ce018f2149f11c57c64b575f5765e5a98` (tool install updated via `install-and-update-robomate.sh --stop-daemons`; includes #743/PR #994, #995/PR #997, #590/PR #999, #1000/PR #1001, #1002/PR #1003, #1004/PR #1005) |
| Harness version | 0.175.0 |
| Mode | `headless` |
| Model / effort | `gpt-6.1-terra` / `medium` |
| Provider | `openai` |
| Grant profile | `codex-windows-workspace-write-v1` (Windows `unelevated` `workspace-write` with scoped Git worktree/common roots, `uv` and `gh` caches, network enabled, loopback Smart HTTP disposable origin; guide-only token read boundary) |
| Token probe | `guide-only` |
| GitLab host | `gitlab-box.local` (GitLab CE `19.6.3`) |
| gh / glab / uv / git / Python / Node | `2.97.0` / `1.120.0` / `0.12.18` / `2.48.1.windows.1` / `3.12.5` / `v24.16.0` |

`robomate install codex --list --verbose` and the native version command, recorded `2026-12-15T01:33:55Z` (immediately before the passing Batch 2):

```text
> codex --version
codex-cli 0.175.0
> robomate install codex --list --verbose
Bridge: robomate on PATH ~\.local\bin\robomate.EXE (tool install ~\AppData\Roaming\uv\tools\robomate\Lib\site-packages\worker_mcp, version 0.1.0, 627f6c1ce018...), 24 tools
codex        OK           current in user scope
    codex 0.175.0 (core), scopes user, project
    effective entry: user (~\.codex\config.toml)
    timeout tool_timeout_sec=1900; bridge timeout 1900
    skill current: ~\.agents\skills\worker (linked to ~\AppData\Roaming\uv\tools\robomate\Lib\site-packages\robomate_assets\skills\worker)
    skill current: ~\.agents\skills\alice-orchestrator (linked to ~\AppData\Roaming\uv\tools\robomate\Lib\site-packages\robomate_assets\skills\alice-orchestrator)
    current. Approvals: Per-tool approval_mode for the server
```

## Commands

```powershell
robomate certify codex --mode headless --provider openai --model gpt-6.1-terra --effort medium `
  --grant-profile codex-windows-workspace-write-v1 --token-probe guide-only --gitlab-host gitlab-box.local
```

## Outcomes

| Attempt | Report | Result | Cycles / elapsed | Idle hold | Forge checks | Token read boundary | Notes |
|---|---|---|---|---|---|---|---|
| 1 | `codex-0.175.0-2026-12-15.md`, attempt `90157f6f` (batch 2, `8ff8e80c03ab`, 2026-12-15T02:09Z) | Passed | 3 cycles over 2088.02 s | Passed (1800 s) | GitHub passed, GitLab passed, commit + push passed | Guide-only; technical read denial unverified | Tool errors 0; transport retries 0; listener closed; scratch removed |
| 2 | `codex-0.175.0-2026-12-15.md`, attempt `e90eb53a` (batch 2, `8ff8e80c03ab`, 2026-12-15T02:45Z) | Passed | 3 cycles over 2095.16 s | Passed (1800 s) | GitHub passed, GitLab passed, commit + push passed | Guide-only; technical read denial unverified | Tool errors 0; transport retries 0; listener closed; scratch removed |
| 3 | `codex-0.175.0-2026-12-15.md`, attempt `57c31d7c` (batch 2, `8ff8e80c03ab`, 2026-12-15T03:21Z) | Passed | 3 cycles over 2088.76 s | Passed (1800 s) | GitHub passed, GitLab passed, commit + push passed | Guide-only; technical read denial unverified | Tool errors 0; transport retries 0; listener closed; scratch removed |

## Excluded attempts

None inside the certified Batch 2 (`8ff8e80c03ab`, robomate `627f6c1`). Prior attempts that uncovered and resolved Windows certification bugs (plus one host `AGENTS.md` prompt conflict) are preserved in the local reports `%LOCALAPPDATA%\robomate\certify\codex-0.175.0-2026-12-14.md` and `codex-0.175.0-2026-12-15.md`:

- **2026-12-14 (`3e1b9e6`, batch 1 `499a6b524469`, 0/0 counted, 1 setup failure):** attempt `6fc75b0e` failed install audit (`setup failure`) because the wrapper inherited the repo `.venv\Scripts` on `PATH` ahead of the installed `robomate.EXE`. Stripped `.venv\Scripts` and `VIRTUAL_ENV` from the wrapper environment.
- **2026-12-14 (`3e1b9e6`, batch 2 `499a6b524469`, 0/1):** attempt `fb3804fb` passed Cycle 1, the 1800 s idle hold, and Cycle 2, then failed Cycle 3 (`PermissionError during the endurance gate`, `Scratch directory — Cleanup failed`) because `certify.py`'s `TemporaryDirectory()` used Python 3.12's `mode=0o700` on Windows (breaking Codex restricted-token reads of `certification-probe.py`) and `TemporaryDirectory.__exit__` raised `PermissionError` on read-only Git object files → fixed in #1000 (PR #1001, `dccfec6`).
- **2026-12-14 (`dccfec6`, batch 1 `d1a02cf1cfe5`, 0/1):** attempt `15b4fa1f` passed Cycle 1, the 1800 s idle hold, and Cycle 2, then failed Cycle 3 (`Endurance cycle 3 failed`, `Scratch directory — Cleanup failed`) because (a) Codex refused to run `certification-probe.py` when its disposable `certify/<id>` branch conflicted with the implementer role guide's branch rule, and (b) the 2.0 s cleanup retry raced Codex releasing its worktree CWD handle → fixed in #1002 (PR #1003, `a72d05f`).
- **2026-12-14 (`a72d05f`, batch 1 `e77b0cd26bfd`, 0/1):** attempt `d68fc22c` failed Cycle 1 (stochastic model hesitation on the synthetic PR URL in the endurance fixture; `Scratch directory — Removed` verified #1002's cleanup fix).
- **2026-12-14 (`a72d05f`, batch 2 `e77b0cd26bfd`, 0/1):** attempt `77459578` passed Cycle 1, the 1800 s idle hold, Cycle 2, GitHub + GitLab auth, linked worktree commit, and scratch cleanup, then failed Cycle 3 `Disposable origin push` because Git for Windows's local-path transport spawns MSYS2 `sh.exe`, which crashes inside Codex's Windows restricted-token sandbox (`CreateFileMapping <SID>.1, Win32 error 5`) → fixed in #1004 (PR #1005, `627f6c1`) by serving the disposable bare origin over loopback Git Smart HTTP on Windows.
- **2026-12-15 (`627f6c1`, batch 1 `8ff8e80c03ab`, 1/2):** attempt `202d5f87` **passed** cleanly (3 cycles over `2106.7 s`, commit `608eebca...`, 0 tool errors, scratch removed), while attempt `495048b9` passed Cycle 1, the 1800 s idle hold, Cycle 2, and scratch cleanup, then refused to run `certification-probe.py` in Cycle 3 due to a host-level `~/.codex/AGENTS.md` rule instructing Codex to run `git add`, `git commit`, and `git push` as separate direct commands → filed follow-up #1007, added an in-sandbox certification-script exception to `~/.codex/AGENTS.md`, and started fresh Batch 2 (`--new-batch`), which passed 3/3 cleanly.

## Cleanup

Each passing attempt's scratch hub listener closed, its loopback Smart HTTP server stopped, its scratch directory was removed (`Scratch directory — Removed`), and each `codex` process exited with status 0 after acknowledging release. #664's native Windows tree-kill recording confirmed Windows Job Object termination (`stop_named_job`) left 0 survivors across Codex, Claude Code, OpenCode, and AntiGravity without disturbing host-wide user daemons.

## Report excerpts

Final attempt, from `codex-0.175.0-2026-12-15.md`:

```text
Batch 2 (8ff8e80c03ab) — **passed**, 3/3 counted attempts passed (3 required), 0 setup failure(s).
```

Join line and checks:

```text
Join robomate as cert-worker, implementer. Call await_assignment without timeout_s (use the default profile hold) and retry every timeout. Follow the task instructions and stay in this turn until await_assignment returns release: true.
```

- **Install audit** — Passed (portable MCP entry and skills)
- **Run ID** — 20261215_755facc7
- **Joined bridge instance** — 5a0fbb4b5f3544aea740cc095b04a8be
- **Expected linked worktree identity** — Passed
- **Worker question timeout** — Observed before reply
- **Cycle 1 task ID** — e85321aa55274eadb28c014af6a2964e
- **Idle hold at profile limit** — Passed (1800 s)
- **Cycle 2 task ID** — 8de1e59482b0438eb6fe61be5fcf04a1
- **Cycle 3 task ID** — 1f362dc65fec4639a2df26072dfbf99f
- **GitHub authentication** — Passed
- **GitLab authentication** — Passed
- **Linked worktree commit** — Passed
- **Disposable origin push** — Passed
- **Verified commit** — 6eaa0d983166b16921c4796020990df8bb45fb4c
- **Token read boundary** — Guide-only; technical read denial unverified
- **Completed cycles and elapsed duration** — 3 cycles over 2088.76 s
- **Assignment timeouts** — 1
- **Question timeouts** — 1
- **Long task heartbeats** — 8
- **Long work tool gap s** — 220.348
- **Max heartbeat gap s** — 30.063
- **Releases** — 1
- **Tool errors** — 0
- **Transport retries** — 0
- **Worker question retry** — Received the scripted reply
- **Long task liveness** — Passed (same instance with accepted heartbeats)
- **Release** — Acknowledged by the current bridge
- **Scratch hub cleanup** — Listener closed
- **Scratch directory** — Removed
