# Run Archives (`scripts/archive-run.py`)

Design and operator reference for archiving completed `scripts/start-run.py`
runs for offline reporting and batch post-run review ([#1066](https://github.com/RoboNater/robomate/issues/1066)).

## Purpose and scope

`scripts/archive-run.py` collects a self-contained, private snapshot of one
completed `start-run.py` directory (`--run-dir`) or a batch of run directories
under a parent folder (`--runs-root`), including every finished workflow stored
in each run's hub.

The archive is designed for two downstream uses without rearranging files:

1. **Offline hub accounting and reporting** via
   `scripts/hub-report.py --state-dir <archive>/state`.
2. **Batch post-run review** using `inventory.json`, per-run reports, closeouts,
   post-run reviews, logs, and matched native harness transcripts.

## Running the command

```sh
# Archive a single completed run directory
uv run --locked python scripts/archive-run.py \
  --run-dir ~/rbm-runs/my-run \
  --output ~/rbm-archive

# Archive every completed run directory under a parent folder, plus curated extras
uv run --locked python scripts/archive-run.py \
  --runs-root ~/rbm-runs \
  --output ~/rbm-archive \
  --extras ~/rbm-archive-inputs \
  --post-run-reports ~/rbm-runs/post-run-reports
```

`scripts/archive-run.py` uses only the Python standard library (Python 3.12+ on
POSIX; Python **3.12.4+** on native Windows — see [Permissions and Windows protection](#permissions-and-windows-protection)).

Key operational rules:

- `--output` must be outside the source run directory (and outside `--extras`).
- Existing destination directories (`<output>/<run-name>`) are never
  overwritten.
- Wait for `start-run.py` to exit before archiving if you want to capture the
  post-run review it launches after hub shutdown.
- In batch mode (`--runs-root`), the `post-run-reports` sibling directory is
  skipped as a run source; each failed run is reported to stderr without
  publishing a partial staging directory, and the batch continues to the next
  source directory (exiting `1` if any run failed).

## On-disk layout

Each archived run directory `<output>/<run-name>/` keeps the hub state under
`state/` so it mirrors a live hub's state directory 1-to-1:

```text
<output>/<run-name>/
├── inventory.json                   # Machine-readable index of collected files and gaps
├── robomate-root.json               # Worktree-root ownership marker from the source run
├── *-telemetry.jsonl                # Optional legacy telemetry beside state/ (if present)
├── state/                           # Pass this directory to scripts/hub-report.py --state-dir
│   ├── hub.db                       # Checked standalone SQLite backup (journal_mode=DELETE)
│   ├── hub.json                     # Hub metadata (optional)
│   ├── config.toml                  # Hub config (optional)
│   ├── logs/
│   │   └── hub.log                  # Hub service log (plus rotated *.log*, excluding *.lock)
│   ├── sessions/
│   │   ├── alice.jsonl              # Launcher session records (model history, conversation IDs)
│   │   ├── bob.jsonl
│   │   ├── charlie.jsonl
│   │   ├── alice-bridge.jsonl       # Bridge telemetry (auto-discovered by hub-report.py)
│   │   ├── bob-bridge.jsonl
│   │   ├── charlie-bridge.jsonl
│   │   └── *-resume.md              # Optional resume prompts
│   └── runs/
│       └── <run_id>/                # One folder per workflow in state/hub.db
│           ├── statement.md         # Verbatim statement bytes extracted and hash-checked from hub.db
│           ├── manifest.json        # Delivery manifest (PR/MR URL, SHAs, forge metadata)
│           ├── report.md            # Final run report (robomate report)
│           ├── closeout/            # Retrospective reports and closeout/index.json
│           ├── post-run/
│           │   ├── report.md        # Per-run post-run review report
│           │   ├── record.json      # Per-run post-run review record (harness, conversation_id)
│           │   └── prompt.md        # Optional post-run review prompt
│           └── denise/              # Optional Denise consultation records
│               ├── settings.json
│               ├── reports/
│               └── consultations/
├── logs/
│   └── launcher/                    # Launcher logs from <run-dir>/logs/*.log* (excluding *.lock)
│       ├── alice.log
│       ├── bob.log
│       ├── charlie.log
│       └── hub.log
├── post-run-reports/                # Matching central post-run reports and prr-record.*.json
│   └── <subdir>/
├── transcripts/                     # Matched native harness conversations, by conversation ID
│   ├── claude-code/<conversation_id>/
│   ├── codex/<conversation_id>/
│   ├── opencode/<conversation_id>/session.json
│   └── antigravity/<conversation_id>/
│       ├── conversation.db          # Checked standalone SQLite backup
│       └── brain/
└── extras/                          # Curated supplemental files copied from --extras/<run-name>/
```

### Run and workflow identification

- **Run directory (`run_name`)**: the basename of the source `start-run.py`
  directory (`<run-name>`), used as the archive folder name and recorded in
  `inventory.json` as `run_name` alongside `source`.
- **Workflows (`run_id`)**: every row in `workflow` inside `state/hub.db`,
  ordered by `(created, run_id)`. Every workflow in the hub must be in a
  terminal state (`done` or `abandoned`); an active or queued workflow fails
  archiving for that source directory so live runs are never snapshotted
  half-finished.
- **Statement integrity**: when `workflow.statement_sha256` resolves in the
  `statement` table, the collector verifies `sha256(bytes) == statement_sha256`
  before writing `state/runs/<run_id>/statement.md`. A digest mismatch fails
  archiving for that hub.
- **Delivery metadata**: when `manifest.json` is present and valid JSON,
  `inventory.json` surfaces `pr_url`, `approved_sha`, `merged_sha`,
  `git_revision`, `origin`, and `forge` under the corresponding `runs[]` entry.

### Shared hub data vs. per-run evidence

A single `start-run.py` hub can execute multiple queued workflows sequentially.
The archive reflects that boundary directly:

- **Shared hub data** lives once per archive under `state/hub.db`,
  `state/hub.json`, `state/config.toml`, `state/logs/`, `state/sessions/`,
  `logs/launcher/`, and `robomate-root.json`.
- **Per-workflow evidence** lives under `state/runs/<run_id>/`, one directory
  per workflow row in `state/hub.db`.
- **Native harness transcripts** live under
  `transcripts/<harness>/<conversation_id>/`, deduplicated by
  `(harness, conversation_id)`. Local transcript collection is implemented for
  `claude-code`, `codex`, `opencode`, and `antigravity`. Recorded conversations
  from other harnesses (such as `devin`) are listed in `transcripts` and `gaps`
  with an unsupported-harness reason and can be included manually via
  `--extras`. Each entry in `inventory.json["transcripts"]`
  lists `recorded_for` (for example `["20261220_abc12345/bob"]` or
  `["20261220_abc12345/post-run"]`) so reviewers can map every conversation back
  to the workflow and role that produced it.

### SQLite backups

`state/hub.db` (and AntiGravity `conversation.db` files) are copied via
SQLite's online `backup()` API with a 30-second deadline, verified with
`PRAGMA quick_check` (`[("ok",)]`), and switched to `PRAGMA journal_mode=DELETE`
so the archived database is a standalone file requiring no `-wal` or `-shm`
sidecars. Source databases are opened read-only (`mode=ro`, falling back to
`immutable=1` on read-only mounts only when no WAL/journal data exists and the
file signature is unchanged across the read).

## What is optional vs. excluded

### Optional artifacts

Collected when present; absent optional files do not mark the archive partial.
Per-run optional entries (`post_run_prompt` and `denise`) are recorded under
`runs[*].artifacts` with `"optional": true`; optional hub and archive-level
files are listed in their respective inventory buckets when present and omitted
when absent:

- `state/hub.json`, `state/config.toml`
- `state/sessions/*-resume.md`
- `state/runs/<run_id>/post-run/prompt.md`
- `state/runs/<run_id>/denise/settings.json`, `denise/reports/`,
  `denise/consultations/`
- Legacy `*-telemetry.jsonl` / `*.telemetry.jsonl` files beside `state/`
- Curated `--extras/<run-name>/` files (copied to `extras/`)

### Excluded by design (allowlist + symlink/junction rejection)

`scripts/archive-run.py` copies only explicitly allowlisted paths and rejects
any symlink or Windows junction anywhere below a selected root (`plain()`). The
following are **never** copied into an archive:

- Hub credentials: `token/` (including `token/token`)
- Denise private config and scratch: `denise/configs/`, `denise/tmp/`
- Run scratch and caches: `<run-dir>/tmp/`
- Lock files: `*.lock`
- Git checkouts and agent worktrees
- Out-of-tree symlinks and Windows directory junctions
- Unrelated central post-run reports whose name does not match `<run-name>` (a
  prefixed report `<prefix>-<run-name>` is accepted only when its bytes match a
  local `state/runs/*/post-run/report.md` verbatim)
- Unrelated harness conversations, OpenCode `credential` tables, and OpenCode
  `share_url` fields

## Interpreting `inventory.json`

Every published archive contains `<archive>/inventory.json` (schema version
`1`). Key top-level fields:

| Field | Meaning |
|---|---|
| `schema_version` | Inventory format version (`1`). |
| `source`, `run_name` | Original source path and run directory name. |
| `hub_state_dir` | Relative path to pass to `scripts/hub-report.py --state-dir` (`"state"`). |
| `collected_at` | UTC ISO-8601 timestamp when the archive was assembled. |
| `partial` | `false` when every expected artifact and recorded transcript was collected; `true` when `gaps` is non-empty. |
| `hub` | Relative paths of `database`, `files`, `launcher_logs`, `hub_logs`, `sessions`, and `bridge_telemetry`. |
| `runs` | One object per workflow in `state/hub.db` with `run_id`, `status`, manifest delivery fields, and per-artifact status under `artifacts` (`statement`, `manifest`, `final_report`, `closeout`, `post_run_report`, `post_run_record`, `post_run_prompt`, `denise`). |
| `post_run_reports` | Status (`"collected"` or `"missing"`) and relative paths of matched central post-run reports. |
| `transcripts` | One entry per recorded `(harness, conversation_id)` with `recorded_for`, `status` (`"collected"`, `"missing"`, or `"failed"`), and `path` or `reason`. |
| `supplemental_files` | Sorted relative paths copied from `--extras/<run-name>/`. |
| `gaps` | Structured list of every missing or failed expected artifact (`artifact`, `scope`, `status`, `reason`, plus optional identifiers such as `agent`, `name`, `harness`, `conversation_id`). |
| `notes` | Human-readable one-line summary of each entry in `gaps`. |

### Partial publication vs. hard failures

- **Partial archives are published** when non-core evidence is absent or
  unreadable: missing `closeout/`, missing per-run or central post-run reports,
  missing `manifest.json` or `report.md`, missing launcher/hub logs, missing
  session records or bridge telemetry, missing or unreadable transcripts, or
  malformed JSON in a non-core record. Every such gap is recorded in
  `inventory.json["gaps"]` and sets `"partial": true`.
- **Hard failures leave no archive published** (the `.archive-*` staging
  directory is cleaned up): missing or ambiguous hub state directory, symlinked
  or corrupt `hub.db`, any non-terminal workflow (`active` or `queued`),
  invalid `run_id`, statement SHA-256 mismatch, or an already-existing
  destination path.

## Using `scripts/hub-report.py` against an archive

Because hub state is stored under `<archive>/state/`, a normal `--state-dir`
invocation works directly against the generated archive without rearranging
files or supplying `--telemetry`:

```sh
# Text summary (reads state/hub.db, state/sessions/*.jsonl, and state/sessions/*-bridge.jsonl)
uv run --locked python scripts/hub-report.py --state-dir ~/rbm-archive/my-run/state

# Machine-readable JSON or Markdown
uv run --locked python scripts/hub-report.py --state-dir ~/rbm-archive/my-run/state --format json
uv run --locked python scripts/hub-report.py --state-dir ~/rbm-archive/my-run/state --format md
```

### Selecting one workflow from a shared-hub archive (`--run-id`, #1055)

When an archived hub contains multiple completed workflows (listed in
`inventory.json["runs"]`), `scripts/hub-report.py` currently aggregates the
whole `hub.db` and reports the first workflow. Once
[#1055](https://github.com/RoboNater/robomate/issues/1055) adds `--run-id`
filtering to `scripts/hub-report.py`, select an individual workflow from a
shared-hub archive by passing its `run_id` from `inventory.json`:

```sh
uv run --locked python scripts/hub-report.py \
  --state-dir ~/rbm-archive/my-run/state \
  --run-id 20261220_eb29b8da
```

## Permissions and Windows protection

Archives contain private prompts, tool outputs, session histories, and
repository data.

- **POSIX (Linux / macOS)**: `--output` (when newly created) and each published
  archive directory `<output>/<run-name>` are created with mode `0o700`
  (owner-only read/write/execute, explicitly enforced with `chmod(0o700)`).
- **Native Windows (Python 3.12.4+ required)**:
  - `pyproject.toml` keeps `requires-python = ">=3.12"` for the workspace as a
    whole, but Python's `os.mkdir(mode=0o700)` on Windows only applies a
    private NTFS DACL starting in **Python 3.12.4**
    ([Python 3.12 `os.mkdir` documentation](https://docs.python.org/3.12/library/os.html#os.mkdir)).
  - `scripts/archive-run.py` therefore enforces `sys.version_info >= (3, 12, 4)`
    at runtime on Windows (`sys.platform == "win32"`) before creating any archive or
    output directory, failing fast on Python 3.12.0–3.12.3 instead of silently
    publishing world/group-readable directories.
  - On Python 3.12.4+, `mkdir(mode=0o700)` sets a protected DACL (`D:P`,
    inheritance disabled) granting access only to `SYSTEM`,
    `BUILTIN\Administrators`, and `OWNER RIGHTS`. All files and subdirectories
    created inside the staging archive inherit that protected DACL, and the
    same-volume rename to `<output>/<run-name>` preserves it.
- **Interaction with Windows Codex restricted-token sandboxes (#995, #1000,
  #1039, #1064)**:
  - On Windows Python 3.12.4+, a `0o700` (`OWNER RIGHTS`-only) DACL blocks
    Codex's Windows `unelevated` restricted-token sandbox from reading the
    archive (`Access Denied`), because `OWNER RIGHTS` fails the restricted
    primary-token access check even after Codex grants its capability SID.
  - For archives, this restriction is **intentional**: private `0o700` protects
    archived run data and transcripts from both other local Windows accounts
    and sandboxed agents by default.
  - Consequently, batch post-run review of archived runs on Windows should run
    outside a restricted-token sandbox (or on Linux). If an operator explicitly
    wants a sandboxed Windows agent to inspect an archive, copy the needed
    subset into a separate working directory with appropriate read permissions
    rather than weakening the archive store's default ACL.
