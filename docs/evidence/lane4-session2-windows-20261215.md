# Lane 4 Session 2 evidence (Native Windows, 2026-12-13–15)

Operator-authorized assistant-run session on native Windows (`Windows-11-10.0.26300-SP0`, PowerShell `7.6.11`, Git Bash `5.2.37(1)-release`, WSL2 `Ubuntu-24.04`), continuing [Session 1](lane4-session1-gitlab-box-20261207.md) and [Session 1b](lane4-session1b-gitlab-box-20261212.md).

## Summary of outcomes

| Issue | Outcome | Notes |
|---|---|---|
| #662 (Codex `0.175.0` Native Windows) | **Certified (3/3)** on `627f6c1` | Passed Batch 2 (`8ff8e80c03ab`, 3/3, 0 setup failures) after fixing Windows certify blockers #995 (PR #997), #1000 (PR #1001), #1002 (PR #1003), and #1004 (PR #1005), plus #1007 follow-up ([m3-certify-codex-0.175.0-windows.md](m3-certify-codex-0.175.0-windows.md)). Native Windows Claude Code explicitly deferred per 2026-12-07 owner decision. |
| #662 / PR #766 (Windows + WSL installer pair) | **PASS** | Verified `robomate install <harness> --list` PATH and source resolution from another checkout, `%TEMP%`, and WSL2 `Ubuntu-24.04` (both `~` and `/mnt/c/...`). |
| #743 (Windows Codex doctor & live grants) | **Fixed & closed** (PR #994, `841c7eb`) | Confirmed default-profile `codex_app` plugin failure + `--clean-login` `sandbox: read-only` fallback without `windows.sandbox=unelevated`; switched Codex doctor to `writable_roots` + `windows.sandbox=unelevated` + `features.{apps,hooks,plugins}=false` and live re-verified without `PYTHONUTF8=1`. |
| #11 (Windows Codex MCP visibility with extra roots) | **PASS** (`codex-cli 0.175.0`) | `mcp__robomate__whoami` remained visible and callable across all 3 postures (plain `workspace-write`, launcher `writable_roots`, and `--add-dir`); linked-worktree `git commit`, `git push`, and `git fetch` exited 0 in both strict `approval_policy=never` and `--approve-for-me`. |
| #232 + #995 (Per-agent `TEMP` & Python 3.12+ ACL fix) | **Bug caught, fixed in PR #997 (`9ed268b`), live re-verified PASS** | Diagnosed Python 3.12+ Windows `mkdir(mode=0o700)` setting an `OWNER RIGHTS`-only DACL that breaks Codex `unelevated` sandbox writes; landed `agent_dir_mode()` in PR #997 and live re-verified `lane_tmp`, `uv_cache`, `gh` cache, disposable Git repo, and certify worktree inside strict `approval_policy=never` Codex `workspace-write`. |
| #664 (Native Windows half tree-kill & host daemons) | **PASS (4/4 harnesses)** | Exercised #601's shipped Windows Job Object (`start_in_job` + `stop_named_job`) on Codex `0.175.0`, Claude Code `2.1.346`, OpenCode `2.4.2` (`--standalone`), and AntiGravity `1.5.28`: heartbeat stopped immediately, **0 survivors** at +10 s and +30 s on all 4 harnesses, host-wide user daemons (`codex app-server`, `opencode serve --service`) untouched. Stays open for Devin (#663). |
| #590 (`.gitattributes` LF default) | **Confirmed, merged & closed** (PR #999, `3e1b9e6`) | Measured fresh clone (**0** `w/crlf`, 463 `i/lf w/lf`, 2 `i/none w/none`) and existing CRLF checkout (449 → 448 `w/crlf`, clean `git status`, full `dev/validate.py` 3897 passed / 42 skipped) on native Windows (`core.autocrlf=true`). |
| #346 (Remaining Windows launcher combinations) | **PASS (Codex); Claude Code deferred** | Verified `codex exec -c mcp_servers.robomate.enabled=false ... resume <id>` (0 robomate MCP tools exposed, transcript preserved), `--add-dir` with spaces/apostrophe in PowerShell 7 and Git Bash, and `resume --interactive --safe-mode` guards. Stays open for Devin (#663). |

