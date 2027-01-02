-- Schema of a real v40 database, dumped from the code that shipped it.
-- Regenerate with `uv run python dev/dump-schema.py`; edit the schema, not this file.

CREATE TABLE agent (
    name TEXT PRIMARY KEY,
    capabilities_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL CHECK (status IN ('idle', 'busy', 'released', 'lost')),
    context_id TEXT UNIQUE,
    last_seen TEXT NOT NULL,
    worker_instance_id TEXT NOT NULL DEFAULT '',
    last_heartbeat TEXT NOT NULL DEFAULT '',
    last_progress_at TEXT,
    current_task_id TEXT,
    harness TEXT NOT NULL DEFAULT 'unknown',
    harness_version TEXT NOT NULL DEFAULT 'unknown',
    provider TEXT NOT NULL DEFAULT 'unknown',
    model TEXT NOT NULL DEFAULT 'unknown',
    model_source TEXT NOT NULL DEFAULT 'unknown' CHECK (model_source IN ('declared', 'env', 'install', 'unknown')),
    workspace_id TEXT,
    declared_model TEXT DEFAULT 'unknown',
    checkin_remote_addr TEXT,
    last_remote_addr TEXT,
    standing_role TEXT NOT NULL DEFAULT 'worker' CHECK (standing_role IN ('orchestrator', 'implementer', 'reviewer', 'worker')),
    harness_source TEXT NOT NULL DEFAULT 'unknown' CHECK (harness_source IN ('declared', 'env', 'install', 'unknown')),
    effort TEXT NOT NULL DEFAULT 'unknown',
    effort_source TEXT NOT NULL DEFAULT 'unknown' CHECK (effort_source IN ('declared', 'env', 'install', 'unknown')),
    workspace_path TEXT,
    workspace_kind TEXT CHECK (workspace_kind IN ('worktree', 'clone', 'adopted')),
    join_route TEXT CHECK (join_route IN ('bearer', 'grant')),
    start_from TEXT,
    bridge_source_json TEXT,
    replacement_json TEXT,
    FOREIGN KEY (current_task_id) REFERENCES task(id) ON DELETE SET NULL
);

CREATE TABLE agent_closeout_report (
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

CREATE TABLE call_log (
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

CREATE TABLE ci_watch (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id TEXT NOT NULL REFERENCES workflow(id) ON DELETE CASCADE,
    pr_url TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    deadline TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending', 'settled')),
    active INTEGER NOT NULL CHECK (active IN (0, 1)),
    UNIQUE (workflow_id, pr_url)
);

CREATE TABLE closeout_collection (
    workflow_id TEXT PRIMARY KEY REFERENCES workflow(id) ON DELETE CASCADE,
    requested_at TEXT NOT NULL,
    deadline TEXT NOT NULL,
    paused_at TEXT,
    finalized_at TEXT
);

CREATE TABLE closeout_expected (
    workflow_id TEXT NOT NULL REFERENCES workflow(id) ON DELETE CASCADE,
    author TEXT NOT NULL,
    author_kind TEXT NOT NULL CHECK (author_kind IN ('worker', 'orchestrator')),
    context_id TEXT,
    missing_reason TEXT,
    PRIMARY KEY (workflow_id, author)
);

CREATE TABLE decision (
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

CREATE TABLE event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('agent_checked_in', 'agent_replaced', 'task_progress', 'task_completed', 'task_failed', 'task_canceled', 'worker_question', 'lease_expired', 'agent_lost', 'user_answered', 'agent_stalled', 'stall_action', 'host_paused', 'work_submitted', 'workflow_abandoned', 'closeout_report_submitted', 'ci_settled', 'ci_watch_expired', 'orchestrator_action_due', 'agent_released')),
    payload_json TEXT NOT NULL,
    workflow_id TEXT,
    state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'delivered', 'acked', 'recorded')),
    delivery_id TEXT,
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    delivered_at TEXT,
    delivery_expires TEXT,
    acked_at TEXT,
    ts TEXT NOT NULL,
    FOREIGN KEY (workflow_id) REFERENCES workflow(id) ON DELETE CASCADE
);

