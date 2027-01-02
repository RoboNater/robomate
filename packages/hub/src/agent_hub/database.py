"""SQLite schema creation for durable hub state."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path

from agent_hub_common import (
    UNKNOWN,
    AgentStatus,
    EventKind,
    EventState,
    ModelSource,
    StandingRole,
    TaskState,
    WorkflowStatus,
)
from agent_hub_common.startup import stage

# v41 is #1160's operator_notice table for launcher fast-exit warnings.
# v40 adds join_grant and grant_session tables, agent.join_route,
# agent.start_from, task.start_from, and widens agent.workspace_kind for
# 'adopted' (#809).
# v39 adds idx_call_log_workflow_started for per-run reports and retention (#23).
# v38 widens event.kind for orchestrator_action_due (#937).
# v37 widens event.kind for agent_replaced and stores the pending handoff (#907).
# v36 is #814's `agent.bridge_source_json`, the joining bridge's reported
# source identity beside the hub's own revision.
# v35 is #502's worker-wait operator question binding.
# v34 is #453's abandonment audit and workflow/event CHECK changes.
# v33 is #723's run attribution (workflow_id on event/decision/message),
# `agent_released` event kind and `recorded` event state for hub-only records.
# v32 is #621's (PR #727) schema.
# v31 is #451's durable workflow PR, head and delivery evidence.
# v30 is #450's stored closeout task context.
# v29 is #423's durable workflow export completion marker.
# v28 is #272's stall operator-question linkage and stall_action event kind.
# v27 is #215's durable closeout reports and collection/expected authors.
# v26 is #315's run branch on `workflow` (`robomate/<hub>/<agent>/<label>`).
# v25 is #244's agent workspace path and kind (`worktree` or `clone`).
# v24 is #281's forge-reported `gate_reading.merged_sha`.
# v23 is #241's `work_submitted` event kind for `robomate submit`.
# v22 is #240's run identity and sequential queue: `workflow.run_id`
# (unique), `workflow.statement_sha256`, `queued` status, and the `statement`
# table (SHA-256 key, bytes, size, source, created).
# v21 is #238's `agent.standing_role` and `join` profile columns
# (`harness_source`, `effort`, `effort_source`).
# v20 is #95's `orchestrator_last_call`: one row, the orchestrator's latest
# substantive `/rpc` call, so status can still say when Alice last did
# anything after a hub restart.
# v19 is #19's `host_paused` event kind and task lease clock-shift accounting.
# v18 is #171's task-wait question binding and withdrawal provenance.
# v17 is #144's `stall_episode` table and the `agent_stalled` event kind.
# v16 is #132's `operator_question.resumed_by`, the decision that ended a
# question's escalation. v15 is #129's `operator_question` table and the `user_answered` event kind.
# v14 is #128's caller attribution: `decision.actor`/`session` and the
# `rpc_audit` table. v13 is #105's durable gate readings. v12 is #126's
# observed peer addresses on `agent`, after #77's v11
# `agent.declared_model`, #78's v10 `call_log` byte accounting and #51's v9
# durable binding from an assignment to its triggering event.
# Bumping this means first dumping the version it replaces:
# `uv run python dev/dump-schema.py` writes tests/fixtures/schema_v<N>.sql,
# which is what the migration tests replay instead of a fixture written from
# memory (#54).
SCHEMA_VERSION = 41


class DatabaseVersionError(RuntimeError):
    """Raised when the on-disk schema does not match this application."""


class MigrationError(RuntimeError):
    """Raised when a migration cannot leave the database in a usable state."""


def _sql_values(enum_type: type[StrEnum]) -> str:
    # Values come only from closed application enums, never from runtime input.
    return ", ".join(f"'{item.value}'" for item in enum_type)


# The worker identity profile (spec §3). Declared once so a fresh schema and a
# migrated one get identical columns.
_BASE_PROFILE_COLUMNS = {
    "harness": f"TEXT NOT NULL DEFAULT '{UNKNOWN}'",
    "harness_version": f"TEXT NOT NULL DEFAULT '{UNKNOWN}'",
    "provider": f"TEXT NOT NULL DEFAULT '{UNKNOWN}'",
    "model": f"TEXT NOT NULL DEFAULT '{UNKNOWN}'",
    "model_source": f"TEXT NOT NULL DEFAULT '{UNKNOWN}'"
    f" CHECK (model_source IN ({_sql_values(ModelSource)}))",
    "workspace_id": "TEXT",
}
# What the runtime itself reported (#77). Nullable so a row written before the
# column existed is not forced to claim anything; readers treat NULL as unknown.
DECLARED_MODEL_COLUMNS = {
    "declared_model": f"TEXT DEFAULT '{UNKNOWN}'",
}
PROFILE_COLUMNS = _BASE_PROFILE_COLUMNS | DECLARED_MODEL_COLUMNS
# Where a worker's requests were seen coming from (#126): the transport peer
# the hub observed, not anything the worker claimed. Nullable, since no row
# written before v12 recorded it and it cannot be recovered afterwards.
PEER_ADDRESS_COLUMNS = {
    "checkin_remote_addr": "TEXT",
    "last_remote_addr": "TEXT",
}
# Standing role and join profile provenance (#238, v21). Workers registered
# before v21 joined through the pre-M2 worker path, which accepted any task
# role, so `worker` is the truthful default for them.
JOIN_COLUMNS = {
    "standing_role": f"TEXT NOT NULL DEFAULT '{StandingRole.WORKER.value}'"
    f" CHECK (standing_role IN ({_sql_values(StandingRole)}))",
    "harness_source": f"TEXT NOT NULL DEFAULT '{UNKNOWN}'"
    f" CHECK (harness_source IN ({_sql_values(ModelSource)}))",
    "effort": f"TEXT NOT NULL DEFAULT '{UNKNOWN}'",
    "effort_source": f"TEXT NOT NULL DEFAULT '{UNKNOWN}'"
    f" CHECK (effort_source IN ({_sql_values(ModelSource)}))",
}
# Agent workspace path and kind (#244, v25; widened for 'adopted' in v40, #809).
# Worktrees created at join record their path with kind `worktree`; an
# explicit `HUB_WORKSPACE` clone records its path with kind `clone`; an
# operator-authorized live-session adoption records its path with kind
# `adopted`. Rows written before v25 (and legacy registrations that report no
# path) hold NULL, which the CHECK admits.
WORKSPACE_COLUMNS = {
    "workspace_path": "TEXT",
    "workspace_kind": "TEXT CHECK (workspace_kind IN ('worktree', 'clone', 'adopted'))",
}
# How the agent joined and any starting ref carried from a grant (#809, v40).
# Rows written before v40 hold NULL.
JOIN_GRANT_AGENT_COLUMNS = {
    "join_route": "TEXT CHECK (join_route IN ('bearer', 'grant'))",
    "start_from": "TEXT",
}
# The joining bridge's reported source identity (#814, v36). Stored as a small
# JSON object so a manifest can show each agent's bridge beside the hub's
# revision. Rows written before v36, and joins from bridges that report
# nothing, hold NULL.
BRIDGE_SOURCE_COLUMNS = {
    "bridge_source_json": "TEXT",
}
_AGENT_SQL = "".join(
    f"\n    {name} {spec},"
    for name, spec in (
        PROFILE_COLUMNS
        | PEER_ADDRESS_COLUMNS
        | JOIN_COLUMNS
        | WORKSPACE_COLUMNS
        | JOIN_GRANT_AGENT_COLUMNS
        | BRIDGE_SOURCE_COLUMNS
    ).items()
)


SCHEMA = f"""
CREATE TABLE IF NOT EXISTS statement (
    sha256 TEXT PRIMARY KEY,
    bytes BLOB NOT NULL,
    size INTEGER NOT NULL,
    source TEXT NOT NULL,
    created TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflow (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL UNIQUE,
    goal TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ({_sql_values(WorkflowStatus)})),
    policy_json TEXT NOT NULL DEFAULT '{{}}',
    statement_sha256 TEXT,
    branch TEXT,
    created TEXT NOT NULL,
    exported_at TEXT,
    pr_url TEXT,
    approved_sha TEXT,
    delivery_merged_sha TEXT,
    delivery_verified_at TEXT,
    activated_at TEXT,
    ci_watch_expired_at TEXT,
    abandoned_at TEXT,
    abandoned_by TEXT,
    abandonment_reason TEXT,
    FOREIGN KEY (statement_sha256) REFERENCES statement(sha256)
);