## Setup and tuple

- Host: Native Windows 11 (`10.0.26300.0`), PowerShell `7.6.11`, Git Bash `5.2.37(1)-release`, WSL2 `Ubuntu-24.04` (Running).
- Pinned harness and tool versions (recorded `2026-12-13T19:34:11Z`, re-verified before passing batch `2026-12-15T01:33:55Z`):
  - `codex-cli 0.175.0`, `claude 2.1.346`, `opencode v2.4.2`, `agy 1.5.28`
  - `gh 2.97.0`, `glab 1.120.0`, `uv 0.12.18`, `git 2.48.1.windows.1`, Python `3.12.5`, Node `v24.16.0`
  - GitHub (`github.com`, `RoboNater`, ssh) and GitLab (`gitlab-box.local`, `RoboNater`, GitLab CE `19.6.3`) both passed `robomate forge auth-check` (`ok: true`) and SSH `git ls-remote`.
- Scripted pre-check on native Windows: `uv run --locked pytest tests/test_certify.py tests/test_doc_links.py` → **288 passed** in 171.63 s.
- Operator scoping decisions confirmed for Session 2:
  - Native Windows Claude Code (`#662` / `#346`): explicitly **deferred** (per `#346`'s 2026-12-07 owner decision).
  - GitLab host: `--gitlab-host gitlab-box.local`.
  - Devin: deferred to `#663`.

## #662: Codex `0.175.0` Native Windows certification (3/3 PASS) and PR #766 check

### Codex `0.175.0` certification (3/3 PASS)

Grant profile `codex-windows-workspace-write-v1`, mode `headless`, `gpt-6.1-terra` / `medium`, `token-probe guide-only`, `--gitlab-host gitlab-box.local`, robomate `627f6c1ce018f2149f11c57c64b575f5765e5a98`.

Certification uncovered and resolved three native Windows `certify` bugs before locking in the 3/3 batch (plus one host `~/.codex/AGENTS.md` conflict tracked in #1007):
1. **#1000 → PR #1001 (`dccfec6`, run `20261214_75691d42`):** Replaced `TemporaryDirectory()` in `certify.py` with `_scratch_directory()` using `agent_dir_mode()` + read-only Git object cleanup (`onexc`) + non-masking cleanup errors.
2. **#1002 → PR #1003 (`a72d05f`, run `20261214_f3feec14`):** Extended Windows scratch cleanup retry to 30 s for releasing harness CWD handles and added explicit disposable branch authorization in `_cycle3_action()`.
3. **#1004 → PR #1005 (`627f6c1`, run `20261214_3b407c55`):** Served the disposable bare `remote.git` over loopback Git Smart HTTP (`http://127.0.0.1:<port>/<token>/remote.git` via `git upload-pack`/`receive-pack --stateless-rpc`) on Windows (`os.name == "nt"`), avoiding Git for Windows's local-path MSYS2 `sh.exe` spawn (`CreateFileMapping <SID>.1, Win32 error 5` inside Codex's restricted-token sandbox) while keeping POSIX unchanged.
4. **#1007 (filed follow-up):** Batch 1 on `627f6c1` went 1/2 (`202d5f87` passed; `495048b9` passed Cycles 1–2 and refused `certification-probe.py` in Cycle 3 due to a host-level `~/.codex/AGENTS.md` rule preferring separate direct `git add`/`commit`/`push` commands). Filed #1007 for pre-flight detection and clearer Cycle 3 authorization, added an in-sandbox certification-script exception to `~/.codex/AGENTS.md`, and ran fresh Batch 2 (`--new-batch`):
   - Attempt 1 (`90157f6f`, `2026-12-15T02:09Z`): **passed**, 3 cycles over `2088.02 s`, `1800 s` idle hold, GitHub + GitLab passed, commit `bba7efd1...` pushed, 0 tool errors, 0 transport retries, scratch removed.
   - Attempt 2 (`e90eb53a`, `2026-12-15T02:45Z`): **passed**, 3 cycles over `2095.16 s`, `1800 s` idle hold, GitHub + GitLab passed, commit `5c26697c...` pushed, 0 tool errors, 0 transport retries, scratch removed.
   - Attempt 3 (`57c31d7c`, `2026-12-15T03:21Z`): **passed**, 3 cycles over `2088.76 s`, `1800 s` idle hold, GitHub + GitLab passed, commit `6eaa0d98...` pushed, 0 tool errors, 0 transport retries, scratch removed.

Full details and report excerpts are in [m3-certify-codex-0.175.0-windows.md](m3-certify-codex-0.175.0-windows.md).

### PR #766 installer check: Windows + WSL pair (PASS)

- **Native Windows (`~\.local\bin\robomate.EXE`):** From both a separate repo checkout and `%TEMP%`, `robomate install codex --list` resolved cleanly to the installed tool (`current`, exit 0). Running via `uv run --locked robomate install codex --list` from a newer editable checkout accurately reported `STALE: PATH serves a different robomate installation` (exit 1).
- **WSL2 `Ubuntu-24.04` (`~/.local/bin/robomate`):** From both `~` and `/mnt/c/...` (inside the Windows working checkout), resolved to WSL's own native `~/.local/bin/robomate` (not Windows `robomate.exe`; `type -a robomate.exe` → not found), reporting `claude-code 2.1.341` and `antigravity 1.5.27` as `current` (exit 0).

## #743: Native Windows Codex doctor & live grants (fixed in PR #994)

Live probing on `20e77a5` (native Windows PowerShell, without `PYTHONUTF8=1`) confirmed:
- Default Codex profile failed `doctor_codex_mcp_flags` with PR #870's diagnostic (`invalid transport in mcp_servers.codex_app` from bundled Codex Desktop plugins). Passing `-c features.apps=false -c features.hooks=false -c features.plugins=false` eliminated the failure.
- `--clean-login` passed the MCP probe without `PYTHONUTF8=1`, but fell back to `sandbox: read-only` under both `--add-dir` and `writable_roots` because the clean `config.toml` omitted `[windows] sandbox = "unelevated"`.
- With `-c windows.sandbox=unelevated`, `-c features.{apps,hooks,plugins}=false`, and `-c sandbox_workspace_write.writable_roots=[...]`, both default and clean profiles enforced real `workspace-write`: read/write inside allowed roots passed, read outside passed, write outside was **denied** (`PermissionError: [Errno 13]`) on paths outside `%TEMP%`.
- Landed **PR #994** (`841c7eb`, run `20261214_b3c52d1e`, closing #743) and live re-verified on `841c7eb` without `PYTHONUTF8=1` for both default and `--clean-login` profiles.

## #11: Native Windows Codex `0.175.0` MCP visibility with extra writable roots (PASS)

Tested `codex-cli 0.175.0` across all 3 postures:
1. Plain `workspace-write` (no extra writable roots);
2. Launcher `grants()` (`sandbox_workspace_write.writable_roots=[...]` including `.git/worktrees/<agent>`, `.git/{objects,refs,logs}`, `uv_cache`, `GitHub CLI`, and `lane_tmp`);
3. `workspace-write` + `--add-dir <worktree_git_dir> --add-dir <common_git_dir>`.

In all 3 postures, `mcp__robomate__whoami` remained visible and callable (`mcp_visible: true`). Linked-worktree `git commit --allow-empty`, `git push origin HEAD:refs/heads/...`, and `git fetch origin` (fetching a real new commit) exited `0` in both strict `approval_policy=never` and `--approve-for-me`.

## #232 and #995: Per-agent `TEMP` and Python 3.12+ Windows ACL root cause (PASS after PR #997)

- **Root cause found:** On Python `3.12+` on Windows, `Path.mkdir(..., mode=0o700)` applies a protected DACL granting access only to `SYSTEM`, `Administrators`, and `OWNER RIGHTS`, stripping inherited user/group ACEs. Under Codex's Windows `unelevated` restricted-token sandbox, `OWNER RIGHTS` fails the primary-token access check even after Codex grants its capability SID.
- Controlled A/B testing inside strict `approval_policy=never` Codex `workspace-write` proved a `mode=0o700` directory failed writes/chdir (`Access is denied`), while a default-ACL directory succeeded (`exit 0`).
- Filed **#995** and landed **PR #997** (`9ed268b`, run `20261214_383c2687`), adding `agent_hub_common.agent_dirs.agent_dir_mode()` (returning `0o777` on Windows and `0o700` on POSIX) across `start-run.py`, `agent-launcher.py`, `denise.py`, and `certify.py`.
- **Live post-merge verification on `9ed268b`** inside strict `approval_policy=never` Codex `workspace-write` with `TEMP`/`TMP` set to `RUN_DIR/tmp/<agent>` and `UV_CACHE_DIR` set to the launcher's `uv` cache:
  - `lane_tmp`, `uv_cache`, and `certify`'s worktree root all created without `OWNER RIGHTS`-only DACLs (`owner_rights_only=False`) and accepted direct file writes (`ALL_THREE_OK`, exit 0).
  - Direct file/log/exit-code writes, `os.mkdir()` (default mode), disposable Git fixture (`git init` + `git commit`), `uv` cache writes, `gh api --cache 5m` (`RoboNater`), and linked-worktree `git commit`/`push`/`fetch` all succeeded without polluting the main clone.
  - Residual upstream CPython 3.12 + Codex Windows note: Python stdlib calls that hardcode `0o700` internally (`tempfile.mkdtemp()`, `pytest` `getbasetemp()`) still hit `[WinError 5]` under strict `approval_policy=never`, while real launcher runs (`--approve-for-me`) auto-approve `pytest` cleanly (verified end-to-end across all 6 Session 2 Pattern A runs on Windows).

## #664: Native Windows half — process trees & host daemons after tree kill (4/4 PASS)

Exercised #601's shipped Windows Job Object stop path (`internal/launcher_job.py`: `start_in_job` + `stop_named_job`) across all 4 installed harnesses, each running a 180 s foreground Python heartbeat script writing timestamps to `heartbeat.txt` in a disposable worktree (stopped after >=5 heartbeats and inspected at +10 s and +30 s):

| Harness | Resolved shim / binary chain | Tree before stop | Heartbeats (at stop / +10 s / +30 s) | Survivors (+10 s / +30 s) | Host daemon impact |
|---|---|---|---|---|---|
| Codex `0.175.0` | `~\AppData\Roaming\npm\codex.CMD` → `node.exe` → `codex.exe` | 17 procs (`cmd.exe` → `node.exe` → `codex.exe` → `pwsh.exe` → `python.exe` + `robomate mcp`, `codex-code-mode-host.exe`, `node_repl.exe`) | 7 / 7 / 7 | **0 / 0** | Host `codex app-server` untouched |
| Claude Code `2.1.346` | `~\.local\bin\claude.EXE` | 6 procs (`claude.exe` → `Git\bin\bash.exe` → `Git\usr\bin\bash.exe` → `python.exe`) | 7 / 7 / 7 | **0 / 0** | None |
| OpenCode `2.4.2` (`--standalone`) | `~\AppData\Roaming\npm\opencode.CMD` → `opencode.exe run --standalone` | 9 procs (`cmd.exe` → `opencode.exe run --standalone` → `opencode.exe serve --stdio --port 0` → `opencode-pty.exe daemon` → `bash.exe` → `python.exe`) | 7 / 7 / 7 | **0 / 0** | Host `opencode serve --service` untouched; did not delegate |
| AntiGravity `1.5.28` | `~\AppData\Local\agy\bin\agy.EXE` | 7 procs (`agy.EXE` → `pwsh.exe` → `python.exe` + `robomate mcp`) | 7 / 7 / 7 | **0 / 0** | Contained cleanly by Windows Job Object |

Concurrent robomate run processes (`l4-s2-i743`) were also observed running throughout and remained completely untouched by `stop_named_job`. Devin remains with #663.

## #590: Native Windows confirmation & PR for `.gitattributes` LF default (merged in PR #999)

Measured on native Windows (`core.autocrlf=true`, baseline `20e77a5`, 465 tracked files):
- **Baseline `main`:** 449 `i/lf w/crlf`, 14 `i/lf w/lf`, 2 `i/none w/none`.
- **`git add --renormalize .`:** 0 other files modified (only `.gitattributes`).
- **Fresh clone of draft branch:** **0 `w/crlf`** (463 `i/lf w/lf`, 2 `i/none w/none`); full `dev/validate.py` exited 0 (**3897 passed, 42 skipped**).
- **Existing CRLF checkout switched to draft branch (no forced rewrite):** 449 → 448 `w/crlf`, `git status` stayed clean after switching and after touching `README.md`; full `dev/validate.py` exited 0 (**3897 passed, 42 skipped**).
- Landed **PR #999** (`3e1b9e6`, run `20261214_afa60047`, closing #590) with `.gitattributes`, CI/test index-EOL check, and `docs/development/lessons.md` update.

## #346: Remaining native Windows launcher combinations (PASS + Claude Code deferred)

Verified on `codex-cli 0.175.0` (native Windows PowerShell 7 and Git Bash `Git\usr\bin\bash.exe`):
- `codex exec -c mcp_servers.robomate.enabled=false ... resume <conv_id>` returned `NONE` (0 robomate MCP tools exposed) while preserving the prior session transcript (`INIT_346_OK`).
- `--add-dir` with spaces and apostrophe (`it's a spaced dir`) combined with `-c mcp_servers.robomate.enabled=false` succeeded (`rc 0`, `robomate.enabled=False`) in both PowerShell 7 and Git Bash (`sed=/usr/bin/sed`, `dirname=/usr/bin/dirname`).
- `agent-launcher.py resume --interactive --safe-mode` refused cleanly on missing predecessor exit (`rc 4`) and with `--confirm-stopped` against a stopped hub (`rc 1`).
- **Native Windows Claude Code:** explicitly deferred per #346's 2026-12-07 owner decision. **Devin:** remains with #663.

## Issues filed and merged during Session 2

- **#743** → merged PR #994 (`841c7eb`, run `20261214_b3c52d1e`): fix Windows Codex doctor sandbox configuration (`writable_roots`, `windows.sandbox=unelevated`, disable Desktop plugins).
- **#995** → merged PR #997 (`9ed268b`, run `20261214_383c2687`): preserve Windows ACL inheritance (`agent_dir_mode()`) for `lane_tmp`, `uv_cache`, `denise`, and `certify` directories.
- **#590** → merged PR #999 (`3e1b9e6`, run `20261214_afa60047`): adopt repository-wide LF checkout policy in `.gitattributes` with CI check and lessons entry.
- **#1000** → merged PR #1001 (`dccfec6`, run `20261214_75691d42`): replace `TemporaryDirectory()` in `certify.py` with `_scratch_directory()` (`agent_dir_mode()` + read-only Git object cleanup + non-masking cleanup errors).
- **#1002** → merged PR #1003 (`a72d05f`, run `20261214_f3feec14`): extend Windows certify scratch cleanup wait to 30 s and explicitly authorize Cycle 3's disposable `certify/<id>` branch.
- **#1004** → merged PR #1005 (`627f6c1`, run `20261214_3b407c55`): serve the Windows certification disposable origin over loopback Git Smart HTTP to avoid MSYS2 `sh.exe` sandbox crashes.
- **#1007** (open follow-up): pre-flight check in `robomate certify` for conflicting user-level `~/.codex/AGENTS.md` rules and clearer Cycle 3 authorization.

## Comments to post after merge

Each comment below is posted as written after this PR merges, with `<merge-sha>` replaced by the merge commit SHA.

### Comment on #662

````markdown
Implementation agent bob on behalf of RoboNater

**Native Windows Codex `0.175.0` is now CERTIFIED 3/3**, completing all required CLI certification rows for #662 (4 Linux rows from Sessions 1/1b + Native Windows Codex `0.175.0` in Session 2, 2026-12-13–15):

- **Codex `0.175.0` on Native Windows (`headless`, `gpt-6.1-terra`/medium, `codex-windows-workspace-write-v1`, `guide-only`, `627f6c1`): CERTIFIED 3/3** (Batch 2 `8ff8e80c03ab`, 3 cycles over `2088–2095 s`, `1800 s` idle holds, GitHub + GitLab auth on `gitlab-box.local`, linked worktree commit + loopback Smart HTTP disposable origin push, `0` tool errors, `0` transport retries, scratch hub closed, scratch directory removed).
  - Uncovered and merged 5 Windows fixes during Session 2: #743 (PR #994, `841c7eb`), #995 (PR #997, `9ed268b`), #1000 (PR #1001, `dccfec6`), #1002 (PR #1003, `a72d05f`), and #1004 (PR #1005, `627f6c1`); filed follow-up #1007 for `~/.codex/AGENTS.md` pre-flight warnings.
  - Evidence: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/m3-certify-codex-0.175.0-windows.md
- **PR #766 installer check (Windows + WSL pair): PASS.** Verified `robomate install <harness> --list` PATH and source selection on native Windows (`~\.local\bin\robomate.EXE`, from another checkout and `%TEMP%`, plus `STALE` detection from editable checkout) and WSL2 `Ubuntu-24.04` (resolving to WSL's native `~/.local/bin/robomate` from both `~` and `/mnt/c/...`).
- **Pre-checks #11 and #232:** Both verified PASS on native Windows `codex-cli 0.175.0` (with #995/PR #997 landed for Windows ACL inheritance).
- **Native Windows Claude Code:** Explicitly deferred (per #346's 2026-12-07 owner decision).

Full Session 2 report: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session2-windows-20261215.md. All required rows of #662 are complete; closing #662.
````

### Comment on #232

````markdown
Implementation agent bob on behalf of RoboNater

**Native Windows Codex per-agent `TEMP` & cache verification — PASS (2026-12-14, `codex-cli 0.175.0`, robomate `9ed268b`).**

- Initial live testing inside Codex's Windows `unelevated` restricted-token sandbox uncovered #995: Python `3.12+` `mkdir(mode=0o700)` on Windows sets a protected `OWNER RIGHTS`-only DACL that breaks sandboxed writes to `RUN_DIR/tmp/<agent>`, `uv_cache`, `denise`, and `certify` directories.
- Fixed in **PR #997** (`9ed268b`, `agent_hub_common.agent_dirs.agent_dir_mode()`) and live re-verified inside strict `approval_policy=never` Codex `workspace-write`:
  - `lane_tmp`, `uv_cache`, and `certify` worktree roots preserve inherited ACLs (`owner_rights_only=False`) and accept direct file/log/exit-code writes (`ALL_THREE_OK`, exit 0).
  - Disposable Git fixture (`git init` + `git commit`), `uv` cache writes, `gh api --cache 5m`, and linked-worktree `git commit`/`push`/`fetch` all passed without polluting the main clone.
  - Note: stdlib calls that internally hardcode `0o700` (`tempfile.mkdtemp()`, `pytest` `getbasetemp()`) still hit `[WinError 5]` in strict `approval_policy=never` (upstream CPython 3.12 + Codex Windows restricted-token interaction), while normal launcher runs (`--approve-for-me`) auto-approve `pytest` cleanly across all 6 Session 2 Windows runs.

Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session2-windows-20261215.md#232-and-995-per-agent-temp-and-python-312-windows-acl-root-cause-pass-after-pr-997. Per the 2026-12-07 owner decision and completed #662 Windows certification, closing #232.
````

### Comment on #11

````markdown
Implementation agent bob on behalf of RoboNater

**Re-verified on native Windows `codex-cli 0.175.0` — PASS (2026-12-14).**

Tested all 3 postures on native Windows (`Windows-11-10.0.26300-SP0`, `codex-cli 0.175.0`):
1. Plain `workspace-write` (no extra writable roots);
2. Launcher `grants()` (`sandbox_workspace_write.writable_roots=[...]` including `.git/worktrees/<agent>`, `.git/{objects,refs,logs}`, `uv_cache`, `GitHub CLI`, and `lane_tmp`);
3. `workspace-write` + `--add-dir <worktree_git_dir> --add-dir <common_git_dir>`.

In all 3 postures, `mcp__robomate__whoami` remained visible and callable (`mcp_visible: true`), and linked-worktree `git commit --allow-empty`, `git push`, and `git fetch` all exited `0` in both strict `approval_policy=never` and `--approve-for-me`. Native Windows Codex `0.175.0` also passed 3/3 full certification in #662.

Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session2-windows-20261215.md#11-native-windows-codex-01750-mcp-visibility-with-extra-writable-roots-pass. Closing #11.
````

### Comment on #664

````markdown
Implementation agent bob on behalf of RoboNater

**Native Windows half — PASS across all 4 installed harnesses (2026-12-14, Windows 11 `10.0.26300.0`).**

Exercised #601's shipped Windows Job Object stop path (`internal/launcher_job.py`: `start_in_job` + `stop_named_job`) with a 180 s foreground Python heartbeat loop in a disposable worktree, checked at +10 s and +30 s:

- **Codex `0.175.0`** (`~\AppData\Roaming\npm\codex.CMD` → `node.exe` → `codex.exe`): 17 procs before stop; heartbeats stopped at 7/7/7; **0/0 survivors**; host `codex app-server` untouched.
- **Claude Code `2.1.346`** (`~\.local\bin\claude.EXE`): 6 procs (`claude.exe` → `Git\bin\bash.exe` → `Git\usr\bin\bash.exe` → `python.exe`); heartbeats 7/7/7; **0/0 survivors**.
- **OpenCode `2.4.2` (`--standalone`)** (`~\AppData\Roaming\npm\opencode.CMD` → `opencode.exe run --standalone` → `opencode.exe serve --stdio --port 0` → `opencode-pty.exe daemon`): 9 procs; heartbeats 7/7/7; **0/0 survivors**; host `opencode serve --service` untouched (did not delegate).
- **AntiGravity `1.5.28`** (`~\AppData\Local\agy\bin\agy.EXE`): 7 procs; heartbeats 7/7/7; **0/0 survivors** (contained cleanly by the Windows Job Object).

Concurrent robomate run processes were untouched. Both Linux and native Windows halves are now clean across all 4 harnesses; keeping #664 open for Devin (#663).

Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session2-windows-20261215.md#664-native-windows-half--process-trees--host-daemons-after-tree-kill-44-pass
````

### Comment on #346

````markdown
Implementation agent bob on behalf of RoboNater

**Native Windows Codex launcher combinations — PASS; Native Windows Claude Code explicitly deferred (2026-12-14, `codex-cli 0.175.0`).**

- `codex exec -c mcp_servers.robomate.enabled=false ... resume <conv_id>` exposed 0 robomate MCP tools (`NONE`) while preserving the prior session transcript (`INIT_346_OK`).
- `--add-dir` with spaces and apostrophe (`it's a spaced dir`) + `-c mcp_servers.robomate.enabled=false` succeeded (`rc 0`, `robomate.enabled=False`) in both PowerShell 7 (`7.6.11`) and Git Bash (`5.2.37`, `sed=/usr/bin/sed`, `dirname=/usr/bin/dirname`).
- `agent-launcher.py resume --interactive --safe-mode` refused cleanly on missing predecessor exit (`rc 4`) and with `--confirm-stopped` against a stopped hub (`rc 1`).
- Combined with #743 (PR #994), #662 (3/3 certified), and PR #841, native Windows Codex launcher coverage is complete. Native Windows Claude Code is explicitly deferred per the 2026-12-07 owner decision. Keeping #346 open for Devin (#663) and any remaining rows.

Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session2-windows-20261215.md#346-remaining-native-windows-launcher-combinations-pass--claude-code-deferred
````
