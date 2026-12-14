# Lane 4 Session 1b evidence (`gitlab-box`, 2026-12-12)

Operator-authorized assistant-run session on `gitlab-box` (Ubuntu 24.04.5 LTS, kernel `6.8.0-155-generic`, x86_64), continuing [Session 1](lane4-session1-gitlab-box-20261207.md) after #880 (PR #925), #879 (PR #932), and #883 (PR #933) merged.

## Summary of outcomes

| Issue | Outcome | Notes |
|---|---|---|
| #662 (Codex `0.174.0` Linux) | **Certified (3/3)** on `17c3d51` | Passed 1/2 on `5769f0db` and 0/1 on `22cbfa9` due to `timeout_s=60` anchoring → filed and merged #969 (PR #970, `17c3d51`), then passed 3/3 cleanly ([m3-certify-codex-0.174.0.md](m3-certify-codex-0.174.0.md)) |
| #662 (Claude Code `2.1.337` Linux) | **Certified (3/3)** on `89ad67d` | Caught standalone `sleep 210` block on `5769f0db` → merged #952 (PR #955, `22cbfa9`); caught co-located `gitlab-box.local:443` SSRF block on `22cbfa9` → filed #974 and merged PoC PR #975 (`89ad67d`, `robomate forge auth-check` + `excludedCommands: ["robomate forge*"]`), then passed 3/3 cleanly with `shell-deny` ([m3-certify-claude-code-2.1.337.md](m3-certify-claude-code-2.1.337.md)) |
| #664 / #879 (AntiGravity tree-kill re-check) | **PASS** (`agy 1.5.29`, `25deb1d`) | `agy` still runs tool shells in a separate pgid/sid; #879's `collect_descendants` + `killpg` + `terminate_descendants` killed all descendants immediately (0 survivors at +10 s and +30 s, heartbeat stopped at 5 lines) |
| #883 → #953 (nonexistent `gh`/`uv` cache live check) | **Bug caught, fixed in PR #954 (`f692160`), live re-verified 4/4 PASS** | Codex `0.174.0` `bwrap` failed every shell command when granted `gh` or `uv` cache dir did not exist; PR #954 added `prepare_sandbox_caches` + `grant_directory`, re-verified live on both Claude Code `2.1.337` and Codex `0.174.0` |
| #906 (`lane_tmp_root` live check on Linux) | **PASS (4/4 checks)** | Verified refusal at 100 > 72 bytes, two live runs on `RoboNater/robo-agents-sandbox` (PRs #52 and #53) with mode `0700` dirs, verified `TMPDIR`/`TEMP`/`TMP`, working Claude Code sandboxed Bash, cleanup hint, and separate `<run_id>` dirs |

## Setup and tuple