CREATE TABLE IF NOT EXISTS agent (
    name TEXT PRIMARY KEY,
    capabilities_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL CHECK (status IN ({_sql_values(AgentStatus)})),
    context_id TEXT UNIQUE,
    last_seen TEXT NOT NULL,
    worker_instance_id TEXT NOT NULL DEFAULT '',
    last_heartbeat TEXT NOT NULL DEFAULT '',
    last_progress_at TEXT,
    current_task_id TEXT,{_AGENT_SQL}
    replacement_json TEXT,
    FOREIGN KEY (current_task_id) REFERENCES task(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS task (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    assignee TEXT,
    role TEXT NOT NULL,
    title TEXT NOT NULL,
    instructions TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ({_sql_values(TaskState)})),
    lease_expires TEXT,
    lease_duration_s REAL NOT NULL DEFAULT 1800,
    lease_clock_shift_s REAL NOT NULL DEFAULT 0,
    result_json TEXT,
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    pr_head_sha TEXT,
    start_from TEXT,
    source_event_id INTEGER,
    closeout_context_json TEXT,
    FOREIGN KEY (workflow_id) REFERENCES workflow(id) ON DELETE CASCADE,
    FOREIGN KEY (assignee) REFERENCES agent(name) ON DELETE SET NULL,
    FOREIGN KEY (source_event_id) REFERENCES event(id)
);

CREATE TABLE IF NOT EXISTS message (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT,
    workflow_id TEXT,
    context_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('to_alice', 'from_alice')),
    parts_json TEXT NOT NULL,
    ts TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES task(id) ON DELETE CASCADE,
    FOREIGN KEY (workflow_id) REFERENCES workflow(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ({_sql_values(EventKind)})),
    payload_json TEXT NOT NULL,
    workflow_id TEXT,
    state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ({_sql_values(EventState)})),
    delivery_id TEXT,
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    delivered_at TEXT,
    delivery_expires TEXT,
    acked_at TEXT,
    ts TEXT NOT NULL,
    FOREIGN KEY (workflow_id) REFERENCES workflow(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS ci_watch (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id TEXT NOT NULL REFERENCES workflow(id) ON DELETE CASCADE,
    pr_url TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    deadline TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending', 'settled')),
    active INTEGER NOT NULL CHECK (active IN (0, 1)),
    UNIQUE (workflow_id, pr_url)
);

CREATE TABLE IF NOT EXISTS decision (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    summary TEXT NOT NULL,
    rationale TEXT NOT NULL,
    key TEXT,
    actor TEXT,
    session TEXT,
    workflow_id TEXT,
    FOREIGN KEY (workflow_id) REFERENCES workflow(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS operation (
    actor TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created TEXT NOT NULL,
    PRIMARY KEY (actor, operation_id)
);

CREATE TABLE IF NOT EXISTS call_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    boundary TEXT NOT NULL CHECK (boundary IN ('a2a', 'mcp')),
    actor TEXT NOT NULL,
    tool TEXT NOT NULL,
    outcome TEXT NOT NULL,
    status INTEGER,
    bytes_in INTEGER NOT NULL,
    bytes_out INTEGER NOT NULL,
    content_bytes INTEGER,
    repeat_bytes INTEGER,
    task_id TEXT,
    workflow_id TEXT,
    started TEXT NOT NULL,
    finished TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gate_reading (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    workflow_id TEXT,
    pr_url TEXT NOT NULL,
    expected_head_sha TEXT NOT NULL,
    current_head_sha TEXT,
    pr_state TEXT,
    head_matches INTEGER CHECK (head_matches IN (0, 1)),
    ci TEXT,
    mergeable TEXT,
    merge_state_status TEXT,
    base_ref TEXT,
    base_sha TEXT,
    main_sha TEXT,
    base_behind_main INTEGER CHECK (base_behind_main IN (0, 1)),
    elapsed_s REAL NOT NULL,
    checks_json TEXT NOT NULL DEFAULT '[]',
    error_code INTEGER,
    merged_sha TEXT,
    FOREIGN KEY (workflow_id) REFERENCES workflow(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS rpc_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT,
    session TEXT,
    method TEXT NOT NULL,
    outcome TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS operator_question (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id TEXT NOT NULL,
    asked TEXT NOT NULL,
    actor TEXT NOT NULL,
    session TEXT,
    question TEXT NOT NULL,
    options_json TEXT,
    answer TEXT,
    answered TEXT,
    answered_by TEXT,
    resumed_by INTEGER,
    waiting_on_task_id TEXT,
    waiting_on_agent TEXT,
    waiting_on_workspace_id TEXT,
    asked_after_event_id INTEGER NOT NULL DEFAULT 0,
    withdrawn TEXT,
    withdrawn_by TEXT,
    withdrawn_session TEXT,
    withdrawal_reason TEXT,
    settling_event_id INTEGER,
    FOREIGN KEY (workflow_id) REFERENCES workflow(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS orchestrator_last_call (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    actor TEXT NOT NULL,
    session TEXT NOT NULL,
    kind TEXT NOT NULL,
    ts TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stall_episode (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id TEXT,
    role TEXT NOT NULL CHECK (role IN ('orchestrator', 'worker')),
    actor TEXT NOT NULL,
    instance TEXT,
    task_id TEXT,
    started TEXT NOT NULL,
    assessed TEXT NOT NULL,
    cleared TEXT,
    cleared_reason TEXT,
    reasons_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    event_id INTEGER,
    escalation_question_id INTEGER,
    FOREIGN KEY (workflow_id) REFERENCES workflow(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS operator_notice (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id TEXT NOT NULL,
    agent TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    cleared TEXT,
    cleared_reason TEXT,
    FOREIGN KEY (workflow_id) REFERENCES workflow(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS closeout_collection (
    workflow_id TEXT PRIMARY KEY REFERENCES workflow(id) ON DELETE CASCADE,
    requested_at TEXT NOT NULL,
    deadline TEXT NOT NULL,
    paused_at TEXT,
    finalized_at TEXT
);
CREATE TABLE IF NOT EXISTS closeout_expected (
    workflow_id TEXT NOT NULL REFERENCES workflow(id) ON DELETE CASCADE,
    author TEXT NOT NULL,
    author_kind TEXT NOT NULL CHECK (author_kind IN ('worker', 'orchestrator')),
    context_id TEXT,
    missing_reason TEXT,
    PRIMARY KEY (workflow_id, author)
);
CREATE TABLE IF NOT EXISTS agent_closeout_report (
    workflow_id TEXT NOT NULL,
    author TEXT NOT NULL,
    report_id TEXT NOT NULL UNIQUE,
    submitted_at TEXT NOT NULL,
    session TEXT NOT NULL,
    timing TEXT NOT NULL CHECK (timing IN ('collected_before_closeout', 'after_closeout')),
    report_json TEXT NOT NULL,
    PRIMARY KEY (workflow_id, author),
    FOREIGN KEY (workflow_id, author) REFERENCES closeout_expected(workflow_id, author)
);

CREATE TABLE IF NOT EXISTS join_grant (
    id TEXT PRIMARY KEY,
    secret_hash TEXT NOT NULL UNIQUE,
    token_kind TEXT NOT NULL CHECK (token_kind IN ('short', 'secure')),
    agent_name TEXT NOT NULL,
    standing_role TEXT NOT NULL CHECK (standing_role IN ({_sql_values(StandingRole)})),
    adopt_workspace INTEGER NOT NULL DEFAULT 0 CHECK (adopt_workspace IN (0, 1)),
    start_from TEXT,
    allow_takeover INTEGER NOT NULL DEFAULT 0 CHECK (allow_takeover IN (0, 1)),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    redeemed_at TEXT,
    redeemed_remote_addr TEXT,
    revoked_at TEXT,
    workflow_id TEXT,
    FOREIGN KEY (workflow_id) REFERENCES workflow(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS grant_session (
    token_hash TEXT PRIMARY KEY,
    grant_id TEXT NOT NULL UNIQUE,
    agent_name TEXT NOT NULL,
    standing_role TEXT NOT NULL CHECK (standing_role IN ({_sql_values(StandingRole)})),
    adopt_workspace INTEGER NOT NULL DEFAULT 0 CHECK (adopt_workspace IN (0, 1)),
    start_from TEXT,
    allow_takeover INTEGER NOT NULL DEFAULT 0 CHECK (allow_takeover IN (0, 1)),
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    FOREIGN KEY (grant_id) REFERENCES join_grant(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_task_workflow_state ON task(workflow_id, state);
CREATE INDEX IF NOT EXISTS idx_task_assignee ON task(assignee);
CREATE UNIQUE INDEX IF NOT EXISTS idx_task_source_event_id
    ON task(source_event_id) WHERE source_event_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_message_context_ts ON message(context_id, ts);
CREATE INDEX IF NOT EXISTS idx_message_workflow ON message(workflow_id);
CREATE INDEX IF NOT EXISTS idx_event_state_id ON event(state, id);
CREATE INDEX IF NOT EXISTS idx_event_delivery_id ON event(delivery_id);
CREATE INDEX IF NOT EXISTS idx_event_workflow ON event(workflow_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_decision_key ON decision(key) WHERE key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_decision_workflow ON decision(workflow_id);
CREATE INDEX IF NOT EXISTS idx_call_log_actor ON call_log(actor, tool);
CREATE INDEX IF NOT EXISTS idx_call_log_workflow_started ON call_log(workflow_id, started);
CREATE INDEX IF NOT EXISTS idx_stall_episode_open ON stall_episode(cleared, role, actor);
CREATE UNIQUE INDEX IF NOT EXISTS idx_operator_notice_active
    ON operator_notice(workflow_id, agent, kind) WHERE cleared IS NULL;
CREATE INDEX IF NOT EXISTS idx_join_grant_agent ON join_grant(agent_name, created_at);
CREATE INDEX IF NOT EXISTS idx_join_grant_active ON join_grant(redeemed_at, revoked_at, expires_at);
"""
# `idx_decision_key` — not a column-level UNIQUE on `decision.key` — is what
# makes `log_decision` idempotent. It is partial (`key IS NOT NULL`), which is
# the intended semantics, and unlike a column constraint it is reachable by
# `ALTER TABLE`, so a migrated database can have it too (#59).


# `ALTER TABLE` can only append columns, and cannot add a column-level UNIQUE
# at all, so a migrated database reaches the current version with its columns in
# arrival order rather than the order `SCHEMA` declares. These are the tables
# that drift (#59); v8 rebuilds them into the declared shape. `workflow` drifts
# at v22 (new `run_id` UNIQUE, `statement_sha256`, and the `queued` CHECK).
REBUILT_TABLES = ("agent", "task", "event", "decision", "operator_question", "workflow", "message")

_CREATE_TABLE_RE = re.compile(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\(", re.IGNORECASE)


def _schema_statements() -> list[str]:
    return [statement.strip() for statement in SCHEMA.split(";") if statement.strip()]


def _canonical_tables() -> dict[str, str]:
    """The `CREATE TABLE` statement `SCHEMA` declares, per table name."""

    statements = {}
    for statement in _schema_statements():
        match = _CREATE_TABLE_RE.match(statement)
        if match is not None:
            statements[match.group(1)] = statement
    return statements


def _index_statements() -> list[str]:
    return [
        statement
        for statement in _schema_statements()
        if statement.upper().startswith("CREATE INDEX")
        or statement.upper().startswith("CREATE UNIQUE INDEX")
    ]


def _normalized_sql(sql: str) -> str:
    """Collapse whitespace and `IF NOT EXISTS` so two spellings compare equal."""

    return " ".join(sql.replace("IF NOT EXISTS ", "").replace("if not exists ", "").split())


def connect(path: Path) -> sqlite3.Connection:
    """Open a configured SQLite connection."""

    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def initialize_database(path: Path, state_dir: Path | None = None) -> None:
    """Create the database and apply the initial schema or migrations."""

    path.parent.mkdir(parents=True, exist_ok=True)
    with database(path) as connection:
        current_version = connection.execute("PRAGMA user_version").fetchone()[0]
        if current_version == SCHEMA_VERSION:
            return
        if current_version == 0:
            stage("fresh schema initialization started")
            connection.executescript(
                f"BEGIN IMMEDIATE;\n{SCHEMA}\nPRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;"
            )
            return
        if current_version > SCHEMA_VERSION:
            raise DatabaseVersionError(
                f"database schema version {current_version} is incompatible with "
                f"expected version {SCHEMA_VERSION}"
            )
        stage("database migrations started")
        connection.execute("BEGIN IMMEDIATE")
        # Each step inspects the table rather than trusting the version number,
        # so it is safe to re-run and migrations compose across schema versions
        # (any of v1-v21 -> v22).
        _migrate_agent_profile(connection)
        _migrate_operation_table(connection)
        _migrate_worker_heartbeat(connection)
        _migrate_event_delivery(connection)
        _migrate_decision_key(connection)
        _migrate_task_pr_head_sha(connection)
        _migrate_task_source_event_id(connection)
        if "closeout_context_json" not in _columns(connection, "task"):
            connection.execute("ALTER TABLE task ADD COLUMN closeout_context_json TEXT")
        _migrate_call_log(connection)
        _migrate_call_log_workflow_started(connection)
        _migrate_declared_model(connection)
        _migrate_peer_addresses(connection)
        _migrate_gate_reading(connection)
        _migrate_caller_attribution(connection)
        _migrate_operator_question(connection)
        _migrate_question_resumed_by(connection)
        _migrate_stall_episode(connection)
        _migrate_operator_notice(connection)
        if "escalation_question_id" not in _columns(connection, "stall_episode"):
            connection.execute(
                "ALTER TABLE stall_episode ADD COLUMN escalation_question_id INTEGER"
            )
        _migrate_question_withdrawal(connection)
        _migrate_lease_clock_shift(connection)
        _migrate_orchestrator_last_call(connection)
        _migrate_standing_role_and_join_profile(connection)
        _migrate_run_identity_and_queue(connection)
        _migrate_workspace_path_and_kind(connection)
        _migrate_workflow_branch(connection)
        _migrate_bridge_source(connection)
        _migrate_join_grants(connection)
        if "replacement_json" not in _columns(connection, "agent"):
            connection.execute("ALTER TABLE agent ADD COLUMN replacement_json TEXT")
        for table in (
            "closeout_collection",
            "closeout_expected",
            "agent_closeout_report",
            "ci_watch",
        ):
            connection.execute(_canonical_tables()[table])
        _migrate_export_completion(connection, state_dir if state_dir is not None else path.parent)
        _migrate_run_attribution(connection)
        workflow_columns = _columns(connection, "workflow")
        for column in (
            "pr_url",
            "approved_sha",
            "delivery_merged_sha",
            "delivery_verified_at",
            "activated_at",
            "ci_watch_expired_at",
            "abandoned_at",
            "abandoned_by",
            "abandonment_reason",
        ):
            if column not in workflow_columns:
                connection.execute(f"ALTER TABLE workflow ADD COLUMN {column} TEXT")

    # v8 (#59). Outside the transaction above: the rebuild needs its own
    # connection, because `PRAGMA foreign_keys` is a no-op inside one. The
    # version is stamped only once it succeeds, so a failed rebuild leaves a
    # database that the next run migrates again rather than one that claims to
    # be current.
    stage("database table rebuild started")
    _rebuild_drifted_tables(path)
    with database(path) as connection:
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _migrate_export_completion(connection: sqlite3.Connection, state_dir: Path) -> None:
    """Preserve deletions while retrying recognizable interrupted legacy exports."""
    if "exported_at" in _columns(connection, "workflow"):
        return
    connection.execute("ALTER TABLE workflow ADD COLUMN exported_at TEXT")
    runs = connection.execute(
        "SELECT w.id, w.run_id, c.workflow_id AS collection_id FROM workflow w"
        " LEFT JOIN closeout_collection c ON c.workflow_id = w.id WHERE w.status = 'done'"
    ).fetchall()
    for run in runs:
        directory = state_dir / "runs" / run["run_id"] / "closeout"
        has_index = has_report = False
        if run["collection_id"] is not None:
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if entry.is_file():
                            has_index |= entry.name == "index.json"
                            has_report |= bool(re.fullmatch(r"report-[0-9]+\.md", entry.name))
            except FileNotFoundError:
                pass  # A missing directory may be an intentional deletion.
        if run["collection_id"] is None or has_index or not has_report:
            connection.execute(
                "UPDATE workflow SET exported_at = CURRENT_TIMESTAMP WHERE id = ?", (run["id"],)
            )


def _migrate_standing_role_and_join_profile(connection: sqlite3.Connection) -> None:
    """Add standing_role and join profile columns on agent (#238, v21).

    Agents recorded before v21 joined through the pre-M2 worker path, which
    accepted any task role, so `worker` is the truthful default for them.
    """

    columns = _columns(connection, "agent")
    for name, spec in JOIN_COLUMNS.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE agent ADD COLUMN {name} {spec}")


def _migrate_run_identity_and_queue(connection: sqlite3.Connection) -> None:
    """Add run identity, statement storage and the queued status (#240, v22).

    Every existing workflow gets a `run_id` from its `created` date and the
    first 8 hex of its `id` (`<YYYYMMDD>_<8 hex>`). `statement_sha256` stays
    NULL for legacy rows: no statement was stored before v22.
    """

    connection.execute(_canonical_tables()["statement"])
    columns = _columns(connection, "workflow")
    if "run_id" not in columns:
        connection.execute("ALTER TABLE workflow ADD COLUMN run_id TEXT")
    if "statement_sha256" not in columns:
        connection.execute("ALTER TABLE workflow ADD COLUMN statement_sha256 TEXT")

    for row in connection.execute(
        "SELECT id, created FROM workflow WHERE run_id IS NULL OR run_id = ''"
    ).fetchall():
        workflow_id = str(row["id"])
        created = str(row["created"] or "")
        date_part = "".join(ch for ch in created[:10] if ch.isdigit())
        if len(date_part) != 8:
            date_part = "19700101"
        hex_chars = "".join(ch for ch in workflow_id[:8] if ch in "0123456789abcdefABCDEF")
        if len(hex_chars) == 8:
            hex_part = hex_chars.lower()
        else:
            # Legacy test ids (e.g. 'wf-...') are not hex; derive deterministically.
            hex_part = hashlib.sha256(workflow_id.encode("utf-8")).hexdigest()[:8]
        run_id = f"{date_part}_{hex_part.lower()}"
        # The pre-v22 invariant allowed only one workflow, so a collision
        # cannot happen on a real hub; the loop below keeps the migration
        # total rather than failing on a hand-built fixture.
        suffix = 0
        candidate = run_id
        while (
            connection.execute("SELECT 1 FROM workflow WHERE run_id = ?", (candidate,)).fetchone()
            is not None
        ):
            suffix += 1
            candidate = f"{run_id}{suffix}"
        connection.execute("UPDATE workflow SET run_id = ? WHERE id = ?", (candidate, workflow_id))


def _migrate_workspace_path_and_kind(connection: sqlite3.Connection) -> None:
    """Add the agent workspace path and kind on agent (#244, v25).

    Worktrees created at join record their path with kind `worktree`; an
    explicit `HUB_WORKSPACE` clone records its path with kind `clone`. Rows
    written before v25 hold NULL for both, which the CHECK admits.
    """

    columns = _columns(connection, "agent")
    for name, spec in WORKSPACE_COLUMNS.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE agent ADD COLUMN {name} {spec}")


def _migrate_bridge_source(connection: sqlite3.Connection) -> None:
    """Add the joining bridge's reported source identity (#814, v36).

    Bridges could not report their checkout, revision or clean/dirty state
    before v36, and a row written then cannot recover it, so those rows hold
    NULL until the agent next joins.
    """

    columns = _columns(connection, "agent")
    for name, spec in BRIDGE_SOURCE_COLUMNS.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE agent ADD COLUMN {name} {spec}")


def _migrate_join_grants(connection: sqlite3.Connection) -> None:
    """Add join_grant, grant_session, join_route, start_from and adopted workspace (#809, v40).

    Rows written before v40 hold NULL for `join_route` and `start_from`; the
    table rebuild widens `agent.workspace_kind` to admit `'adopted'`.
    """

    for table in ("join_grant", "grant_session"):
        connection.execute(_canonical_tables()[table])
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_join_grant_agent ON join_grant(agent_name, created_at)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_join_grant_active "
        "ON join_grant(redeemed_at, revoked_at, expires_at)"
    )
    agent_columns = _columns(connection, "agent")
    for name, spec in JOIN_GRANT_AGENT_COLUMNS.items():
        if name not in agent_columns:
            connection.execute(f"ALTER TABLE agent ADD COLUMN {name} {spec}")
    if "start_from" not in _columns(connection, "task"):
        connection.execute("ALTER TABLE task ADD COLUMN start_from TEXT")


def _migrate_workflow_branch(connection: sqlite3.Connection) -> None:
    """Add the run's branch on workflow (#315, v26).

    The hub names `robomate/<hub>/<agent>/<label>` in the run's first
    implementer assignment; later tasks reuse it. Rows written before v26
    hold NULL, which is the truthful value for runs that never named one.
    """

    if "branch" not in _columns(connection, "workflow"):
        connection.execute("ALTER TABLE workflow ADD COLUMN branch TEXT")


def _migrate_run_attribution(connection: sqlite3.Connection) -> None:
    """Add nullable run attribution to event/decision/message (M4 Step 6a, #723).

    Every writer takes explicit attribution after this; the backfill here is
    authoritative-only: messages from their task, events only where a valid
    stored task/question/run reference establishes one workflow. Old decisions
    with no authoritative reference stay NULL: prose, decision keys and
    timestamp ranges are never parsed to invent an owner. True hub-level
    records (for example host-pause diagnostics with no run) remain NULL.
    """

    for table in ("event", "decision", "message"):
        if "workflow_id" not in _columns(connection, table):
            connection.execute(f"ALTER TABLE {table} ADD COLUMN workflow_id TEXT")

    # Messages: authoritative task reference only.
    connection.execute(
        "UPDATE message SET workflow_id = (SELECT workflow_id FROM task"
        " WHERE task.id = message.task_id)"
        " WHERE task_id IS NOT NULL AND workflow_id IS NULL"
        " AND EXISTS (SELECT 1 FROM task WHERE task.id = message.task_id)"
    )

    # Events: one workflow only when every valid stored reference agrees.
    rows = connection.execute(
        "SELECT id, payload_json FROM event WHERE workflow_id IS NULL"
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        candidates: set[str] = set()
        task_id = payload.get("task_id")
        if isinstance(task_id, str) and task_id:
            task_row = connection.execute(
                "SELECT workflow_id FROM task WHERE id = ?", (task_id,)
            ).fetchone()
            if task_row is not None and task_row["workflow_id"] is not None:
                candidates.add(str(task_row["workflow_id"]))
        question_id = payload.get("question_id")
        if isinstance(question_id, int):
            question_row = connection.execute(
                "SELECT workflow_id FROM operator_question WHERE id = ?", (question_id,)
            ).fetchone()
            if question_row is not None:
                candidates.add(str(question_row["workflow_id"]))
        payload_workflow_id = payload.get("workflow_id")
        if isinstance(payload_workflow_id, str) and payload_workflow_id:
            workflow_row = connection.execute(
                "SELECT id FROM workflow WHERE id = ?", (payload_workflow_id,)
            ).fetchone()
            if workflow_row is not None:
                candidates.add(str(payload_workflow_id))
            # An unknown workflow_id reference establishes nothing.
        run_id = payload.get("run_id")
        if isinstance(run_id, str) and run_id:
            run_row = connection.execute(
                "SELECT id FROM workflow WHERE run_id = ?", (run_id,)
            ).fetchone()
            if run_row is not None:
                candidates.add(str(run_row["id"]))
        if len(candidates) == 1:
            connection.execute(
                "UPDATE event SET workflow_id = ? WHERE id = ?",
                (next(iter(candidates)), row["id"]),
            )

    # Decisions stay NULL for legacy rows: no authoritative reference exists in
    # the row itself, and prose/keys/timestamps must not invent one.

    connection.execute("CREATE INDEX IF NOT EXISTS idx_event_workflow ON event(workflow_id)")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_decision_workflow ON decision(workflow_id)")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_message_workflow ON message(workflow_id)")


def _migrate_lease_clock_shift(connection: sqlite3.Connection) -> None:
    """Exclude detected pauses from a task's bounded renewal time (#19, v19)."""

    if "lease_clock_shift_s" not in _columns(connection, "task"):
        connection.execute(
            "ALTER TABLE task ADD COLUMN lease_clock_shift_s REAL NOT NULL DEFAULT 0"
        )


def _migrate_orchestrator_last_call(connection: sqlite3.Connection) -> None:
    """Add the orchestrator's persisted last call (#95, v20).

    Nothing recorded it before v20, so the table starts empty and status
    reports no last call until Alice next makes one.
    """

    connection.execute(_canonical_tables()["orchestrator_last_call"])


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate_question_withdrawal(connection: sqlite3.Connection) -> None:
    # Legacy questions keep their existing bindings. New bindings default to NULL.
    columns = _columns(connection, "operator_question")
    for name, spec in {
        "waiting_on_task_id": "TEXT",
        "waiting_on_agent": "TEXT",
        "waiting_on_workspace_id": "TEXT",
        "asked_after_event_id": "INTEGER NOT NULL DEFAULT 0",
        "withdrawn": "TEXT",
        "withdrawn_by": "TEXT",
        "withdrawn_session": "TEXT",
        "withdrawal_reason": "TEXT",
        "settling_event_id": "INTEGER",
    }.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE operator_question ADD COLUMN {name} {spec}")


def _migrate_agent_profile(connection: sqlite3.Connection) -> None:
    """Replace the v2 `runtime` column with the identity profile (#26).

    A recorded runtime was the harness name, so it carries over as `harness`;
    everything the old schema never captured is `unknown`.
    """

    columns = _columns(connection, "agent")
    for name, spec in _BASE_PROFILE_COLUMNS.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE agent ADD COLUMN {name} {spec}")
    if "runtime" in columns:
        connection.execute(
            "UPDATE agent SET harness = trim(runtime) WHERE trim(coalesce(runtime, '')) != ''"
        )
        connection.execute("ALTER TABLE agent DROP COLUMN runtime")


def _migrate_operation_table(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS operation (
            actor TEXT NOT NULL,
            operation_id TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            response_json TEXT NOT NULL,
            created TEXT NOT NULL,
            PRIMARY KEY (actor, operation_id)
        )
    """)
    columns = _columns(connection, "operation")
    if "created" not in columns:
        connection.execute("ALTER TABLE operation ADD COLUMN created TEXT NOT NULL DEFAULT ''")


def _migrate_worker_heartbeat(connection: sqlite3.Connection) -> None:
    """Add timer-driven liveness and instance identity fields for schema v5."""

    agent_columns = _columns(connection, "agent")
    if "worker_instance_id" not in agent_columns:
        connection.execute(
            "ALTER TABLE agent ADD COLUMN worker_instance_id TEXT NOT NULL DEFAULT ''"
        )
    if "last_heartbeat" not in agent_columns:
        connection.execute("ALTER TABLE agent ADD COLUMN last_heartbeat TEXT NOT NULL DEFAULT ''")
        connection.execute("UPDATE agent SET last_heartbeat = last_seen")
    if "last_progress_at" not in agent_columns:
        connection.execute("ALTER TABLE agent ADD COLUMN last_progress_at TEXT")

    task_columns = _columns(connection, "task")
    if "lease_duration_s" not in task_columns:
        connection.execute(
            "ALTER TABLE task ADD COLUMN lease_duration_s REAL NOT NULL DEFAULT 1800"
        )
        # Existing leases retain their original window where SQLite can derive
        # it; terminal tasks and malformed legacy timestamps keep the default.
        connection.execute("""
            UPDATE task
            SET lease_duration_s = max(
                0,
                (julianday(lease_expires) - julianday(created)) * 86400
            )
            WHERE lease_expires IS NOT NULL
              AND julianday(lease_expires) IS NOT NULL
              AND julianday(created) IS NOT NULL
        """)


def _migrate_event_delivery(connection: sqlite3.Connection) -> None:
    """Migrate event table from consumed flag (v1-v5) to durable delivery leasing (v6)."""

    columns = _columns(connection, "event")
    if "state" not in columns:
        connection.execute(
            f"ALTER TABLE event ADD COLUMN state TEXT NOT NULL DEFAULT 'queued'"
            f" CHECK (state IN ({_sql_values(EventState)}))"
        )
    if "delivery_id" not in columns:
        connection.execute("ALTER TABLE event ADD COLUMN delivery_id TEXT")
    if "delivery_attempts" not in columns:
        connection.execute(
            "ALTER TABLE event ADD COLUMN delivery_attempts INTEGER NOT NULL DEFAULT 0"
        )
    if "delivered_at" not in columns:
        connection.execute("ALTER TABLE event ADD COLUMN delivered_at TEXT")
    if "delivery_expires" not in columns:
        connection.execute("ALTER TABLE event ADD COLUMN delivery_expires TEXT")
    if "acked_at" not in columns:
        connection.execute("ALTER TABLE event ADD COLUMN acked_at TEXT")

    connection.execute("DROP INDEX IF EXISTS idx_event_inbox")
    if "consumed" in columns:
        connection.execute(
            "UPDATE event SET state = 'acked', acked_at = ts, delivery_attempts = 1 "
            "WHERE consumed = 1"
        )
        connection.execute("ALTER TABLE event DROP COLUMN consumed")

    connection.execute("CREATE INDEX IF NOT EXISTS idx_event_state_id ON event(state, id)")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_event_delivery_id ON event(delivery_id)")


def _migrate_decision_key(connection: sqlite3.Connection) -> None:
    """Add decision deduplication key column for schema v6."""

    columns = _columns(connection, "decision")
    if "key" not in columns:
        connection.execute("ALTER TABLE decision ADD COLUMN key TEXT")
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_decision_key ON decision(key) WHERE key IS NOT NULL"
    )


def _migrate_task_pr_head_sha(connection: sqlite3.Connection) -> None:
    """Add the head SHA a review or rebase assignment is bound to (#27, #41).

    Tasks assigned before the column existed were bound to nothing, so NULL is
    the truthful value for them.
    """

    if "pr_head_sha" not in _columns(connection, "task"):
        connection.execute("ALTER TABLE task ADD COLUMN pr_head_sha TEXT")


def _migrate_task_source_event_id(connection: sqlite3.Connection) -> None:
    """Bind new assignments to one durable source event (#51).

    Historical tasks predate the contract, so NULL is their only truthful
    source. The partial unique index is recreated after v8's canonical rebuild.
    """

    if "source_event_id" not in _columns(connection, "task"):
        connection.execute("ALTER TABLE task ADD COLUMN source_event_id INTEGER")


def _migrate_call_log(connection: sqlite3.Connection) -> None:
    """Add the per-call byte accounting table for schema v10 (#78).

    The table is new rather than altered, so it arrives in its declared shape
    and needs no rebuild. Hub calls before v10 were never measured, so it
    starts empty.
    """

    connection.execute(_canonical_tables()["call_log"])
    connection.execute("CREATE INDEX IF NOT EXISTS idx_call_log_actor ON call_log(actor, tool)")


def _migrate_call_log_workflow_started(connection: sqlite3.Connection) -> None:
    """Index call_log by workflow and start time for reports and retention (#23, v39).

    The index is additive and leaves existing rows untouched.
    """

    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_call_log_workflow_started ON call_log(workflow_id, started)"
    )


def _migrate_declared_model(connection: sqlite3.Connection) -> None:
    """Add the model a runtime reported, beside the one that was resolved (#77).

    Agents that checked in before v11 never had it recorded, and it cannot be
    recovered afterwards, so their rows read `unknown` until they next check in.
    """

    columns = _columns(connection, "agent")
    for name, spec in DECLARED_MODEL_COLUMNS.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE agent ADD COLUMN {name} {spec}")


def _migrate_peer_addresses(connection: sqlite3.Connection) -> None:
    """Add the observed peer addresses for schema v12 (#126).

    Agents that checked in before v12 were never observed, so their rows hold
    NULL until they next check in or heartbeat.
    """

    columns = _columns(connection, "agent")
    for name, spec in PEER_ADDRESS_COLUMNS.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE agent ADD COLUMN {name} {spec}")


def _migrate_gate_reading(connection: sqlite3.Connection) -> None:
    """Add gate facts independently of opt-in call accounting (#105, v13).

    Earlier readings were never stored by the hub, so the table starts empty.
    """
    connection.execute(_canonical_tables()["gate_reading"])
    # v24 (#281): old readings cannot establish a merge commit retroactively.
    if "merged_sha" not in _columns(connection, "gate_reading"):
        connection.execute("ALTER TABLE gate_reading ADD COLUMN merged_sha TEXT")


def _migrate_caller_attribution(connection: sqlite3.Connection) -> None:
    """Record who made each orchestrator and operator call (#128, v14).

    Decisions logged before v14 were never attributed, and the caller cannot be
    recovered afterwards, so their `actor` and `session` stay NULL. The audit
    table is new and starts empty.
    """

    columns = _columns(connection, "decision")
    for name in ("actor", "session"):
        if name not in columns:
            connection.execute(f"ALTER TABLE decision ADD COLUMN {name} TEXT")
    connection.execute(_canonical_tables()["rpc_audit"])


def _migrate_operator_question(connection: sqlite3.Connection) -> None:
    """Add the questions the orchestrator asks the operator (#129, v15).

    No question was held by the hub before v15, so the table starts empty. The
    new `user_answered` event kind widens `event.kind`'s CHECK, which the
    rebuild below brings every migrated `event` table up to.
    """

    connection.execute(_canonical_tables()["operator_question"])


def _migrate_question_resumed_by(connection: sqlite3.Connection) -> None:
    """Add the decision that ended each question's escalation (#132, v16).

    Before v16 nothing ended an escalation on the record, so an answered
    question in a workflow that is no longer escalated is stamped 0: it was
    resumed, by no decision the hub can name, and is never listed again.
    """

    if "resumed_by" in _columns(connection, "operator_question"):
        return
    connection.execute("ALTER TABLE operator_question ADD COLUMN resumed_by INTEGER")
    connection.execute(
        "UPDATE operator_question SET resumed_by = 0 WHERE answered IS NOT NULL"
        " AND workflow_id IN (SELECT id FROM workflow WHERE status != ?)",
        (WorkflowStatus.ESCALATED.value,),
    )


def _migrate_stall_episode(connection: sqlite3.Connection) -> None:
    """Add the stall episodes the sweeper records (#144, v17).

    No stall was assessed before v17, so the table starts empty. The new
    `agent_stalled` event kind widens `event.kind`'s CHECK, which the rebuild
    below brings every migrated `event` table up to.
    """

    connection.execute(_canonical_tables()["stall_episode"])
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_stall_episode_open ON stall_episode(cleared, role, actor)"
    )


def _migrate_operator_notice(connection: sqlite3.Connection) -> None:
    """Add the operator notices table (#1160, v41).

    No notice existed before v41, so the table starts empty.
    """

    connection.execute(_canonical_tables()["operator_notice"])
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_operator_notice_active"
        " ON operator_notice(workflow_id, agent, kind) WHERE cleared IS NULL"
    )


def _rebuild_drifted_tables(path: Path) -> None:
    """Rebuild every table whose shape `ALTER TABLE` could not converge (#59).

    `ADD COLUMN` appends, so a migrated `agent`, `task` or `event` carries its
    columns in arrival order rather than the order `SCHEMA` declares, and a
    column-level `UNIQUE` cannot be added at all. Neither is harmful to run
    against, but both make a table's shape depend on how the database got here,
    which is the one thing the migration tests exist to rule out.

    This is SQLite's supported procedure: rename the old table aside, create the
    declared one in its place, copy, drop the old, then recreate the indexes
    that went with it. Each table is skipped when its shape already matches, so
    the step is safe to re-run, and the whole pass is one transaction.
    """

    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    # The transaction is driven by hand. Python's legacy mode opens one only
    # before DML, and `with connection` issues no BEGIN of its own, so a rename
    # and a CREATE would each commit on their own and a failing copy would roll
    # back only the copy — leaving the canonical table empty, the rows in the
    # scratch table, and a retry seeing the right shape, skipping the table and
    # stamping the version over stranded data.
    connection.isolation_level = None
    try:
        # Both pragmas are no-ops inside a transaction, so they are set first.
        # `foreign_keys` off allows dropping a table that others reference;
        # `legacy_alter_table` keeps RENAME from re-parsing the whole schema
        # while the table those references point at is briefly absent.
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("PRAGMA legacy_alter_table = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("BEGIN IMMEDIATE")
        try:
            if _rebuild_all(connection):
                # Dropping a table drops its indexes with it.
                for statement in _index_statements():
                    connection.execute(statement)
                violations = connection.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise MigrationError(
                        f"rebuilding {', '.join(REBUILT_TABLES)} left "
                        f"{len(violations)} foreign key violation(s)"
                    )
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    finally:
        connection.close()


def _rebuild_all(connection: sqlite3.Connection) -> bool:
    """Rebuild each drifted table in place; True if any table was touched."""

    canonical = _canonical_tables()
    rebuilt = False
    for table in REBUILT_TABLES:
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if row is None:
            continue
        if _normalized_sql(row["sql"]) == _normalized_sql(canonical[table]):
            continue
        _rebuild_table(connection, table, canonical[table])
        rebuilt = True
    return rebuilt


def _rebuild_table(connection: sqlite3.Connection, table: str, create_sql: str) -> None:
    """Copy one table into the shape `SCHEMA` declares.

    The old table is renamed aside and the new one created under the real name,
    rather than the other way round: `ALTER TABLE ... RENAME TO` stores the name
    quoted (`CREATE TABLE "event"`), so a table that arrived by rename would
    still not match a fresh one character for character.
    """

    scratch = f"{table}__rebuilding"
    high_water = _sequence_value(connection, table)
    connection.execute(f"DROP TABLE IF EXISTS {scratch}")
    connection.execute(f"ALTER TABLE {table} RENAME TO {scratch}")
    connection.execute(create_sql)

    # Only columns both shapes agree on; by this point the ALTER steps above
    # have added every column the canonical shape names. Preserve `rowid`
    # explicitly in insertion order (#209): `workflow` and `task` have TEXT
    # primary keys, so their durable run/task order lives in `rowid`, which a
    # plain column copy would renumber. For INTEGER PRIMARY KEY tables
    # `rowid` aliases `id`, so copying it carries the same value.
    shared = _columns(connection, scratch) & _columns(connection, table)
    columns = ", ".join(sorted(shared))
    connection.execute(
        f"INSERT INTO {table} (rowid, {columns})"
        f" SELECT rowid, {columns} FROM {scratch} ORDER BY rowid"
    )
    connection.execute(f"DROP TABLE {scratch}")
    _restore_sequence(connection, table, high_water)


def _sequence_value(connection: sqlite3.Connection, table: str) -> int | None:
    """This table's `AUTOINCREMENT` high-water mark, or None if it has none."""

    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
    ).fetchone()
    if exists is None:
        return None
    row = connection.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)).fetchone()
    return None if row is None else int(row["seq"])


def _restore_sequence(connection: sqlite3.Connection, table: str, high_water: int | None) -> None:
    """Carry an `AUTOINCREMENT` high-water mark across a rebuild.

    Dropping the old table drops its `sqlite_sequence` row, and copying rows
    with explicit ids only re-establishes `max(id)` of what survived. Where the
    highest rows had been deleted, that regresses the mark and the next insert
    reuses an id — which `AUTOINCREMENT` exists precisely to prevent, and which
    would let a checkpoint key like `event:{id}:assign` match a decision made
    for a different event.
    """

    if high_water is None:
        return
    row = connection.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)).fetchone()
    if row is None:
        connection.execute(
            "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, high_water)
        )
    elif int(row["seq"]) < high_water:
        connection.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = ?", (high_water, table))


@contextmanager
def database(path: Path) -> Iterator[sqlite3.Connection]:
    """Yield a transactional connection and always close it after use."""

    connection = connect(path)
    try:
        with connection:
            yield connection
    finally:
        connection.close()
