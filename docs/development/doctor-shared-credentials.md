# Doctor: Sharing the Operator's Login with Isolated OpenCode and AntiGravity Profiles (#876)

Status: **investigation complete; recommendation ready for implementation.**
Follow-up implementation issue: [#1014](https://github.com/RoboNater/robomate/issues/1014).
Follow-up Lane 4 live-validation issue (real signed-in accounts): [#1015](https://github.com/RoboNater/robomate/issues/1015).

This document investigates how `agent-launcher.py doctor` can let isolated
OpenCode 2.x and AntiGravity (`agy`) consultation profiles reuse the operator's
existing provider login while preserving configuration and MCP isolation, and
settles the consent, cleanup, and residual-risk design. **No production
behaviour is changed here, and no shared counter is claimed in `#409`.**

All code references reflect `main` at the base of this branch.

---

## Scope and Evidence Provenance

Per the triage constraint on [#876](https://github.com/RoboNater/robomate/issues/876#issuecomment-7557605618),
this investigation **did not read, copy, or move any real operator credentials**.
All live OpenCode 2.x checks ran in freshly created, isolated scratch
directories using empty homes or synthetic throwaway API keys. For AntiGravity
(`agy 1.5.31` on native Windows), pointing `HOME`, `USERPROFILE`, `AGY_HOME`,
`APPDATA`, `LOCALAPPDATA`, and `XDG_*` at an empty scratch directory still
exercised the operator's existing Windows Credential Manager login through
`agy` itself (`agy login --status` and `agy models` made authenticated calls);
no credential material was read, printed, or copied by the investigation.
Cross-OS checks requiring real signed-in accounts (including OpenCode 2.x
API-key and OAuth refresh-token rotation and desktop vs. headless Linux / macOS
`agy` keyring behaviour) are tracked in [#1015](https://github.com/RoboNater/robomate/issues/1015).

| Finding area | Verification method | Environment / version |
| --- | --- | --- |
| OpenCode 2.x storage paths, `opencode.db` schema, legacy `auth.json` migration, scoped `auth export` / `auth import`, non-interactive `auth logout`, API-key env vars, config/MCP isolation | **Checked live** (empty scratch homes + synthetic throwaway API keys only) | `opencode v2.4.2`, native Windows (`Microsoft Windows NT 10.0.26300.0`) |
| AntiGravity (`agy`) CLI flags, `login --status`, `models`, `mcp list`, `plugins list` under isolated `HOME`/`USERPROFILE`/`AGY_HOME` | **Checked live** (empty scratch home; `agy` itself exercised the operator's existing Windows Credential Manager login for `login --status` and `models`; no credential material was read, printed, or copied by the investigation; cross-OS confirmation tracked in [#1015](https://github.com/RoboNater/robomate/issues/1015) check 3) | `agy 1.5.31`, native Windows (`Microsoft Windows NT 10.0.26300.0`) |
| Windows non-elevated symlink creation | **Checked live** (scratch directory) | Native Windows (`Microsoft Windows NT 10.0.26300.0`) |
| Doctor profile layout, `ISOLATED_HARNESSES`, `#881` model preflight, `post-run`, `ask`, `robomate clean`, `closeout_export`, `hub-report`, `agent_dir_mode()` | **Code inspection** | `main` (`internal/denise.py`, `scripts/agent-launcher.py`, `scripts/start-run.py`, `packages/cli/src/robomate/clean.py`, `packages/common/src/agent_hub_common/agent_dirs.py`) |
| OpenCode Linux/macOS default paths, `agy` macOS Keychain / Linux D-Bus Secret Service / headless Linux & WSL fallback / `AGY_ADC_AUTH` | **Documentation only** | Upstream OpenCode / AntiGravity docs (live checks deferred to [#1015](https://github.com/RoboNater/robomate/issues/1015)) |
| Provider session-scoped / derived token revocation, OAuth refresh-token rotation (RFC 9700), SSD/CoW deletion limits | **Documentation only** | Provider docs & OAuth 2.0 RFC 9700 (live OAuth rotation check deferred to [#1015](https://github.com/RoboNater/robomate/issues/1015)) |

---

## 1. Credential Reuse Mechanics, per Harness

Currently, `internal/denise.py` defines `ISOLATED_HARNESSES = ("opencode", "antigravity")`,
and `scripts/agent-launcher.py` always places both harnesses under a per-run
profile in `runs/<run_id>/denise/configs/<harness>` regardless of `--clean-login`.

### 1.1 OpenCode 2.x

#### Where the login lives and what sits beside it (checked live on `opencode v2.4.2`)

Running `opencode debug paths` in an isolated scratch home on Windows with
`XDG_*` unset confirms OpenCode 2.4.2 follows XDG directory layout on Windows
as well as Linux/macOS:

- `data`: `$XDG_DATA_HOME/opencode` (default `~/.local/share/opencode` on Linux/macOS; `%USERPROFILE%\.local\share\opencode` on Windows)
- `config`: `$XDG_CONFIG_HOME/opencode` (default `~/.config/opencode` / `%USERPROFILE%\.config\opencode`)
- `state`: `$XDG_STATE_HOME/opencode`
- `cache`: `$XDG_CACHE_HOME/opencode`
- `db`: `<data>/opencode.db`
- `log`: `<data>/log/opencode.log`
- `repos`: `<data>/repos`

**Key live finding:** OpenCode 2.x does **not** use `auth.json` at runtime.
Inspecting a freshly initialized scratch `opencode.db` shows credentials live
in SQLite tables inside `opencode.db`:

- `credential` (`id`, `integration_id`, `label`, `value`, `connector_id`, `method_id`, `active`, `time_created`, `time_updated`)
- `account`, `account_state`, `control_account` (access/refresh tokens and active account/org state)

Sitting directly beside those tables inside the **same** `opencode.db` file are
sessions and state that must stay isolated from Denise: `session_v2`,
`session_message`, `session_part`, `permission`, `project`, `project_directory`,
`workspace`, `worktree`, `kv`, `blob`, `instruction_blob`, `instruction_entry`,
`instruction_state`, `automation`, `job`, and `machine`.

Live scratch tests on `opencode v2.4.2` confirmed:

1. Writing a synthetic `auth.json` into a profile whose `opencode.db` already
   exists has **no effect** (`opencode auth list --standalone` ignores it,
   `opencode auth export --standalone` returns `[]`, and `opencode models --standalone`
   lists `0` models for that provider).
2. `auth.json` is imported **only once** when a brand-new `opencode.db` is first
   initialized, after which OpenCode stores and manages credentials in
   `opencode.db`. Fresh OpenCode 2.x installs do not write `auth.json`.
3. OpenCode 2.4.2 provides first-class CLI commands for credential transfer:
   - `opencode auth export --standalone [<target>]` — prints stored credentials
     (including secrets) as a JSON array; passing `<target>` (for example
     `openai`) exports **only** that integration.
   - `opencode auth import --standalone [<file>]` — imports that JSON from a
     file or **stdin** (when `<file>` is omitted) into the target profile's
     `opencode.db` `credential` table.
   - `opencode auth logout --standalone <target> <credential_id>` — removes that
     specific credential row non-interactively (omitting `<credential_id>`
     exits `1` without a TTY).

#### Option comparison for OpenCode 2.x

| Option | Works on OpenCode 2.x? | Isolates config, MCP, agents, permissions & sessions? | Cross-platform (Linux / macOS / Windows)? | Notes |
| --- | --- | --- | --- | --- |
| **Copy `auth.json` only** | **No** | N/A | N/A | Unused at runtime in OpenCode 2.x; fresh 2.x profiles have no `auth.json`. |
| **Symlink `auth.json` or `opencode.db`** | `auth.json`: **No**; `opencode.db`: unsafe | **No** (for `opencode.db`) | Partial (Windows symlinks require Developer Mode or `SeCreateSymbolicLinkPrivilege`; succeeded on this host, not guaranteed on all Windows hosts) | Symlinking `opencode.db` shares the operator's entire session history, permissions, and projects, and risks SQLite WAL contention across concurrent standalone/service processes. |
| **Provider API-key environment variables** | **Partial** (API-key providers only) | **Yes** | **Yes** | Verified live: setting `OPENAI_API_KEY` makes `opencode auth list --standalone` report `environment` and `opencode models --standalone` list 81 `openai/*` models with **zero** credential files on disk. However, it cannot represent OAuth logins or integrations without a known env var, and child shell commands run by Denise inherit the harness environment (exposing the key to any shell tool call and `/proc/<pid>/environ`). |
| **Read-only bind mount** | **No** | N/A | **No** (Linux-only; requires root or user-namespace mount privileges) | Cannot mount a single SQLite table; `opencode.db` requires write access for WAL/sessions. |
| **Scoped `opencode auth export --standalone [<provider>]` piped to `opencode auth import --standalone` (stdin)** | **Yes** (verified live) | **Yes** (verified live) | **Yes** | Exports only the requested provider's credential JSON (when `--model <provider>/<model>` is given) and imports it over stdin into the isolated profile's own `opencode.db` with no intermediate file. Verified live: a source profile with a second provider (`anthropic`) and an MCP server (`secret-mcp` in `opencode.json`) leaked **neither** into the target profile (`opencode debug config --standalone` stayed clean with `OPENCODE_DISABLE_PROJECT_CONFIG=1`, `OPENCODE_DISABLE_CLAUDE_CODE=1`, and `OPENCODE_CONFIG_CONTENT`). |

OpenCode 1.x is deprecated ([#518](https://github.com/RoboNater/robomate/issues/518))
and stays out of scope for credential sharing (manual login only).

### 1.2 AntiGravity (`agy`)

#### Where the sign-in lives (checked live on Windows `agy 1.5.31`; Linux/macOS/headless from documentation)

Per upstream AntiGravity CLI documentation, `agy` persists its Google OAuth
session in the **operating system's native keyring** rather than a plain file
under `AGY_HOME`:

- **Windows:** Windows Credential Manager
- **macOS:** Apple Keychain
- **Linux (desktop):** FreeDesktop Secret Service API (`libsecret` over D-Bus, e.g. `gnome-keyring`)

**Key live finding on native Windows (`agy 1.5.31`):**
When launched in a completely empty scratch directory with `HOME`, `USERPROFILE`,
`AGY_HOME`, `APPDATA`, `LOCALAPPDATA`, and all `XDG_*` variables pointed at the
scratch directory (matching `scripts/agent-launcher.py:3884`'s isolation):

- `agy login --status` exited `0` (reporting signed-in Google OAuth state),
- `agy models` returned the full model list,
- `agy mcp list` returned `No MCP servers configured`,
- `agy plugins list` returned `No plugins installed`, and
- **zero files were created** inside the scratch directory.

**Implication:** On Windows (and, per documentation, macOS and desktop Linux
with an active D-Bus Secret Service keyring), **AntiGravity already reuses the
operator's login inside Denise's isolated `HOME`/`USERPROFILE`/`AGY_HOME`
without copying any credential file into the run directory**, while still
isolating `mcp_config.json`, `settings.json`, and plugins. Conversely,
`--clean-login` does **not** isolate `agy`'s login on keyring-backed hosts (it
only isolates config/MCP/settings).

**Headless Linux, SSH, and WSL (documentation only — verify in [#1015](https://github.com/RoboNater/robomate/issues/1015)):**
Without a running D-Bus session and unlocked Secret Service backend, `agy`
cannot persist keyring tokens and prompts for login on every run. Operators in
those environments must either bootstrap a headless D-Bus keyring
(`gnome-keyring-daemon` or `pass-secret-service`) or authenticate via Google
Cloud Application Default Credentials (`AGY_ADC_AUTH=true` with
`gcloud auth application-default login`). Robomate should **not** attempt to
extract secrets from an OS keyring or copy `~/.config/gcloud` credentials into
a run directory.

### 1.3 Linux, macOS, and Native Windows Differences

| Aspect | Linux | macOS | Native Windows |
| --- | --- | --- | --- |
| **OpenCode 2.x default DB** | `$XDG_DATA_HOME/opencode/opencode.db` (`~/.local/share/opencode/opencode.db`) | `$XDG_DATA_HOME/opencode/opencode.db` (`~/.local/share/opencode/opencode.db`) | `$XDG_DATA_HOME/opencode/opencode.db` (`%USERPROFILE%\.local\share\opencode\opencode.db`, verified live) |
| **AntiGravity auth store** | D-Bus Secret Service (`libsecret`); fails/loops on headless hosts without D-Bus (docs only) | Apple Keychain (docs only) | Windows Credential Manager (verified live: works inside isolated `HOME`/`AGY_HOME`) |
| **Ephemeral private dir for OpenCode shared DB** | `$XDG_RUNTIME_DIR/robomate-doctor-<id>` (mode `0700`; **tmpfs in RAM**, avoiding normal disk/SSD writes unless swapped or hibernated; encrypted or disabled swap closes that gap) with fallback to `tempfile.mkdtemp(prefix="robomate-doctor-")` (`0700`) | `tempfile.mkdtemp(prefix="robomate-doctor-")` under `$TMPDIR` (per-user `/var/folders/...`, mode `0700`) | Per-consultation dir under `%LOCALAPPDATA%\Temp\robomate-doctor-<id>` (inherits `%LOCALAPPDATA%` user-private ACL) + explicit owner-only NTFS DACL verification |
| **Directory & file permissions** | `0700` dirs, `0600` files (`agent_dir_mode()` returns `0o700`) | `0700` dirs, `0600` files (`agent_dir_mode()` returns `0o700`) | `agent_dir_mode()` returns `0o777` to preserve inherited NTFS ACLs (`packages/common/src/agent_hub_common/agent_dirs.py:6`). If `state_dir` sits outside `%USERPROFILE%` (e.g. a shared drive path), inherited ACLs may grant `BUILTIN\Users` read access; placing the ephemeral DB under `%LOCALAPPDATA%\Temp` and tightening its DACL avoids this. |

### 1.4 Refreshed Token Propagation

- **Static API keys** (e.g. `type: "key"` in OpenCode `credential`): never
  rotate during a session; nothing to propagate back.
- **AntiGravity (OS keyring):** reads and writes the OS keyring directly; no
  copy exists, so token refreshes stay in sync automatically.
- **OpenCode 2.x OAuth refresh tokens (documentation only — verify in [#1015](https://github.com/RoboNater/robomate/issues/1015)):**
  - *Non-rotating refresh tokens* remain valid in both the operator's profile
    and the ephemeral profile; no write-back is needed.
  - *Single-use / rotating refresh tokens* (OAuth 2.0 Refresh Token Rotation,
    RFC 9700): if the isolated doctor profile refreshes an expired access token
    and the authorization server invalidates the previous refresh token,
    discarding the doctor profile without write-back would invalidate the
    operator's main login. However, writing credentials *back* from Denise's
    isolated profile into the operator's main `opencode.db` is unsafe: it races
    with concurrent OpenCode sessions and crosses a trust boundary from a
    consultation workspace back into the operator's global profile.
  - **Recommendation:** **never write tokens back** to the operator's main
    profile. In [#1015](https://github.com/RoboNater/robomate/issues/1015), test
    any OAuth providers used with OpenCode 2.x; if a provider uses rotating
    refresh tokens, warn the operator in the consent notice (or prefer API-key
    auth for that provider).

---

## 2. Telling the Operator, and Getting Consent

### 2.1 Launcher-side gate vs. model-side consent

Issue #876 asks to weigh telling Denise (via `startup.md` / guide) to ask the
operator for confirmation against a launcher-side warning and `y/N` prompt
before the TUI starts.

| Criterion | Model-side consent only (`startup.md`) | Launcher-side notice + `y/N` prompt before copy |
| --- | --- | --- |
| **Prevents unconsented copy?** | **No.** Credentials are already written to disk before the model starts. | **Yes.** Prompt runs *before* `opencode auth export \| import`; declining writes nothing. |
| **Resists prompt injection / model non-compliance?** | **No.** A model can summarize away the warning or begin reading files before asking. | **Yes.** Deterministic Python code in `agent-launcher.py` enforces the gate. |
| **Visibility in full-screen TUI?** | Depends on model output formatting and user reading the first turn. | **High.** Printed to the terminal *before* the TUI clears the screen; blocks until answered. |

**Recommendation — hybrid (launcher-side gate is authoritative; model-side note is secondary):**

1. **Launcher-side gate (authoritative, before copying):** Whenever `doctor` is
   about to copy credentials into an ephemeral profile (OpenCode 2.x without
   `--clean-login` and without `--no-warning-on-shared-credentials`), print a
   concise notice naming:
   - the provider being exported (or `all stored OpenCode integrations` if no `--model` was given),
   - the exact ephemeral path where the copy will live,
   - what that exposes (the copied credential is the same bearer secret as the operator's login and is readable by same-UID processes while present), and
   - when it will be removed (on exit, Ctrl-C/SIGTERM, or swept on the next `doctor`, `post-run`, or `robomate clean` after a crash),
   then prompt:
   ```text
   Share this OpenCode login into Denise's ephemeral profile? [y/N]:
   ```
   Require an interactive TTY for the prompt. If stdin is not a TTY (and
   `--no-warning-on-shared-credentials` is not set), refuse without copying and
   name both `--no-warning-on-shared-credentials` and `--clean-login`.
2. **On decline (`N`, Enter, or EOF):** **Do not copy any credentials.** Exit
   cleanly with exit code `0` (declining a consent prompt is an intentional
   operator cancellation, not a usage error) and print a one-line message
   telling the operator to re-run with `--clean-login` to start an
   unauthenticated profile (and sign in via `/connect` or
   `opencode auth login`). Never copy first and delete on decline.
3. **AntiGravity notice (no file copy):** When `agy login --status` succeeds on
   a keyring-backed host, no credential file is copied; print a one-line
   informational notice (`Denise (antigravity) uses the OS keyring login; config and MCP remain isolated`)
   without blocking on a copy-consent prompt.
4. **Model-side awareness (secondary, not the gate):** When OpenCode credentials
   were shared, add one line to `denise/consultations/<id>/startup.md` noting
   that an ephemeral credential copy is active for this session and must never
   be inspected, quoted, or copied into reports or forge posts.

### 2.2 Opt-out flags, `--clean-login`, and `start-run.py` settings

Match the existing `--[no-]clean-login` / `denise_clean_login` convention in
`scripts/agent-launcher.py`, `scripts/start-run.py`, and `internal/denise.py`:

- **`agent-launcher.py doctor` CLI flags:**
  - `--no-warning-on-shared-credentials` — skip the launcher-side consent
    prompt and share credentials immediately (still prints a one-line notice of
    the ephemeral path).
  - `--warning-on-shared-credentials` — symmetric override to re-enable the
    prompt when a saved run setting turned it off.
  - `--clean-login` / `--no-clean-login` — for OpenCode 2.x, `--clean-login`
    explicitly disables credential sharing and starts an unauthenticated
    profile (matching Claude Code and Codex semantics). Default remains `false`.
- **`scripts/start-run.py` CLI and TOML config:**
  - CLI: `--denise-no-warning-on-shared-credentials`
  - TOML: `denise_no_warning_on_shared_credentials = false` (default `false`)

### 2.3 Recording the choice

- **`runs/<run_id>/denise/settings.json`:** Add an optional boolean field
  `no_warning_on_shared_credentials` (default `false`; `JOINED_SETTINGS_SCHEMA_VERSION`
  stays `1`, backwards-compatible with existing files). Resolution order matches
  `resolve_doctor_settings()` in `internal/denise.py:224`: explicit CLI flag >
  persisted `settings.json` > default `false`.
- **`runs/<run_id>/denise/consultations/<id>/context.json`:** Add a
  `credential_sharing` object recording only non-secret audit metadata:
  ```json
  {
    "mode": "imported | keyring | clean_login | declined",
    "provider": "openai",
    "prompt_skipped": false,
    "consented_at": "2026-12-16T02:50:00+00:00"
  }
  ```
  Never record secret values, raw export JSON, or credential IDs in durable
  run records (`context.json` or `settings.json`). (Only the ephemeral
  pending-cleanup marker in §3.3 stores `credential_ids` so exit/crash cleanup
  can run `opencode auth logout`, and that marker is deleted once cleanup
  completes.)
- **`runs/<run_id>/denise/reports/<id>.md`:** Add a one-line header bullet in
  the report skeleton written by `render_joined()` (`internal/denise.py:624`):
  `- Credentials: shared (<provider>, ephemeral; prompt accepted | skipped)` or
  `OS keyring (no copy)` or `clean profile`.

---

## 3. Deleting or Invalidating the Credentials at the End

### 3.1 Ephemeral storage outside `runs/<run_id>/`

Keep `runs/<run_id>/denise/configs/opencode/` for non-secret config (`config/`,
`state/`, `cache/`), and place `XDG_DATA_HOME` for a shared-credential OpenCode
consultation in a **per-consultation user-private ephemeral directory outside
`runs/<run_id>/`**:

- **Linux:** `$XDG_RUNTIME_DIR/robomate-doctor-<consultation-id>` (mode `0700`,
  backed by **tmpfs in RAM** on systemd hosts — avoiding normal SSD writes and
  filesystem backups unless pages are swapped out or the host hibernates;
  encrypted or disabled swap closes that gap; falls back to
  `tempfile.mkdtemp(prefix="robomate-doctor-")` mode `0700` if `XDG_RUNTIME_DIR`
  is unset).
- **macOS:** `tempfile.mkdtemp(prefix="robomate-doctor-")` under `$TMPDIR`
  (per-user `/var/folders/...`, mode `0700`).
- **Windows:** `%LOCALAPPDATA%\Temp\robomate-doctor-<consultation-id>`
  (inherits `%LOCALAPPDATA%` user-private ACL, reinforced with an explicit
  owner-only DACL).

Because Denise's durable output is `runs/<run_id>/denise/reports/<id>.md`
(not OpenCode's internal SQLite chat history), deleting the entire ephemeral
`XDG_DATA_HOME` directory at exit removes `opencode.db`, `opencode.db-wal`,
`opencode.db-shm`, and `log/opencode.log` together without leaving SQLite
freelist remnants or WAL fragments behind.

### 3.2 Normal exit, `Ctrl-C` (`SIGINT`), and `SIGTERM`

Wrap the `subprocess.call(argv, ...)` launch in `scripts/agent-launcher.py:3946`
with `try ... finally` and signal handlers (`SIGINT`, `SIGTERM`, and `SIGBREAK`
on Windows):

1. Forward termination to the child harness if still running and wait briefly
   for it to release SQLite file handles (important on Windows, where open file
   handles block `unlink`).
2. Best-effort run `opencode auth logout --standalone <integrationID> <cred_id>`
   for each imported credential (verified live on `opencode v2.4.2`: exits `0`
   and leaves `0` rows in `credential`).
3. Remove the entire ephemeral `XDG_DATA_HOME` directory (`shutil.rmtree` with
   retry for transient Windows handle release).
4. Delete the pending-cleanup marker file only once step 3 succeeds. If step 3
   fails (for example, a lingering lock), leave the marker in place and print a
   clear warning with the path so the sweep hooks clean it up next.

### 3.3 `SIGKILL`, crash, power loss, or host reboot

Before importing any credential, write a mode-`0600` pending-cleanup marker
file **outside `run_dir`** — directly alongside the ephemeral directory in the
user-private runtime/temp root (for example
`$XDG_RUNTIME_DIR/robomate-doctor-<consultation-id>.cleanup.json` on Linux, or
`%LOCALAPPDATA%\Temp\robomate-doctor-<consultation-id>.cleanup.json` on
Windows) — containing **only metadata** (never any secret value; `credential_ids`
is stored here solely for non-interactive `opencode auth logout` and deleted
with the marker):

```json
{
  "schema_version": 1,
  "pid": 12345,
  "ephemeral_dir": "/run/user/1000/robomate-doctor-20261216T025000Z-00",
  "integration_id": "openai",
  "credential_ids": ["cred_..."],
  "created_at": "2026-12-16T02:50:00+00:00"
}
```

Keeping the marker outside `runs/<run_id>/` prevents a later Denise
consultation (which receives write access to `run_dir`, §3.6) from tampering
with `ephemeral_dir` to redirect `rmtree`. In addition, the shared sweep helper
must validate every marker target before deletion:

- `ephemeral_dir` is a **direct child** of the expected user-private runtime or
  temp root (never a nested or arbitrary path under `/tmp`),
- its basename matches `robomate-doctor-*` and matches the marker's own
  `<basename>.cleanup.json` stem,
- neither the root nor the target is a symlink or junction, and
- the directory is owned by the current OS user.

The sweep scans `<runtime_or_temp_root>/robomate-doctor-*.cleanup.json`, checks
whether `pid` is still alive (using the launcher's existing liveness checks so
an active doctor session is never disrupted), and for any dead PID removes the
validated `ephemeral_dir` and unlinks the marker. Call this sweep at three
places:

1. **Start of `agent-launcher.py doctor`** (before launching a new session).
2. **Start of `agent-launcher.py post-run`** (before launching the post-run
   reviewer).
3. **Inside `robomate clean`** (`packages/cli/src/robomate/clean.py`, safe in
   both clean modes alongside `clean_temp_areas()`).

On Linux hosts with `$XDG_RUNTIME_DIR` on tmpfs, a host reboot also wipes the
ephemeral directory automatically; the sweep then cleans up the stale marker.

### 3.4 Deleting the file does not invalidate the token (documentation only)

None of the target providers expose a client-side mechanism to mint a
short-lived, independently revocable session token from an existing user CLI
login:

- **OpenAI, Anthropic, and OpenCode Console (Zen / Go) API keys:** static
  bearer secrets. Deleting a local copy does not revoke the key server-side;
  revocation requires rotating the key in the provider's web console.
- **OAuth tokens (Google/AntiGravity, OpenAI/Anthropic OAuth, GitHub):**
  standard OAuth access + refresh tokens. Revoking a refresh token invalidates
  the entire grant (logging the operator out everywhere), and clients cannot
  derive a separately revocable sub-token from an existing grant.

Accordingly, a copied credential carries the **same lifetime and blast radius**
as the operator's original login until rotated or revoked in the provider
console.

### 3.5 Limits of deletion

- **SSDs (wear leveling / TRIM) and Copy-on-Write filesystems (Btrfs, ZFS,
  APFS):** unlinking or even overwriting a file does not guarantee physical
  erasure of old flash blocks or CoW extents. Using `$XDG_RUNTIME_DIR` (tmpfs
  in RAM) on Linux avoids normal disk writes unless pages are swapped out or
  the host hibernates (encrypted or disabled swap closes that gap); on
  macOS/Windows, full-disk encryption (FileVault / BitLocker) is the primary
  defense against offline media recovery.
- **Backups and snapshots:** Time Machine, Windows Volume Shadow Copy (VSS),
  ZFS/Btrfs periodic snapshots, or cloud-synced folders can capture a file that
  lives inside `runs/<run_id>/`. Moving the ephemeral DB out of `runs/<run_id>/`
  into `$XDG_RUNTIME_DIR` or OS temp excludes it from standard user-data
  backups and run-directory archives.
- **Harness logs and caches:** OpenCode writes `<data>/log/opencode.log` and
  SQLite `-wal`/`-shm` files inside `XDG_DATA_HOME`. Placing `XDG_DATA_HOME` in
  the ephemeral directory ensures logs and WAL files are deleted together with
  `opencode.db`; `doctor` must continue not to pass `--print-logs` or debug log
  levels that might echo headers.
- **File permissions and Windows ACLs:** POSIX directories use `0700` and
  marker/DB files `0600`. On Windows, `agent_dir_mode()` (`0o777`) relies on
  inherited NTFS ACLs; using `%LOCALAPPDATA%\Temp` plus explicitly restricting
  the directory DACL to the current user (and `SYSTEM`/`Administrators`)
  protects against permissive parent ACLs on shared drives.

### 3.6 Audit of other run-directory consumers (code inspection)

| Consumer | Code path | Reads `runs/<id>/denise/configs/`? | Exposure & mitigation |
| --- | --- | --- | --- |
| `agent-launcher.py post-run` (Codex) | `scripts/agent-launcher.py:4287` | **Can read entire filesystem** (`permissions.<profile>.filesystem.:root=read`) | Sweeping stale markers at `post-run` startup + storing the ephemeral DB outside `runs/<id>/` ensures nothing remains to read. |
| `agent-launcher.py post-run` (Claude Code) | `scripts/agent-launcher.py:4005-4022` | **No** (literal `cat --` allowlist limited to `manifest.json`, `report.md`, `closeout/index.json`, `closeout/report-*.md`, `sessions/`, `logs/`) | Already excluded. |
| `agent-launcher.py ask` | `scripts/agent-launcher.py:3114-3170` | **No** (grants `sessions/` and `workdir`; unsandboxed harnesses retain OS-user read access) | Ephemeral DB deleted at doctor exit. |
| `closeout_export.py` | `packages/hub/src/agent_hub/closeout_export.py:147-198` | **No** (writes `report.md` and `closeout/` from SQLite only) | Already excluded. |
| `scripts/hub-report.py` | `scripts/hub-report.py` | **No** (reads `hub.db` and logs only) | Already excluded. |
| Other team agents (Alice, Bob, Charlie) | Same OS user | **OS-level read access** for unsandboxed harnesses (OpenCode, Linux `agy`) or read-all sandboxes (Codex) | Same-UID boundary is inherent while the doctor session is running (see §6); ephemeral storage + exit cleanup minimizes the window. |
| Future Denise consultations on the same run | `internal/denise.py:447` | **Yes** (`add(run_dir, ...)` grants write access to the whole `run_dir`) | Moving `XDG_DATA_HOME` outside `run_dir` prevents a later consultation from reading or modifying an earlier credential DB. |
| Operator run archives / bug reports | Manual zip/tar of `runs/<id>/` | **Yes** if credentials lived under `denise/configs/` | Moving `XDG_DATA_HOME` outside `runs/<id>/` keeps run archives credential-free even after a crash. |

---

## 4. Related: Making Silent Model Fallback Visible

- **OpenCode 2.x (already shipped in [#881](https://github.com/RoboNater/robomate/issues/881)):**
  `verify_doctor_opencode_model()` (`scripts/agent-launcher.py:3421-3484`) runs
  `opencode models --standalone` before launching the TUI and refuses with
  actionable `/connect` / `opencode auth login` instructions if the requested
  model is unavailable or the probe fails. With shared credentials enabled, the
  startup sequence becomes:
  1. Consent prompt (unless `--no-warning-on-shared-credentials`),
  2. Scoped `opencode auth export --standalone [<provider>]` → `opencode auth import --standalone` into the ephemeral `XDG_DATA_HOME`,
  3. `verify_doctor_opencode_model()` confirms the requested model is actually
     usable before launching the TUI,
  4. Launch TUI,
  5. Guaranteed cleanup in `finally` + signal handler.
- **AntiGravity (`agy`) gap:** `doctor` currently runs no pre-launch auth check
  for `agy`. Because `agy login --status` (verified live on `agy 1.5.31`)
  exits `0` when signed in and `1` when signed out without launching the TUI,
  the follow-up implementation ([#1014](https://github.com/RoboNater/robomate/issues/1014))
  should run `agy login --status` before launching `agy` and fail fast with
  actionable `agy login` / `agy login --no-browser` (and headless D-Bus /
  `AGY_ADC_AUTH`) instructions if signed out.

---

## 5. Recommendation Summary

| Dimension | Recommended design |
| --- | --- |
| **Default behaviour** | Reuse the operator's login by default (matching Claude Code and Codex): OpenCode 2.x uses scoped `auth export \| import` into an ephemeral per-consultation data dir; AntiGravity uses the OS keyring directly (verified live on Windows) with an `agy login --status` preflight check. |
| **Opt-out to clean profile** | `--clean-login` (or `denise_clean_login = true`) skips OpenCode 2.x credential sharing and starts an unauthenticated profile. Document that `--clean-login` does not isolate `agy`'s OS keyring on keyring-backed hosts. |
| **OpenCode 2.x sharing mechanism** | `opencode auth export --standalone <provider>` (or all integrations when `--model` is omitted) piped over stdin to `opencode auth import --standalone` in an ephemeral `XDG_DATA_HOME` outside `runs/<run_id>/` (`$XDG_RUNTIME_DIR/robomate-doctor-<id>` on Linux; user-private temp dir on macOS/Windows). Never write tokens back to the operator's main profile. |
| **Consent flow** | Launcher-side notice + `y/N` prompt on interactive TTY **before** copying any OpenCode credential. Decline exits cleanly (`0`) without copying. Secondary awareness line in `startup.md`. Informational one-line notice (no copy prompt) for `agy` keyring reuse. |
| **Consent opt-out flags** | `doctor`: `--no-warning-on-shared-credentials` / `--warning-on-shared-credentials`. `start-run.py`: `--denise-no-warning-on-shared-credentials` / TOML `denise_no_warning_on_shared_credentials = false` (default `false`). Persisted in `denise/settings.json`; audit metadata in `context.json` and `reports/<id>.md`. |
| **Cleanup & crash recovery** | `try ... finally` + `SIGINT`/`SIGTERM`/`SIGBREAK` handler runs best-effort `opencode auth logout --standalone <integrationID> <cred_id>`, removes the ephemeral `XDG_DATA_HOME`, and unlinks `robomate-doctor-<id>.cleanup.json`. Stale markers (outside `run_dir`, dead PIDs only, strict direct-child `robomate-doctor-*` + owner + non-symlink validation) are swept at `doctor` startup, `post-run` startup, and `robomate clean`. |
| **Pre-launch auth checks** | Keep `#881`'s `verify_doctor_opencode_model()` after import; add `agy login --status` preflight for AntiGravity. |

---

## 6. Residual Risks

| Residual risk | Why it is not fully eliminated | Why accepted / how the operator can reduce it |
| --- | --- | --- |
| **Copied token remains valid server-side after a crash or exfiltration** | None of the target providers support minting an independently revocable child token from an existing CLI login (§3.4). | Accepted because the alternative is manual `/connect` on every run, which caused silent free-model fallbacks (#783/#881). Reduced by scoping export to one provider, using tmpfs (`$XDG_RUNTIME_DIR`) on Linux, deleting on exit, and sweeping stale markers. Operators with strict separation needs can pass `--clean-login` or use a dedicated API key with lower spend limits. |
| **Same-UID processes (including running team agents) can read the ephemeral DB during the consultation** | Unsandboxed harnesses and read-all sandboxes running as the same OS user share POSIX UID / Windows user token access. | Accepted as an inherent property of single-user local execution (the operator's main `~/.local/share/opencode/opencode.db` is already readable by the same UID). Reduced by keeping the copy ephemeral and deleting it at exit. |
| **SSD wear leveling, CoW filesystems, swap/hibernation, and host backups/snapshots** | Deleting a file on an SSD or Btrfs/ZFS/APFS volume does not physically zero old blocks; snapshots or backups taken mid-session can capture a disk-backed file; even tmpfs pages can be written to disk if swapped out or hibernated. | On Linux, `$XDG_RUNTIME_DIR` (tmpfs) avoids normal disk writes (encrypted or disabled swap closes the swap/hibernation gap). On macOS/Windows, accepted under the host's full-disk encryption (FileVault/BitLocker) and excluded from `runs/<id>/` backups by storing the DB in OS temp. |
| **Rotating OAuth refresh tokens (OpenCode 2.x)** | If a provider uses RFC 9700 single-use refresh tokens and rotates during a consultation, discarding the ephemeral DB without write-back invalidates the operator's main login; writing back is unsafe. | Accepted pending live verification in [#1015](https://github.com/RoboNater/robomate/issues/1015). Operators can use API-key auth or `--clean-login` for any provider confirmed to use rotating OAuth refresh tokens. |
| **Model non-compliance with the `startup.md` awareness note** | A language model can ignore instructions in `startup.md` or be influenced by prompt injection in logs/issues. | Accepted because the `startup.md` note is **not** the consent gate or security boundary: the launcher enforces consent before copying, and credentials live outside Denise's granted `run_dir` write root. |
| **Windows NTFS ACL inheritance** | If `%LOCALAPPDATA%\Temp` or a custom `TEMP` points to a shared directory with permissive ACLs, another local user could read the ephemeral DB. | Mitigated by applying an explicit owner-only NTFS DACL in [#1014](https://github.com/RoboNater/robomate/issues/1014) and verifying it live on a non-`%USERPROFILE%` drive in [#1015](https://github.com/RoboNater/robomate/issues/1015). |
| **AntiGravity `--clean-login` does not isolate OS keyring logins** | `agy 1.5.31` reads Windows Credential Manager (and per docs, macOS Keychain / Linux Secret Service) even with isolated `HOME`/`AGY_HOME`. | Accepted because `agy` provides no CLI flag to disable OS keyring lookup; to be documented explicitly in `docs/denise/guide.md` in [#1014](https://github.com/RoboNater/robomate/issues/1014) so operators do not assume `--clean-login` signs `agy` out. |

---

## 7. Follow-up Issues

- **Implementation:** [#1014](https://github.com/RoboNater/robomate/issues/1014) —
  Doctor: share operator login with isolated OpenCode 2.x profiles (consent,
  ephemeral store, cleanup) and preflight `agy` auth.
- **Lane 4 live checks (real signed-in accounts):**
  [#1015](https://github.com/RoboNater/robomate/issues/1015) — Live verification
  with real signed-in OpenCode 2.x (API-key and OAuth refresh-token rotation)
  and AntiGravity accounts across desktop/headless Linux, macOS, and native
  Windows (including Windows NTFS ACL inspection).