- Host: `gitlab-box`, Ubuntu 24.04.5 LTS, Linux `6.8.0-155-generic` x86_64.
- Pinned harness and tool versions (recorded 2026-12-12T03:52:48Z):
  - Claude Code `2.1.337` (unchanged from #567)
  - Codex `0.174.0` (unchanged from #567)
  - OpenCode `2.4.2` (unchanged from #567; already certified 3/3)
  - AntiGravity `1.5.29` (used for the #879/#664 tree-kill re-check; `1.5.25` already certified 3/3)
  - `gh 2.106.1`, `glab 1.135.0`, `uv 0.13.7`, `git 2.43.0`, Python `3.12.3`, GitLab CE `19.6.2` on `gitlab-box.local`
- Robomate revisions used during the session:
  - `5769f0db` (initial active install: includes #880, #879, #883, #796)
  - `25deb1d` (repo HEAD for #879 re-check and #906 runs)
  - `f692160` (after #953 / PR #954)
  - `22cbfa9` (after #952 / PR #955)
  - `17c3d51` (after #969 / PR #970 — certified Codex `0.174.0` 3/3)
  - `89ad67d` (after #974 PoC PR #975 — certified Claude Code `2.1.337` 3/3)
- Scripted pre-check: `uv run --locked pytest tests/test_certify.py tests/test_doc_links.py` → 192 passed in 8.62 s.

## #662: Codex `0.174.0` Linux certification (3/3 PASS)

Grant profile `codex-linux-workspace-write-v2` (matching `-v1` plus `default_gh_cache()` from #883), mode `headless`, `gpt-6.1-terra` / `medium`, `token-probe guide-only`, `--gitlab-host gitlab-box.local`.

1. **Initial runs on `5769f0db` and `22cbfa9` (after #880):**
   - Attempt `a7e75629` (`5769f0db`, 04:28Z): **passed** (3 cycles over 2065 s, 1800 s hold, 0 tool errors).
   - Attempts `bb98f35e` (`5769f0db`, 05:01Z) and `c78dc1cd` (`22cbfa9`, 06:43Z): **failed** (`Idle hold did not reach the published profile limit`). In all 3 attempts, Codex invented `{"timeout_s": 60}` on its initial `await_assignment` call, and in 2 of 3 attempts stayed anchored on `timeout_s=60` across 30 retries instead of switching to `1800`.
2. **Fix (#969 / PR #970, `17c3d51`):**
   - Filed #969 and ran robomate run `20261212_40fd2aaa` (merged PR #970, `17c3d51`), updating `certify.py`'s join line and `endurance.py`'s idle-hold wording to explicitly tell the worker to omit `timeout_s`.
3. **Certified batch on `17c3d51` (`Batch 1`, fingerprint `be3217c228cb`, 3/3 PASS):**
   - All `await_assignment` calls omitted `timeout_s` (`arguments: {}`).
   - Attempt 1 (`9a70c6ac`, 17:44Z): **passed**, 3 cycles over 2065.92 s, 1800 s hold, GitHub + GitLab passed, commit `a3ab3c9d...` pushed, 0 tool errors, 0 transport retries.
   - Attempt 2 (`c835781d`, 18:20Z): **passed**, 3 cycles over 2067.3 s, 1800 s hold, GitHub + GitLab passed, commit `371e10d7...` pushed, 0 tool errors, 0 transport retries.
   - Attempt 3 (`41f72662`, 18:55Z): **passed**, 3 cycles over 2068.91 s, 1800 s hold, GitHub + GitLab passed, commit `c0a0e468...` pushed, 0 tool errors, 0 transport retries.

Full details and report excerpts are in [m3-certify-codex-0.174.0.md](m3-certify-codex-0.174.0.md).

## #662: Claude Code `2.1.337` Linux certification (3/3 PASS)

Grant profile `claude-code-linux-sandbox-v3` (auto-mode Linux shell sandbox with `failIfUnavailable`, `denyRead` on token and canary dirs, `allowWrite` on disposable origin, scoped Git roots, `uv` cache, and `gh` cache, `allowedDomains` for GitHub and `gitlab-box.local`, and `excludedCommands: ["robomate forge*"]`), mode `print`, `claude-sonnet-5-5` / `medium`, `token-probe shell-deny`, `--gitlab-host gitlab-box.local`.

1. **Attempt `0555b498` (`5769f0db`, 2026-12-12T04:24Z) — uncovered #952:**
   - Cycle 1 and the 1780 s idle hold passed.
   - In Cycle 2, PR #925's foreground `sleep 210` command was explicitly rejected by Claude Code `2.1.337` (`<tool_use_error>Blocked: standalone sleep 210...</tool_use_error>`), refuting PR #925's unverified `"checked on Claude Code 2.1.337"` comment (flagged in #662's 2026-12-11 post-run review note).
   - Live 130 s probe on Claude Code `2.1.337` (`python3 -c "import time; time.sleep(130); print('DONE_130')"` with `timeout=300000`) confirmed Python sleep runs to completion in foreground (`is_backgrounded: false`, `duration_ms: 130050`, exit 0).
   - Filed #952 and ran robomate run `20261212_9327e47e` (merged PR #955, `22cbfa9`).
2. **Attempt `dbc7bf22` (`22cbfa9`, 2026-12-12T06:46Z) — Cycle 1–2, GitHub, commit/push, `shell-deny` PASS; co-located GitLab blocked:**
   - Passed Cycle 1 (1780 s idle hold), Cycle 2 (210 s foreground Python sleep, confirming #952), GitHub auth, linked worktree commit (`50fc49bf...`) and disposable origin push, `shell-deny` token read boundary, 0 tool errors, clean exit 0.
   - Failed only `gitlab_auth`: `gitlab-box.local` resolves to this host's own IP addresses (its local/IPv6 interface addresses), and Claude Code's Linux sandbox HTTP proxy unconditionally blocks outbound connections to the host's own addresses (`deny network-outbound gitlab-box.local:443 (resolved to one of this host's addresses)`). Isolated probes confirmed `allowLocalBinding: true` does not override this on Linux.
3. **Proof-of-concept authorized forge CLI (#974 / PR #975, `89ad67d`):**
   - Filed #974 (precursor to #404) and landed PoC PR #975 (`89ad67d`), adding `robomate forge auth-check` and instructing Claude Code certify Cycle 3 to invoke it as a standalone top-level command before running `certification-probe.py` inside the sandbox.
   - Live probing on Claude Code `2.1.337` confirmed that `sandbox.excludedCommands: ["robomate forge*"]` matches standalone `robomate forge auth-check`, keeps `denyRead` active on the canary directory, and forces chained commands (`robomate forge ... && cat <canary>`) back inside the sandbox.
4. **Certified batch on `89ad67d` (`Batch 1`, fingerprint `cd6071fc012a`, 3/3 PASS):**
   - Attempt 1 (`1258ab3d`, 2026-12-13T00:51Z): **passed**, 3 cycles over 2042.89 s, 1780 s hold, GitHub + GitLab passed, commit `a88c1965...` pushed, `shell-deny` passed, 0 tool errors, 0 transport retries.
   - Attempt 2 (`082fcd8b`, 2026-12-13T01:26Z): **passed**, 3 cycles over 2044.54 s, 1780 s hold, GitHub + GitLab passed, commit `0bd4a5b4...` pushed, `shell-deny` passed, 0 tool errors, 0 transport retries.
   - Attempt 3 (`4e2086fa`, 2026-12-13T02:01Z): **passed**, 3 cycles over 2043.27 s, 1780 s hold, GitHub + GitLab passed, commit `84fd2e1a...` pushed, `shell-deny` passed, 0 tool errors, 0 transport retries.

Full details and report excerpts are in [m3-certify-claude-code-2.1.337.md](m3-certify-claude-code-2.1.337.md).

## #664 / #879: AntiGravity `1.5.29` tree-kill re-check (PASS)

Re-ran the #664 Linux heartbeat probe on `agy 1.5.29` (`gemini-4-hydrogen` / `medium`, `--dangerously-skip-permissions`, new POSIX session) using #879's shipped stop sequence (`launcher_common.posix_process_identity`, `launcher_common.collect_descendants`, `os.killpg(pid, SIGKILL)`, `launcher_common.terminate_descendants`) from robomate `25deb1d` (recorded 2026-12-12T03:54:44Z):

- **Before kill (4 processes):** `agy` (`pgid=sid=631981`), `robomate mcp --harness antigravity` (same group), plus `bash -c 'for i in $(seq 180); ...'` and `sleep 1` in their own `setsid` group/session (`pgid=sid=632038`).
- **Stop:** `collect_descendants(631981)` captured all 3 descendant PIDs (`robomate mcp`, `bash`, `sleep`); `terminate_descendants` returned `True` with `heartbeat.txt` at 5 lines.
- **After kill (+10 s and +30 s):** `heartbeat.txt` stayed at 5 lines (stopped immediately); **0 survivors** at +10 s and +30 s.

## #883 → #953: Linux nonexistent `gh` and `uv` cache grants (bug caught, fixed, 4/4 PASS)

Exercised the additional live check flagged in #662's 2026-12-11 comment: running `scripts/agent-launcher.py`'s `grants()` with `XDG_CACHE_HOME` pointed at a fresh temp directory where `<xdg>/gh` (and/or `<xdg>/uv`) does not exist yet (leaving `~/.cache/gh` untouched).

### Before #953 (on `25deb1d` / #883)

| Harness | `<xdg>/uv` exists, `<xdg>/gh` missing (`echo`) | `<xdg>/uv` exists, `<xdg>/gh` missing (`gh api --cache 5m`) | Both `<xdg>/uv` and `<xdg>/gh` exist (`gh` + `uv` write) |
|---|---|---|---|
| Claude Code `2.1.337` | Pass (`SANDBOX_OK`, exit 0) | Pass (`RoboNater`, exit 0; `<xdg>/gh` stays absent) | Pass (`RoboNater`, `BOTH_OK`, 1 cache file created) |
| Codex `0.174.0` | **FAIL** (exit 1): `bwrap: Can't bind mount .../<xdg>/gh: No such file or directory` | **FAIL** (exit 1): same `bwrap` bind-mount error; shell never starts | Pass (`RoboNater`, `BOTH_OK`, 1 cache file created) |

The same `bwrap` error occurred on Codex when `<xdg>/uv` did not exist yet.

### After #953 (PR #954, `f692160`, robomate run `20261212_566becf0`)

PR #954 added `grant_directory` (emitting only existing directories from `grants()`) and `prepare_sandbox_caches` (creating missing `gh`/`uv` cache dirs in `start`, `resume`, `ask`, and `post_run` launch paths). Live re-verification (2026-12-12T05:40:08Z):

| Harness | Fresh `XDG_CACHE_HOME` (neither `gh` nor `uv` existed) + `prepare_sandbox_caches` | `<xdg>/gh` is a regular file (collision) + `prepare_sandbox_caches` |
|---|---|---|
| Claude Code `2.1.337` | **PASS** — both dirs created, `gh api --cache 5m` wrote 1 cache file, `uv` cache write succeeded (`RoboNater`, `RECHECK_953_OK`) | **PASS** — non-directory omitted cleanly, shell succeeded (`SANDBOX_STILL_WORKS`) |
| Codex `0.174.0` | **PASS** — both dirs created, `gh api --cache 5m` wrote 1 cache file, `uv` cache write succeeded (`RoboNater`, `RECHECK_953_OK`) | **PASS** — non-directory omitted cleanly, shell succeeded (`SANDBOX_STILL_WORKS`) |

## #906: `lane_tmp_root` live check on Linux (4/4 PASS)

Ran on `gitlab-box` (`25deb1d`) against `RoboNater/robo-agents-sandbox` with small models (`alice` and `bob` = Claude Code `claude-haiku-5-5`/medium, `charlie` = Codex `gpt-6-luna`/medium) and long lane names whose default `<run_dir>/tmp/<agent>` paths exceed 72 bytes (`96–100` bytes):

1. **Check 1 (refusal without `lane_tmp_root`):** `start-run.py` exited 1 before creating the run directory or starting any agent:
   `start-run: error: lane tmp directory .../i906-long-lane-name-check-refusal/tmp/alice is 100 bytes; Claude Code on Linux allows at most 72 for its claude-socks-<16 hex>.sock socket: a Unix socket path holds 107 bytes.`
2. **Check 2 (with `lane_tmp_root = "~/.rbm-tmp"`):** Run 1 (`20261212_9b45137c`, 3m19s, merged `RoboNater/robo-agents-sandbox#52`) started cleanly. Verified `stat -c '%a %n'` = `700` on `~/.rbm-tmp`, `~/.rbm-tmp/20261212_9b45137c`, and all three agent subdirectories (`alice`, `bob`, `charlie`). Verified `/proc/<pid>/environ` on all three live harness processes had `TMPDIR`, `TEMP`, and `TMP` set to `~/.rbm-tmp/20261212_9b45137c/<agent>`. Claude Code's sandboxed Bash ran `unittest`, `git`, and `gh` end-to-end.
3. **Check 3 (cleanup hint):** At run end, `start-run.py` printed:
   `start-run: lane tmp directories: ~/.rbm-tmp/20261212_9b45137c (outside the run directory; \`robomate clean\` removes it after the run)`
4. **Check 4 (second run isolation):** Run 2 (`20261212_478d1722`, 3m09s, merged `RoboNater/robo-agents-sandbox#53`) with the same `lane_tmp_root = "~/.rbm-tmp"` created its own separate mode-`0700` directory `~/.rbm-tmp/20261212_478d1722` alongside Run 1's directory, with matching `TMPDIR`/`TEMP`/`TMP` on all three live harnesses. Cleaned up `~/.rbm-tmp` afterward.

## Issues filed and merged during Session 1b

- **#952** → merged PR #955 (`22cbfa9`, run `20261212_9327e47e`): Claude Code certify Cycle 2 foreground Python sleep.
- **#953** → merged PR #954 (`f692160`, run `20261212_566becf0`): prepare `gh` and `uv` cache directories before sandbox launch and omit non-directory paths in `grants()`.
- **#969** → merged PR #970 (`17c3d51`, run `20261212_40fd2aaa`): explicitly omit `timeout_s` in certify join line and endurance idle-hold wait text.
- **#974** (open for prototype maturation; precursor to #404) → PoC PR #975 (`89ad67d`): add `robomate forge auth-check` and Claude Code certify hook.

## Comments to post after merge

Each comment below is posted as written after this PR merges, with `<merge-sha>` replaced by the merge commit SHA.

### Comment on #662

````markdown
Implementation agent bob on behalf of RoboNater

**All 4 Linux rows on `gitlab-box` are now CERTIFIED 3/3** (OpenCode `2.4.2` and AntiGravity `1.5.25` from Session 1; **Codex `0.174.0`** and **Claude Code `2.1.337`** completed in Session 1b, 2026-12-12–13):

- **Codex `0.174.0` (`headless`, `gpt-6.1-terra`/medium, `codex-linux-workspace-write-v2`, `17c3d51`): CERTIFIED 3/3** (Batch 1 `be3217c228cb`, 3 cycles over 2065–2069 s, 1800 s idle holds, GitHub + GitLab auth, commit + push, 0 tool errors, 0 transport retries). Fixed `timeout_s=60` anchoring in #969 (PR #970, `17c3d51`). Evidence: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/m3-certify-codex-0.174.0.md
- **Claude Code `2.1.337` (`print`, `claude-sonnet-5-5`/medium, `claude-code-linux-sandbox-v3`, `shell-deny`, `89ad67d`): CERTIFIED 3/3** (Batch 1 `cd6071fc012a`, 3 cycles over 2042–2045 s, 1780 s idle holds, 210 s foreground Python sleep, GitHub + GitLab auth via `robomate forge auth-check`, commit + push, `shell-deny` token read boundary passed, 0 tool errors, 0 transport retries).
  - Refuted PR #925's unverified `"checked on Claude Code 2.1.337"` comment (standalone `sleep 210` blocked by Claude Code) → fixed in #952 (PR #955, `22cbfa9`).
  - Caught co-located `gitlab-box.local:443` SSRF block in Claude Code's Linux sandbox → filed #974 (#404 precursor) and landed PoC PR #975 (`89ad67d`, `robomate forge auth-check` + `excludedCommands: ["robomate forge*"]`, verified chained commands remain sandboxed).
  - Evidence: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/m3-certify-claude-code-2.1.337.md
- **#883 ride-along live check (nonexistent `~/.cache/gh`):** Caught a Codex `0.174.0` `bwrap` bind-mount crash when `default_gh_cache()` or `default_uv_cache()` does not exist yet → fixed in #953 (PR #954, `f692160`) and live re-verified 4/4 PASS on both Claude Code `2.1.337` and Codex `0.174.0`.

Full Session 1b report: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1b-gitlab-box-20261212.md. Remaining for #662: native Windows Codex row (#11, #232, #743) and Windows + WSL installer pair in Session 2.
````

### Comment on #664

````markdown
Implementation agent bob on behalf of RoboNater

**AntiGravity Linux re-check after #879 (PR #932, `ea76cdc`) — PASS** (2026-12-12, `gitlab-box`, Ubuntu 24.04.5, `agy 1.5.29`, robomate `25deb1d`).

- Confirmed `agy 1.5.29` still launches tool shell commands (`bash -c 'for i in $(seq 180); ...'` and `sleep 1`) in a separate `setsid` process group/session (`pgid=sid=632038`, distinct from `agy`'s `pgid=sid=631981`).
- Applied #879's shipped stop sequence (`launcher_common.posix_process_identity`, `launcher_common.collect_descendants`, `os.killpg(pid, SIGKILL)`, `launcher_common.terminate_descendants`): `collect_descendants` captured all 3 descendant PIDs (`robomate mcp`, `bash`, `sleep`), `terminate_descendants` returned `True`, `heartbeat.txt` stopped immediately at 5 lines, and **0 survivors** remained at +10 s and +30 s.
- Linux half of #664 is now clean across all four certified/target harnesses (Claude Code, Codex, OpenCode, AntiGravity). Native Windows half and Devin remain open.
- Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1b-gitlab-box-20261212.md#664--879-antigravity-1529-tree-kill-re-check-pass
````

### Comment on #906

````markdown
Implementation agent bob on behalf of RoboNater

**Live check on Linux (`gitlab-box`, Ubuntu 24.04.5, robomate `25deb1d`, Claude Code `2.1.337` + Codex `0.174.0`) — ALL 4 CHECKS PASS (2026-12-12).**

Ran against `RoboNater/robo-agents-sandbox` with long lane names whose default `<run_dir>/tmp/<agent>` paths exceed 72 bytes (`96–100` bytes):

1. **Without `lane_tmp_root`:** `start-run.py` exited 1 before creating the run directory or starting any agent with the 72-byte socket-path error (`100 bytes; Claude Code on Linux allows at most 72...`).
2. **With `lane_tmp_root = "~/.rbm-tmp"` (Run 1, `20261212_9b45137c`, merged `RoboNater/robo-agents-sandbox#52`):** Run started cleanly. Verified mode `0700` on `~/.rbm-tmp`, `~/.rbm-tmp/20261212_9b45137c`, and all three agent subdirectories (`alice`, `bob`, `charlie`). Verified `/proc/<pid>/environ` on all three live harnesses had `TMPDIR`, `TEMP`, and `TMP` set to `~/.rbm-tmp/20261212_9b45137c/<agent>`. Claude Code's sandboxed Bash worked end-to-end (`unittest`, `git`, `gh`).
3. **Cleanup message:** At run end, `start-run.py` printed `start-run: lane tmp directories: ~/.rbm-tmp/20261212_9b45137c (outside the run directory; \`robomate clean\` removes it after the run)`.
4. **Second run with the same root (Run 2, `20261212_478d1722`, merged `RoboNater/robo-agents-sandbox#53`):** Created its own separate mode-`0700` directory `~/.rbm-tmp/20261212_478d1722` alongside Run 1's directory, with matching `TMPDIR`/`TEMP`/`TMP` on all three live harnesses. Cleaned up `~/.rbm-tmp` afterward.

Details: https://github.com/RoboNater/robomate/blob/<merge-sha>/docs/evidence/lane4-session1b-gitlab-box-20261212.md#906-lane_tmp_root-live-check-on-linux-44-pass. Closing #906.
````