CREATE TABLE gate_reading (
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

CREATE TABLE grant_session (
    token_hash TEXT PRIMARY KEY,
    grant_id TEXT NOT NULL UNIQUE,
    agent_name TEXT NOT NULL,
    standing_role TEXT NOT NULL CHECK (standing_role IN ('orchestrator', 'implementer', 'reviewer', 'worker')),
    adopt_workspace INTEGER NOT NULL DEFAULT 0 CHECK (adopt_workspace IN (0, 1)),
    start_from TEXT,
    allow_takeover INTEGER NOT NULL DEFAULT 0 CHECK (allow_takeover IN (0, 1)),
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    FOREIGN KEY (grant_id) REFERENCES join_grant(id) ON DELETE CASCADE
);

CREATE TABLE join_grant (
    id TEXT PRIMARY KEY,
    secret_hash TEXT NOT NULL UNIQUE,
    token_kind TEXT NOT NULL CHECK (token_kind IN ('short', 'secure')),
    agent_name TEXT NOT NULL,
    standing_role TEXT NOT NULL CHECK (standing_role IN ('orchestrator', 'implementer', 'reviewer', 'worker')),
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

CREATE TABLE message (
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

CREATE TABLE operation (
    actor TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created TEXT NOT NULL,
    PRIMARY KEY (actor, operation_id)
);

CREATE TABLE operator_question (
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

CREATE TABLE orchestrator_last_call (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    actor TEXT NOT NULL,
    session TEXT NOT NULL,
    kind TEXT NOT NULL,
    ts TEXT NOT NULL
);

CREATE TABLE rpc_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT,
    session TEXT,
    method TEXT NOT NULL,
    outcome TEXT NOT NULL
);

CREATE TABLE stall_episode (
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

CREATE TABLE statement (
    sha256 TEXT PRIMARY KEY,
    bytes BLOB NOT NULL,
    size INTEGER NOT NULL,
    source TEXT NOT NULL,
    created TEXT NOT NULL
);

CREATE TABLE task (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    assignee TEXT,
    role TEXT NOT NULL,
    title TEXT NOT NULL,
    instructions TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('submitted', 'working', 'input-required', 'completed', 'failed', 'canceled')),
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

CREATE TABLE workflow (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL UNIQUE,
    goal TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'active', 'paused', 'done', 'abandoned', 'escalated')),
    policy_json TEXT NOT NULL DEFAULT '{}',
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

CREATE INDEX idx_call_log_actor ON call_log(actor, tool);

CREATE INDEX idx_call_log_workflow_started ON call_log(workflow_id, started);

CREATE UNIQUE INDEX idx_decision_key ON decision(key) WHERE key IS NOT NULL;

CREATE INDEX idx_decision_workflow ON decision(workflow_id);

CREATE INDEX idx_event_delivery_id ON event(delivery_id);

CREATE INDEX idx_event_state_id ON event(state, id);

CREATE INDEX idx_event_workflow ON event(workflow_id);

CREATE INDEX idx_join_grant_active ON join_grant(redeemed_at, revoked_at, expires_at);

CREATE INDEX idx_join_grant_agent ON join_grant(agent_name, created_at);

CREATE INDEX idx_message_context_ts ON message(context_id, ts);

CREATE INDEX idx_message_workflow ON message(workflow_id);

CREATE INDEX idx_stall_episode_open ON stall_episode(cleared, role, actor);

CREATE INDEX idx_task_assignee ON task(assignee);

CREATE UNIQUE INDEX idx_task_source_event_id
    ON task(source_event_id) WHERE source_event_id IS NOT NULL;

CREATE INDEX idx_task_workflow_state ON task(workflow_id, state);

PRAGMA user_version = 40;
