import sqlite3
from pathlib import Path

import agent_hub.database as database_module
import httpx
import pytest
from agent_hub import create_app
from agent_hub.database import (
    SCHEMA_VERSION,
    DatabaseVersionError,
    database,
    initialize_database,
)
from agent_hub.store import DEFAULT_GOAL, ConflictError, HubStore
from agent_hub_common import (
    UNKNOWN,
    AgentProfile,
    AgentStatus,
    EventKind,
    HubSettings,
    MetaKeys,
    ModelSource,
    TaskState,
)
from conftest import BASE_URL, TOKEN
from delivery_support import finish_run


def test_initialization_creates_complete_schema_and_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "state" / "hub.db"

    initialize_database(path)
    initialize_database(path)

    with database(path) as connection:
        tables = {
            row["name"]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()[0]

    assert {"workflow", "agent", "task", "message", "event", "decision", "operation"} <= tables
    assert version == SCHEMA_VERSION
    assert foreign_keys == 1
    assert not path.with_name(f"{path.name}-wal").exists()


def test_failed_fresh_schema_is_rolled_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agent_hub.database as db

    path = tmp_path / "hub.db"
    monkeypatch.setattr(db, "SCHEMA", "CREATE TABLE partial (id INTEGER); INVALID SQL;")
    with pytest.raises(sqlite3.OperationalError):
        initialize_database(path)
    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
        assert (
            connection.execute("SELECT name FROM sqlite_master WHERE name = 'partial'").fetchone()
            is None
        )


def test_initialization_rejects_unknown_schema_version(tmp_path: Path) -> None:
    path = tmp_path / "hub.db"
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 99")

    with pytest.raises(DatabaseVersionError, match="version 99"):
        initialize_database(path)


FIXTURES = Path(__file__).resolve().parent / "fixtures"
SHIPPED_VERSIONS = sorted(
    int(path.stem.removeprefix("schema_v")) for path in FIXTURES.glob("schema_v*.sql")
)


def test_v17_questions_preserve_answers_and_cannot_be_withdrawn(tmp_path: Path) -> None:
    path = tmp_path / "v17.db"
    _legacy_database(path, 17)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO workflow (id, goal, status, created)"
            " VALUES ('wf', 'Goal', 'escalated', 'now')"
        )
        connection.execute(
            "INSERT INTO operator_question (workflow_id, asked, actor, session, question)"
            " VALUES ('wf', 'now', 'alice', 's1', 'Wait?')"
        )
        connection.execute(
            "INSERT INTO operator_question (workflow_id, asked, actor, question, answer,"
            " answered, answered_by, resumed_by)"
            " VALUES ('wf', 'then', 'alice', 'Merge?', 'yes', 'now', 'operator', 42)"
        )
    initialize_database(path)
    initialize_database(path)
    store = HubStore(path)
    assert store.operator_answer(1)["status"] == "unanswered"
    assert store.operator_answer(2)["answer"] == "yes"
    assert store.status_summary()["operator_questions"] == 1
    with pytest.raises(ConflictError, match="only task-wait"):
        store.withdraw_question(1, "Moot", 1, actor="alice", session="s1")
    with database(path) as connection:
        row = connection.execute("SELECT * FROM operator_question WHERE id = 2").fetchone()
        assert row["resumed_by"] == 42 and row["answered_by"] == "operator"
        assert row["withdrawn"] is None and row["waiting_on_task_id"] is None


def _legacy_database(path: Path, version: int) -> None:
    """Recreate a database exactly as the commit that shipped v`version` wrote it.

    The dumps come from `dev/dump-schema.py`, not from memory: a fixture
    that describes history by hand drifts from it silently, which is how a
    missing `idx_event_inbox` let #49's `DROP COLUMN consumed` pass CI and then
    fail on every live hub.
    """

    fixture = FIXTURES / f"schema_v{version}.sql"
    if not fixture.exists():
        raise ValueError(f"no schema dump for legacy version {version}")
    with sqlite3.connect(path) as connection:
        connection.executescript(fixture.read_text())


def _schema_objects(path: Path) -> dict[str, str]:
    """Every named schema object, as raw `sqlite_master` SQL.

    Nothing is normalised away but whitespace. Since #59 a migrated database is
    rebuilt into the shape `SCHEMA` declares, so this compares exactly — which
    is what lets it catch a column inserted in the wrong place, a duplicated
    one, or a lost constraint, none of which an order-insensitive comparison
    can see.
    """

    with database(path) as connection:
        rows = connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    return {row["name"]: " ".join(row["sql"].split()) for row in rows}


def _table_columns(path: Path, table: str) -> dict[str, tuple[str, int, str | None]]:
    with database(path) as connection:
        rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return {row["name"]: (row["type"], row["notnull"], row["dflt_value"]) for row in rows}


def _agent_columns(path: Path) -> dict[str, tuple[str, int, str | None]]:
    return _table_columns(path, "agent")


def test_migration_from_v1_adds_an_unknown_profile(tmp_path: Path) -> None:
    path = tmp_path / "v1_hub.db"
    _legacy_database(path, version=1)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO agent (name, capabilities_json, status, context_id, last_seen) "
            "VALUES ('bob', '[]', 'idle', 'ctx-1', '2026-09-07T00:00:00Z')"
        )

    initialize_database(path)

    with database(path) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
    assert version == SCHEMA_VERSION

    store = HubStore(path)
    agent = store.agent_by_name("bob")
    assert agent is not None
    assert agent.name == "bob"
    assert (agent.harness, agent.provider, agent.model) == (UNKNOWN, UNKNOWN, UNKNOWN)
    assert agent.model_source is ModelSource.UNKNOWN
    assert agent.workspace_id is None

    store.register_worker("bob", AgentProfile(harness="codex"))
    updated = store.agent_by_name("bob")
    assert updated is not None
    assert updated.harness == "codex"


def test_migration_from_v2_carries_the_runtime_over_as_the_harness(tmp_path: Path) -> None:
    path = tmp_path / "v2_hub.db"
    _legacy_database(path, version=2)
    with sqlite3.connect(path) as connection:
        connection.executemany(
            "INSERT INTO agent (name, capabilities_json, status, context_id, last_seen, runtime) "
            "VALUES (?, '[]', 'idle', ?, '2026-09-07T00:00:00Z', ?)",
            [
                ("bob", "ctx-1", "claude-code"),
                ("charlie", "ctx-2", "codex"),
                ("dan", "ctx-3", None),
            ],
        )

    initialize_database(path)
    initialize_database(path)

    assert "runtime" not in _agent_columns(path)
    store = HubStore(path)
    harnesses = {agent.name: agent.harness for agent in store.agents()}
    assert harnesses == {"bob": "claude-code", "charlie": "codex", "dan": UNKNOWN}


def test_migration_from_v2_adds_operation_table(tmp_path: Path) -> None:
    path = tmp_path / "v2_hub.db"
    _legacy_database(path, version=2)

    initialize_database(path)

    with database(path) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        tables = {
            row["name"]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        # Insert into operation table to verify schema
        connection.execute(
            "INSERT INTO operation (actor, operation_id, payload_hash, response_json, created) "
            "VALUES ('bob', 'op-1', 'hash-1', '{\"ok\": true}', '2026-09-07T00:00:00Z')"
        )
        row = connection.execute("SELECT * FROM operation WHERE actor = 'bob'").fetchone()

    assert version == SCHEMA_VERSION
    assert "operation" in tables
    assert row["operation_id"] == "op-1"
    assert row["payload_hash"] == "hash-1"
    assert row["created"] == "2026-09-07T00:00:00Z"


@pytest.mark.parametrize("version", SHIPPED_VERSIONS)
def test_migrating_a_shipped_schema_reproduces_a_fresh_one(tmp_path: Path, version: int) -> None:
    """Both routes to v{SCHEMA_VERSION} must end at the same schema.

    Comparing every object, not a chosen few columns, is what catches a
    migration and the `SCHEMA` constant disagreeing — a table that exists two
    different ways depending on how you got there, including an index the
    migration forgot to rebuild.
    """

    fresh = tmp_path / "fresh.db"
    migrated = tmp_path / f"v{version}.db"
    initialize_database(fresh)
    _legacy_database(migrated, version)

    initialize_database(migrated)

    assert _schema_objects(migrated) == _schema_objects(fresh)
    assert _agent_columns(migrated) == _agent_columns(fresh)
    assert _table_columns(migrated, "task") == _table_columns(fresh, "task")
    assert _table_columns(migrated, "operation") == _table_columns(fresh, "operation")
    assert _table_columns(migrated, "event") == _table_columns(fresh, "event")


def test_every_shipped_version_has_a_schema_dump() -> None:
    """Bumping `SCHEMA_VERSION` includes dumping the version it replaces (#54).

    Without the outgoing dump, the next migration is only ever tested against
    schemas it was not written for.
    """

    assert list(range(1, SCHEMA_VERSION)) == SHIPPED_VERSIONS


def test_migration_from_v6_leaves_existing_tasks_unbound(tmp_path: Path) -> None:
    """#27/#41's `pr_head_sha`: tasks assigned before it was bound to nothing."""

    path = tmp_path / "v6_hub.db"
    fresh = tmp_path / "fresh.db"
    initialize_database(fresh)
    _legacy_database(path, 6)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO workflow (id, goal, status, created)"
            " VALUES ('wf', 'goal', 'active', '2026-09-10T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO task (id, workflow_id, role, title, instructions, state, created, updated)"
            " VALUES ('t1', 'wf', 'reviewer', 'Review', 'Look', 'completed',"
            " '2026-09-10T00:00:00Z', '2026-09-10T00:00:00Z')"
        )

    initialize_database(path)
    initialize_database(path)

    store = HubStore(path)
    old = store.get_task("t1")
    assert old is not None and old.pr_head_sha is None
    store.register_worker("bob")
    head = "ABCDEF0123456789abcdef0123456789abcdef01"
    new = store.assign_task("bob", "reviewer", "Review", "Look again", pr_head_sha=head)
    assert new.pr_head_sha == head.lower()
    assert _table_columns(path, "task") == _table_columns(fresh, "task")
    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_model_source_is_constrained_to_its_enum(tmp_path: Path) -> None:
    path = tmp_path / "hub.db"
    initialize_database(path)

    with pytest.raises(sqlite3.IntegrityError), database(path) as connection:
        connection.execute(
            "INSERT INTO agent (name, status, context_id, last_seen, model_source) "
            "VALUES ('bob', 'idle', 'ctx-1', '2026-09-07T00:00:00Z', 'guessed')"
        )


async def test_migration_from_v3_mainline_preserves_profiles_and_enables_idempotent_join_worker(
    tmp_path: Path,
) -> None:
    path = tmp_path / "v3_mainline.db"
    _legacy_database(path, version=3)

    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO agent ("
            "    name, capabilities_json, status, context_id, last_seen, "
            "    harness, harness_version, provider, model, model_source, workspace_id"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "bob",
                '["python", "fastapi"]',
                "idle",
                "ctx-bob-1",
                "2026-09-10T20:00:00Z",
                "claude-code",
                "1.0.0",
                "anthropic",
                "claude-3-7-sonnet",
                "env",
                "ws-bob-main",
            ),
        )

    # Migrate from v3 through the composed migrations to v5.
    initialize_database(path)

    # 1. Verify version advanced to the current schema.
    with database(path) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        tables = {
            row["name"]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        op_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(operation)").fetchall()
        }

    assert version == SCHEMA_VERSION  # 5
    assert "operation" in tables
    assert {"actor", "operation_id", "payload_hash", "response_json", "created"} <= op_columns

    # 2. Verify profile data survived intact
    store = HubStore(path)
    bob = store.agent_by_name("bob")
    assert bob is not None
    assert bob.name == "bob"
    assert bob.capabilities == ["python", "fastapi"]
    assert bob.status.value == "idle"
    assert bob.harness == "claude-code"
    assert bob.harness_version == "1.0.0"
    assert bob.provider == "anthropic"
    assert bob.model == "claude-3-7-sonnet"
    assert bob.model_source == ModelSource.ENV
    assert bob.workspace_id == "ws-bob-main"
    assert bob.last_heartbeat == "2026-09-10T20:00:00Z"
    assert bob.worker_instance_id == ""

    # 3. Verify an idempotent wire check-in succeeds on the migrated database
    guides_dir = tmp_path / "guides"
    guides_dir.mkdir()
    settings = HubSettings(
        host="127.0.0.1",
        port=8420,
        public_url="http://hub.example:8420",
        state_dir=tmp_path,
        database_path=path,
        token=TOKEN,
        token_file=tmp_path / "token",
        guides_dir=guides_dir,
        default_wait_s=0.2,
        max_wait_s=1.0,
        lost_after_s=60.0,
        sweep_interval_s=3600.0,
    )
    app = create_app(settings)
    op_id = "op-v3-migration-wire-checkin"
    payload = {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "message/send",
        "params": {
            "message": {
                "messageId": "msg-v3-1",
                "role": "user",
                "parts": [{"kind": "text", "text": "READY"}],
                "metadata": {
                    MetaKeys.AGENT: "bob",
                    MetaKeys.CAPABILITIES: ["python", "fastapi"],
                    MetaKeys.HARNESS: "claude-code",
                    MetaKeys.HARNESS_VERSION: "1.0.0",
                    MetaKeys.PROVIDER: "anthropic",
                    MetaKeys.MODEL: "claude-3-7-sonnet",
                    MetaKeys.MODEL_SOURCE: "env",
                    MetaKeys.WORKSPACE_ID: "ws-bob-main",
                    MetaKeys.STANDING_ROLE: "worker",
                    MetaKeys.SCHEMA_VERSION: 1,
                    MetaKeys.OPERATION_ID: op_id,
                    MetaKeys.WORKER_INSTANCE_ID: "worker-v3-migration",
                },
            }
        },
    }

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        resp1 = await client.post("/a2a", json=payload)
        assert resp1.status_code == 200
        res1 = resp1.json()["result"]
        assert res1["kind"] == "message"
        assert res1["metadata"][MetaKeys.AGENT] == "bob"

        # Verify operation record created
        with database(path) as conn:
            op_row = conn.execute(
                "SELECT * FROM operation WHERE actor = 'bob' AND operation_id = ?", (op_id,)
            ).fetchone()
            assert op_row is not None
            assert op_row["operation_id"] == op_id
            assert op_row["created"] != ""

        # Replay identical wire check-in returns cached result
        resp2 = await client.post("/a2a", json=payload)
        assert resp2.status_code == 200
        assert resp2.json()["result"] == res1


def test_migration_from_v5_to_v6_durable_event_delivery(tmp_path: Path) -> None:
    path = tmp_path / "v5_hub.db"
    _legacy_database(path, version=5)

    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO event (kind, payload_json, consumed, ts) VALUES (?, ?, ?, ?)",
            ("agent_checked_in", '{"agent": "bob"}', 1, "2026-09-10T12:00:00Z"),
        )
        connection.execute(
            "INSERT INTO event (kind, payload_json, consumed, ts) VALUES (?, ?, ?, ?)",
            ("task_progress", '{"note": "working"}', 0, "2026-09-10T12:01:00Z"),
        )
        connection.execute(
            "INSERT INTO decision (ts, summary, rationale) VALUES (?, ?, ?)",
            ("2026-09-10T12:00:00Z", "Initial decision", "Setup"),
        )

    initialize_database(path)

    with database(path) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        event_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(event)").fetchall()
        }
        decision_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(decision)").fetchall()
        }
        events = connection.execute("SELECT * FROM event ORDER BY id").fetchall()

    assert version == SCHEMA_VERSION  # 6
    assert "consumed" not in event_columns
    assert {
        "state",
        "delivery_id",
        "delivery_attempts",
        "delivered_at",
        "delivery_expires",
        "acked_at",
    } <= event_columns
    assert "key" in decision_columns

    # Check consumed event was migrated to acked
    assert events[0]["state"] == "acked"
    assert events[0]["acked_at"] == "2026-09-10T12:00:00Z"
    assert events[0]["delivery_attempts"] == 1

    # Check unconsumed event was migrated to queued
    assert events[1]["state"] == "queued"
    assert events[1]["acked_at"] is None
    assert events[1]["delivery_attempts"] == 0

    # Test store can log deduped decision and lease the queued event
    store = HubStore(path)
    d1 = store.log_decision("Step", "Reason", key="chk-1", actor="alice", session=None)
    d2 = store.log_decision("Step", "Reason", key="chk-1", actor="alice", session=None)
    assert d1 == d2

    leased = store.lease_next_event()
    assert leased is not None
    assert leased.id == events[1]["id"]
    assert leased.state.value == "delivered"
    assert leased.delivery_attempts == 1
    assert leased.delivery_id is not None


def _populate(path: Path, version: int) -> None:
    """Write one row into every table the shipped schema at `version` has."""

    with sqlite3.connect(path) as connection:
        if version >= 22:
            connection.execute(
                "INSERT INTO workflow (id, run_id, goal, status, created)"
                " VALUES ('wf', '20260910_abcdef12', 'Ship it', 'active',"
                " '2026-09-10T00:00:00Z')"
            )
        else:
            connection.execute(
                "INSERT INTO workflow (id, goal, status, created)"
                " VALUES ('wf', 'Ship it', 'active', '2026-09-10T00:00:00Z')"
            )
        connection.execute(
            "INSERT INTO agent (name, capabilities_json, status, context_id, last_seen)"
            " VALUES ('bob', '[\"python\"]', 'idle', 'ctx-bob', '2026-09-10T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO task (id, workflow_id, assignee, role, title, instructions, state,"
            " lease_expires, created, updated)"
            " VALUES ('t1', 'wf', 'bob', 'implementer', 'Fix it', 'Please fix it', 'working',"
            " '2026-09-10T01:00:00Z', '2026-09-10T00:00:00Z', '2026-09-10T00:30:00Z')"
        )
        connection.execute(
            "INSERT INTO message (id, task_id, context_id, sender, direction, parts_json, ts)"
            " VALUES (7, 't1', 'ctx-bob', 'bob', 'to_alice', '[]', '2026-09-10T00:20:00Z')"
        )
        connection.execute(
            "INSERT INTO event (id, kind, payload_json, ts)"
            " VALUES (11, 'task_progress', '{\"note\": \"working\"}', '2026-09-10T00:20:00Z')"
        )
        connection.execute(
            "INSERT INTO decision (id, ts, summary, rationale)"
            " VALUES (3, '2026-09-10T00:10:00Z', 'Assigned bob', 'Only worker available')"
        )
        if version >= 4:
            connection.execute(
                "INSERT INTO operation (actor, operation_id, payload_hash, response_json, created)"
                " VALUES ('bob', 'op-1', 'hash-1', '{}', '2026-09-10T00:20:00Z')"
            )


@pytest.mark.parametrize("version", SHIPPED_VERSIONS)
def test_the_rebuild_carries_every_row_across(tmp_path: Path, version: int) -> None:
    """#59 rebuilds four tables; nothing may be dropped on the way through."""

    path = tmp_path / f"v{version}.db"
    _legacy_database(path, version)
    _populate(path, version)

    initialize_database(path)

    store = HubStore(path)
    agent = store.agent_by_name("bob")
    assert agent is not None
    assert agent.capabilities == ["python"]
    assert agent.status is AgentStatus.IDLE
    # #814: a row written before v36 cannot know its bridge's source.
    assert agent.bridge_source is None

    task = store.get_task("t1")
    assert task is not None
    assert (task.workflow_id, task.assignee, task.role) == ("wf", "bob", "implementer")
    assert task.title == "Fix it"
    assert task.state is TaskState.WORKING
    assert task.lease_expires == "2026-09-10T01:00:00Z"

    with database(path) as connection:
        counts = {
            table: connection.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
            for table in ("workflow", "agent", "task", "message", "event", "decision")
        }
        event = connection.execute("SELECT * FROM event WHERE id = 11").fetchone()
        decision = connection.execute("SELECT * FROM decision WHERE id = 3").fetchone()

    assert counts == dict.fromkeys(counts, 1)
    assert event["kind"] == "task_progress"
    assert event["payload_json"] == '{"note": "working"}'
    assert decision["summary"] == "Assigned bob"
    assert decision["key"] is None


@pytest.mark.parametrize("version", SHIPPED_VERSIONS)
def test_autoincrement_keeps_counting_after_the_rebuild(tmp_path: Path, version: int) -> None:
    """Dropping the old table drops its `sqlite_sequence` row with it.

    If the rebuild lost the high-water mark, the next event would reuse an id
    an acked event already holds — and `delivery_id` is scoped by event id.
    """

    path = tmp_path / f"v{version}.db"
    _legacy_database(path, version)
    _populate(path, version)

    initialize_database(path)

    store = HubStore(path)
    appended = store.append_event(EventKind.AGENT_CHECKED_IN, {"agent": "bob"})
    assert appended.id > 11
    logged = store.log_decision(
        "Later", "After the rebuild", key="k-1", actor="alice", session=None
    )
    assert logged > 3


@pytest.mark.parametrize("version", SHIPPED_VERSIONS)
def test_migration_is_idempotent_including_the_rebuild(tmp_path: Path, version: int) -> None:
    path = tmp_path / f"v{version}.db"
    fresh = tmp_path / "fresh.db"
    initialize_database(fresh)
    _legacy_database(path, version)
    _populate(path, version)

    initialize_database(path)
    once = _schema_objects(path)
    initialize_database(path)

    assert _schema_objects(path) == once == _schema_objects(fresh)
    with database(path) as connection:
        assert connection.execute("SELECT COUNT(*) AS n FROM task").fetchone()["n"] == 1
        # A scratch table left behind would mean a rebuild stopped half way.
        leftovers = connection.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE '%__rebuilding'"
        ).fetchall()
        assert leftovers == []


def test_the_rebuild_leaves_foreign_keys_intact(tmp_path: Path) -> None:
    """`agent`, `task` and `message` reference each other across the rebuild."""

    path = tmp_path / "v1.db"
    _legacy_database(path, 1)
    _populate(path, 1)

    initialize_database(path)

    with database(path) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        # The cascade still bites: deleting the workflow takes its task, and
        # the task's message, with it.
        connection.execute("DELETE FROM workflow WHERE id = 'wf'")
        assert connection.execute("SELECT COUNT(*) AS n FROM task").fetchone()["n"] == 0
        assert connection.execute("SELECT COUNT(*) AS n FROM message").fetchone()["n"] == 0


def test_a_failed_rebuild_rolls_back_the_rename_create_and_copy_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rebuild is one transaction, including the DDL.

    Python's legacy mode opens a transaction only before DML, and `with
    connection` issues no BEGIN, so without an explicit one the rename and the
    CREATE commit on their own. A failing copy then rolls back only the copy,
    leaving the canonical table empty and the rows stranded in the scratch
    table — and because the shape is now right, the retry skips the table and
    stamps the version over the loss.
    """

    path = tmp_path / "v1.db"
    fresh = tmp_path / "fresh.db"
    initialize_database(fresh)
    _legacy_database(path, 1)
    _populate(path, 1)

    real_rebuild = database_module._rebuild_table

    def failing_rebuild(connection: sqlite3.Connection, table: str, create_sql: str) -> None:
        real_rebuild(connection, table, create_sql)
        raise sqlite3.OperationalError("simulated copy failure")

    monkeypatch.setattr(database_module, "_rebuild_table", failing_rebuild)
    with pytest.raises(sqlite3.OperationalError, match="simulated copy failure"):
        initialize_database(path)

    # The ALTER steps before the rebuild are idempotent and commit on their own,
    # by design; what must be all-or-nothing is the rebuild. So the drifted
    # tables still hold their appended-order shape, their rows are all there,
    # no scratch table is left behind, and the version still says v1 — under the
    # bug `agent` would instead be canonical, empty, and its row stranded.
    assert _schema_objects(path) != _schema_objects(fresh)
    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        counts = {
            table: connection.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
            for table in ("agent", "task", "event", "decision")
        }
        leftovers = connection.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE '%__rebuilding'"
        ).fetchall()
    assert counts == dict.fromkeys(counts, 1)
    assert leftovers == []

    # And the retry, with nothing stranded, completes the migration.
    monkeypatch.undo()
    initialize_database(path)

    assert _schema_objects(path) == _schema_objects(fresh)
    store = HubStore(path)
    agent = store.agent_by_name("bob")
    assert agent is not None and agent.capabilities == ["python"]


@pytest.mark.parametrize("version", SHIPPED_VERSIONS)
def test_the_rebuild_keeps_the_autoincrement_high_water_mark(tmp_path: Path, version: int) -> None:
    """Deleting the highest rows before migrating must not let ids be reused.

    Dropping the old table drops its `sqlite_sequence` row, and copying rows
    with explicit ids only re-establishes `max(id)` of the survivors. A reused
    event id would let a checkpoint key like `event:{id}:assign` match the
    decision Alice recorded for a different event, and she would skip the
    action she was replaying instead of performing it.
    """

    path = tmp_path / f"v{version}.db"
    _legacy_database(path, version)
    with sqlite3.connect(path) as connection:
        connection.executemany(
            "INSERT INTO event (kind, payload_json, ts) VALUES ('task_progress', '{}', 't')",
            [()] * 100,
        )
        connection.executemany(
            "INSERT INTO decision (ts, summary, rationale) VALUES ('t', 's', 'r')",
            [()] * 100,
        )
        # The tail is gone, so `max(id)` no longer tells the whole story.
        connection.execute("DELETE FROM event WHERE id > 10")
        connection.execute("DELETE FROM decision WHERE id > 10")

    initialize_database(path)

    store = HubStore(path)
    assert store.append_event(EventKind.AGENT_CHECKED_IN, {"agent": "bob"}).id == 101
    assert store.log_decision("After", "the rebuild", key="k-1", actor="alice", session=None) == 101


def test_migration_from_v38_adds_call_log_workflow_started_index_and_preserves_rows(
    tmp_path: Path,
) -> None:
    path = tmp_path / "v38_hub.db"
    _legacy_database(path, 38)
    started = "2026-12-01T00:00:00.000Z"
    finished = "2026-12-01T00:00:01.000Z"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO workflow (id, run_id, goal, status, created)"
            " VALUES ('wf', '20261201_deadbeef', 'goal', 'done', ?)",
            (started,),
        )
        connection.execute(
            "INSERT INTO call_log (boundary, actor, tool, outcome, bytes_in, bytes_out,"
            " workflow_id, started, finished)"
            " VALUES ('a2a', 'bob', 'heartbeat', 'ok', 10, 20, 'wf', ?, ?)",
            (started, finished),
        )

    initialize_database(path)
    initialize_database(path)

    with database(path) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        rows = connection.execute(
            "SELECT boundary, actor, tool, outcome, bytes_in, bytes_out, workflow_id,"
            " started, finished FROM call_log"
        ).fetchall()
        index = connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'index'"
            " AND name = 'idx_call_log_workflow_started'"
        ).fetchone()
        columns = [
            row["name"]
            for row in connection.execute("PRAGMA index_info(idx_call_log_workflow_started)")
        ]
    assert version == SCHEMA_VERSION
    assert [tuple(row) for row in rows] == [
        ("a2a", "bob", "heartbeat", "ok", 10, 20, "wf", started, finished)
    ]
    assert index is not None
    assert columns == ["workflow_id", "started"]


def test_migration_from_v9_adds_an_empty_call_log_and_keeps_existing_rows(
    tmp_path: Path,
) -> None:
    """#78's v10: calls before accounting existed were never measured."""

    path = tmp_path / "v9_hub.db"
    _legacy_database(path, 9)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO workflow (id, goal, status, created)"
            " VALUES ('wf', 'goal', 'active', '2026-09-19T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO decision (ts, summary, rationale) VALUES ('t', 'kept', 'because')"
        )

    initialize_database(path)
    initialize_database(path)

    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("SELECT COUNT(*) FROM call_log").fetchone()[0] == 0
        assert connection.execute("SELECT summary FROM decision").fetchone()[0] == "kept"
        indexes = {row["name"] for row in connection.execute("PRAGMA index_list(call_log)")}
    assert "idx_call_log_actor" in indexes


def test_migration_from_v10_adds_declared_model_and_keeps_existing_agents_readable(
    tmp_path: Path,
) -> None:
    """#77's v11: an agent that checked in before the column has nothing recorded."""

    path = tmp_path / "v10_hub.db"
    _legacy_database(path, 10)
    assert "declared_model" not in _agent_columns(path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO agent (name, status, context_id, last_seen, harness, model,"
            " model_source) VALUES ('bob', 'idle', 'ctx-bob', '2026-09-20T00:00:00Z',"
            " 'claude-code', 'claude-opus-5', 'env')"
        )

    initialize_database(path)
    initialize_database(path)

    # Nullable, defaulting to `unknown`: no NOT NULL on a column old rows lack.
    assert _agent_columns(path)["declared_model"] == ("TEXT", 0, "'unknown'")
    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    store = HubStore(path)
    bob = store.agent_by_name("bob")
    assert bob is not None
    assert (bob.model, bob.model_source, bob.declared_model) == (
        "claude-opus-5",
        ModelSource.ENV,
        UNKNOWN,
    )
    [state] = store.get_state()["agents"]
    assert state["declared_model"] == UNKNOWN
    assert state["model_mismatch"] is False


def test_migration_from_v11_adds_nullable_peer_addresses(tmp_path: Path) -> None:
    """#126's v12: an agent observed before the columns existed has no address."""

    path = tmp_path / "v11_hub.db"
    _legacy_database(path, 11)
    assert "checkin_remote_addr" not in _agent_columns(path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO agent (name, status, context_id, last_seen, worker_instance_id,"
            " declared_model) VALUES ('bob', 'idle', 'ctx-bob', '2026-09-24T00:00:00Z',"
            " 'bob-1', 'claude-opus-5-5')"
        )

    initialize_database(path)
    initialize_database(path)

    columns = _agent_columns(path)
    assert columns["checkin_remote_addr"] == ("TEXT", 0, None)
    assert columns["last_remote_addr"] == ("TEXT", 0, None)
    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    store = HubStore(path)
    bob = store.agent_by_name("bob")
    assert bob is not None
    assert bob.declared_model == "claude-opus-5-5"
    assert (bob.checkin_remote_addr, bob.last_remote_addr) == (None, None)
    [state] = store.get_state()["agents"]
    assert (state["checkin_remote_addr"], state["last_remote_addr"]) == (None, None)

    # The first heartbeat after the upgrade is what fills a legacy row in.
    assert store.heartbeat("bob", "bob-1", None, remote_addr="192.0.2.10")
    bob = store.agent_by_name("bob")
    assert bob is not None
    assert (bob.checkin_remote_addr, bob.last_remote_addr) == (None, "192.0.2.10")


def test_migration_from_v12_adds_gate_readings_and_preserves_workflow(tmp_path: Path) -> None:
    path = tmp_path / "v12.db"
    _legacy_database(path, 12)
    workflow_id = "wf-v12-legacy"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO workflow (id, goal, status, created) VALUES (?, ?, ?, ?)",
            (workflow_id, "Existing v12 run", "active", "2026-09-10T00:00:00Z"),
        )
    with database(path) as connection:
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE name = 'gate_reading'"
            ).fetchone()
            is None
        )

    initialize_database(path)
    initialize_database(path)

    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("SELECT * FROM gate_reading").fetchall() == []
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    store = HubStore(path)
    assert store.get_state()["workflow"]["id"] == workflow_id
    store.record_gate_reading(
        "https://github.com/example/repo/pull/1",
        "a" * 40,
        error_code=-32004,
        elapsed_s=1.5,
    )
    with database(path) as connection:
        [row] = connection.execute("SELECT * FROM gate_reading").fetchall()
    assert row["workflow_id"] == workflow_id


def test_migration_from_v13_attributes_new_decisions_and_adds_an_empty_audit(
    tmp_path: Path,
) -> None:
    """#128's v14: decisions logged before it name no caller, since none was kept."""

    path = tmp_path / "v13.db"
    _legacy_database(path, 13)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO decision (ts, summary, rationale, key)"
            " VALUES ('2026-10-01T00:00:00Z', 'Before', 'v13', 'k-0')"
        )

    initialize_database(path)
    initialize_database(path)

    store = HubStore(path)
    store.log_decision("After", "v14", key="k-1", actor="alice", session="s-1")
    store.record_rpc_audit("alice", "s-1", "log_decision", "ok")
    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        rows = connection.execute("SELECT key, actor, session FROM decision ORDER BY id").fetchall()
        audit = connection.execute("SELECT actor, session, method, outcome FROM rpc_audit")
        assert [tuple(row) for row in audit.fetchall()] == [("alice", "s-1", "log_decision", "ok")]
    assert [tuple(row) for row in rows] == [("k-0", None, None), ("k-1", "alice", "s-1")]
    assert store.log_decision("Again", "dedup", key="k-0", actor="bob", session=None) == 1


def test_migration_from_v14_admits_user_answered_and_holds_questions(tmp_path: Path) -> None:
    """#129's v15: `event.kind` accepts the new kind and existing events keep their ids."""

    path = tmp_path / "v14.db"
    _legacy_database(path, 14)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO workflow (id, goal, status, policy_json, created)"
            " VALUES ('wf-1', 'Goal', 'active', '{}', '2026-10-01T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO event (kind, payload_json, ts)"
            " VALUES ('agent_checked_in', '{}', '2026-10-01T00:00:00Z')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO event (kind, payload_json, ts)"
                " VALUES ('user_answered', '{}', '2026-10-01T00:00:00Z')"
            )

    initialize_database(path)
    initialize_database(path)

    store = HubStore(path)
    question_id = store.ask_user("Merge?", None, actor="alice", session="s-1")
    event = store.append_event(
        EventKind.USER_ANSWERED, {"question_id": question_id, "answer": "yes"}
    )
    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        kinds = connection.execute("SELECT id, kind FROM event ORDER BY id").fetchall()
    assert [tuple(row) for row in kinds] == [(1, "agent_checked_in"), (2, "user_answered")]
    assert event.id == 2
    assert store.get_state()["workflow"]["status"] == "escalated"


def test_migration_from_v15_marks_answered_questions_of_resumed_workflows(
    tmp_path: Path,
) -> None:
    """#132's v16: a question answered before a resume is never listed again."""

    path = tmp_path / "v15.db"
    _legacy_database(path, 15)
    with sqlite3.connect(path) as connection:
        for workflow_id, status in (("wf-1", "active"), ("wf-2", "escalated")):
            connection.execute(
                "INSERT INTO workflow (id, goal, status, policy_json, created)"
                " VALUES (?, 'Goal', ?, '{}', '2026-10-01T00:00:00Z')",
                (workflow_id, status),
            )
        connection.executemany(
            "INSERT INTO operator_question (workflow_id, asked, actor, question, answered)"
            " VALUES (?, '2026-10-01T00:00:00Z', 'alice', 'Q?', ?)",
            [
                ("wf-1", "2026-10-01T00:01:00Z"),
                ("wf-1", None),
                ("wf-2", "2026-10-01T00:01:00Z"),
                ("wf-2", None),
            ],
        )

    initialize_database(path)
    initialize_database(path)

    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        rows = connection.execute("SELECT id, resumed_by FROM operator_question ORDER BY id")
        assert [tuple(row) for row in rows] == [(1, 0), (2, None), (3, None), (4, None)]


def test_migration_from_v16_adds_stall_episodes_and_the_stalled_event_kind(
    tmp_path: Path,
) -> None:
    """#144's v17: existing events survive, and `agent_stalled` becomes valid."""

    path = tmp_path / "v16.db"
    _legacy_database(path, 16)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO workflow (id, goal, status, policy_json, created)"
            " VALUES ('wf', 'Goal', 'active', '{}', '2026-10-01T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO event (kind, payload_json, ts)"
            " VALUES ('task_completed', '{}', '2026-10-01T00:00:00Z')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO event (kind, payload_json, ts)"
                " VALUES ('agent_stalled', '{}', '2026-10-01T00:00:00Z')"
            )

    initialize_database(path)
    initialize_database(path)

    store = HubStore(path)
    event = store.append_event(EventKind.AGENT_STALLED, {"agent": "bob"})
    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        kinds = connection.execute("SELECT id, kind FROM event ORDER BY id").fetchall()
        assert connection.execute("SELECT COUNT(*) FROM stall_episode").fetchone()[0] == 0
    assert [tuple(row) for row in kinds] == [(1, "task_completed"), (2, "agent_stalled")]
    assert event.id == 2
    assert store.stall_episodes() == []


def test_migration_from_v19_adds_an_empty_orchestrator_last_call(tmp_path: Path) -> None:
    """#95's v20: no last call was persisted before, so status starts with none."""

    path = tmp_path / "v19.db"
    _legacy_database(path, 19)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO workflow (id, goal, status, policy_json, created)"
            " VALUES ('wf', 'Goal', 'done', '{}', '2026-10-01T00:00:00Z')"
        )

    initialize_database(path)
    initialize_database(path)

    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("SELECT COUNT(*) FROM orchestrator_last_call").fetchone()[0] == 0
    alice = HubStore(path).status_summary()["orchestrator_activity"]
    assert alice["state"] == "finished" and alice["last_call"] is None
    assert alice["last_call_at"] is None and alice["last_call_restored"] is False


def test_a_null_declared_model_reads_as_unknown(tmp_path: Path) -> None:
    path = tmp_path / "hub.db"
    initialize_database(path)
    with database(path) as connection:
        connection.execute(
            "INSERT INTO agent (name, status, context_id, last_seen, declared_model)"
            " VALUES ('bob', 'idle', 'ctx-bob', '2026-09-20T00:00:00Z', NULL)"
        )

    bob = HubStore(path).agent_by_name("bob")

    assert bob is not None and bob.declared_model == UNKNOWN


def test_call_log_accepts_only_known_boundaries(tmp_path: Path) -> None:
    path = tmp_path / "hub.db"
    initialize_database(path)

    with pytest.raises(sqlite3.IntegrityError), database(path) as connection:
        connection.execute(
            "INSERT INTO call_log (boundary, actor, tool, outcome, bytes_in, bytes_out,"
            " started, finished) VALUES ('smtp', 'bob', 'x', 'ok', 1, 1, 't', 't')"
        )


def test_v18_migration_preserves_delivery_and_admits_host_pause(tmp_path: Path) -> None:
    path = tmp_path / "v18.db"
    _legacy_database(path, 18)
    with database(path) as connection:
        connection.execute(
            "INSERT INTO event (kind, payload_json, ts, state, delivery_id, delivery_attempts,"
            " delivered_at, delivery_expires) VALUES ('agent_lost', '{}', '2026-10-01',"
            " 'delivered', 'delivery-1', 2, '2026-10-01', '2026-10-02')"
        )
        before = dict(connection.execute("SELECT * FROM event").fetchone())
    initialize_database(path)
    initialize_database(path)
    with database(path) as connection:
        after = dict(connection.execute("SELECT * FROM event").fetchone())
        for key in before:
            assert after[key] == before[key]
        # M4 Step 6a (#723): new attribution stays NULL for hub-level legacy rows.
        assert after["workflow_id"] is None
        assert "lease_clock_shift_s" in _table_columns(path, "task")
    store = HubStore(path)
    assert store.append_event(EventKind.HOST_PAUSED, {"grace_s": 180}).id == 2


def test_v18_task_migration_starts_with_zero_pause_offset(tmp_path: Path) -> None:
    path = tmp_path / "v18-tasks.db"
    _legacy_database(path, 18)
    _populate(path, 18)
    with database(path) as connection:
        before = connection.execute("SELECT lease_expires FROM task").fetchone()[0]
    initialize_database(path)
    with database(path) as connection:
        row = connection.execute("SELECT lease_expires, lease_clock_shift_s FROM task").fetchone()
        assert row["lease_expires"] == before
        assert row["lease_clock_shift_s"] == 0


def test_migration_from_v20_adds_standing_role_and_join_profile_sources(tmp_path: Path) -> None:
    """#238's v21: existing agents migrate with standing_role='worker' and unknown join sources."""
    path = tmp_path / "v20.db"
    _legacy_database(path, 20)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO agent (name, status, context_id, last_seen, harness, model, model_source)"
            " VALUES ('bob', 'idle', 'ctx-bob', '2026-10-15T00:00:00Z',"
            " 'claude-code', 'opus', 'env')"
        )

    initialize_database(path)
    initialize_database(path)

    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO agent (name, standing_role, status, context_id, last_seen)"
                " VALUES ('bad', 'manager', 'idle', 'ctx-bad', '2026-10-15T00:00:00Z')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO agent (name, standing_role, status, context_id, last_seen)"
                " VALUES ('bad-rebase', 'rebase', 'idle', 'ctx-rebase', '2026-10-15T00:00:00Z')"
            )
        connection.execute(
            "INSERT INTO agent (name, standing_role, status, context_id, last_seen)"
            " VALUES ('alice', 'orchestrator', 'idle', 'ctx-alice', '2026-10-15T00:00:00Z')"
        )
    store = HubStore(path)
    bob = store.agent_by_name("bob")
    assert bob is not None
    assert bob.standing_role.value == "worker"
    assert bob.harness_source is ModelSource.UNKNOWN
    assert bob.effort == UNKNOWN
    assert bob.effort_source is ModelSource.UNKNOWN
    # A migrated 'worker' accepts both implementer and reviewer assignments.
    store.start_workflow(DEFAULT_GOAL)
    t1 = store.assign_task("bob", "implementer", "Impl", "Do impl")
    store.submit_result(t1.id, "bob", TaskState.COMPLETED, "done")
    t2 = store.assign_task("bob", "reviewer", "Rev", "Do review", pr_head_sha="a" * 40)
    assert t2.role == "reviewer"


def test_migration_from_v21_adds_run_id_statement_and_queued(tmp_path: Path) -> None:
    """#240's v22: a done workflow migrates with a run_id from its created date."""

    import uuid

    path = tmp_path / "v21.db"
    _legacy_database(path, 21)
    hex_id = uuid.uuid4().hex
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO workflow (id, goal, status, policy_json, created)"
            " VALUES (?, 'Old goal', 'done', '{}', '2026-10-02T03:04:05Z')",
            ("wf-done-1",),
        )
        connection.execute(
            "INSERT INTO workflow (id, goal, status, policy_json, created)"
            " VALUES (?, 'Hex goal', 'done', '{}', '2026-10-03T04:05:06Z')",
            (hex_id,),
        )
    initialize_database(path)
    initialize_database(path)
    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        row = connection.execute(
            "SELECT run_id, status FROM workflow WHERE id = ?", ("wf-done-1",)
        ).fetchone()
        assert row is not None
        assert row["run_id"].startswith("20261002_")
        assert len(row["run_id"]) == 8 + 1 + 8
        assert row["status"] == "done"
        hex_row = connection.execute(
            "SELECT run_id FROM workflow WHERE id = ?", (hex_id,)
        ).fetchone()
        assert hex_row is not None
        # Real uuid4 ids use their first 8 hex directly.
        assert hex_row["run_id"] == f"20261003_{hex_id[:8]}"
        assert "statement" in {
            r["name"]
            for r in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        # `queued` is now a valid workflow status.
        connection.execute(
            "INSERT INTO workflow (id, run_id, goal, status, created)"
            " VALUES ('wf-queued', '20261018_deadbeef', 'Queued goal', 'queued',"
            " '2026-10-18T00:00:00Z')"
        )
    store = HubStore(path)
    # A hub whose workflows are all done (plus queued) accepts a new run only
    # via the queue: starting with no statement activates the queued run.
    assert store.get_state()["queue"]
    assert store.start_workflow() != "wf-done-1"
    # After the queued run is done with an empty queue, a fresh statement or
    # goal starts a brand-new run (not just a promoted hand-inserted row).
    finish_run(store, "Done", actor="alice", session=None)
    assert store.get_state()["queue"] == []
    new_id = store.start_workflow("Fresh after migration")
    assert new_id not in ("wf-done-1", hex_id, "wf-queued")
    assert store.get_state()["workflow"]["id"] == new_id
    finish_run(store, "Done", actor="alice", session=None)
    assert store.start_workflow("Another fresh goal") not in (
        "wf-done-1",
        hex_id,
        "wf-queued",
        new_id,
    )


def test_migration_from_v22_admits_work_submitted(tmp_path: Path) -> None:
    """#241's v23: existing DBs accept the `work_submitted` event kind."""

    from agent_hub.store import HubStore

    path = tmp_path / "v22.db"
    # Build a real v22 database from the shipped fixture.
    import sqlite3

    fixture = Path(__file__).resolve().parent / "fixtures" / "schema_v22.sql"
    sql = fixture.read_text(encoding="utf-8")
    with sqlite3.connect(path) as connection:
        connection.executescript(sql)
    initialize_database(path)
    initialize_database(path)
    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        connection.execute(
            "INSERT INTO event (kind, payload_json, state, ts) VALUES (?, ?, 'queued', ?)",
            ("work_submitted", '{"workflow_id":"w1"}', "2026-10-18T00:00:00Z"),
        )
    store = HubStore(path)
    store.append_event(EventKind.WORK_SUBMITTED, {"workflow_id": "w2"})


def test_migration_from_v23_preserves_readings_without_inventing_merge_sha(tmp_path: Path) -> None:
    path = tmp_path / "v23.db"
    _legacy_database(path, 23)
    with database(path) as connection:
        connection.execute(
            "INSERT INTO gate_reading (ts, pr_url, expected_head_sha, pr_state, elapsed_s)"
            " VALUES ('then', 'https://github.com/octo/sandbox/pull/7', ?, 'merged', 1.5)",
            ("a" * 40,),
        )
    initialize_database(path)
    initialize_database(path)
    with database(path) as connection:
        [row] = connection.execute("SELECT * FROM gate_reading").fetchall()
        assert row["pr_state"] == "merged" and row["elapsed_s"] == 1.5
        assert row["merged_sha"] is None
        connection.execute("UPDATE gate_reading SET merged_sha = ?", ("b" * 40,))
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    with database(path) as connection:
        assert connection.execute("SELECT merged_sha FROM gate_reading").fetchone()[0] == "b" * 40


def test_v28_export_completion_migration(tmp_path: Path) -> None:
    path = tmp_path / "db" / "hub.db"
    path.parent.mkdir()
    state = tmp_path / "state"
    _legacy_database(path, 28)
    with database(path) as connection:
        for name in ("index", "partial", "deleted", "no_collection", "active"):
            status = "active" if name == "active" else "done"
            connection.execute(
                "INSERT INTO workflow (id, run_id, goal, status, created)"
                " VALUES (?, ?, 'g', ?, 'now')",
                (name, name, status),
            )
            if name != "no_collection":
                connection.execute(
                    "INSERT INTO closeout_collection"
                    " (workflow_id, requested_at, deadline, finalized_at)"
                    " VALUES (?, 'then', 'later', 'done')",
                    (name,),
                )
    for name, filename in (("index", "index.json"), ("partial", "report-0001.md")):
        directory = state / "runs" / name / "closeout"
        directory.mkdir(parents=True)
        (directory / filename).write_text("data")
    initialize_database(path, state)
    initialize_database(path, state)
    with database(path) as connection:
        markers = {
            r["id"]: r["exported_at"]
            for r in connection.execute("SELECT id, exported_at FROM workflow")
        }
    assert all(markers[name] is not None for name in ("index", "deleted", "no_collection"))
    assert markers["partial"] is None and markers["active"] is None


def _v32_workflow(connection: sqlite3.Connection, wid: str, run_id: str, ts: str) -> None:
    connection.execute(
        "INSERT INTO workflow (id, run_id, goal, status, created)"
        " VALUES (?, ?, 'goal', 'active', ?)",
        (wid, run_id, ts),
    )


def test_migration_v33_backfills_messages_from_tasks_authoritatively(tmp_path: Path) -> None:
    """M4 Step 6a (#723): messages inherit their task's workflow; taskless stay NULL."""

    path = tmp_path / "v32.db"
    _legacy_database(path, 32)
    with sqlite3.connect(path) as connection:
        _v32_workflow(connection, "wf-1", "20260101_11111111", "2026-01-01T00:00:00Z")
        _v32_workflow(connection, "wf-2", "20260102_22222222", "2026-01-01T00:00:00Z")
        connection.execute(
            "INSERT INTO task (id, workflow_id, role, title, instructions, state, created, updated)"
            " VALUES ('t1', 'wf-1', 'implementer', 'T', 'I', 'working',"
            " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO message (task_id, context_id, sender, direction, parts_json, ts)"
            " VALUES ('t1', 'ctx', 'bob', 'to_alice', '[]', '2026-01-01T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO message (task_id, context_id, sender, direction, parts_json, ts)"
            " VALUES (NULL, 'ctx', 'bob', 'to_alice', '[]', '2026-01-01T00:00:00Z')"
        )

    initialize_database(path)
    initialize_database(path)

    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        rows = connection.execute("SELECT task_id, workflow_id FROM message ORDER BY id").fetchall()
        assert rows[0]["workflow_id"] == "wf-1"
        assert rows[1]["workflow_id"] is None
        assert "idx_message_workflow" in {
            r["name"]
            for r in connection.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }


def test_migration_v33_backfills_events_only_from_valid_refs(tmp_path: Path) -> None:
    """Events use one agreeing stored task/question/run reference; conflicts stay NULL."""

    path = tmp_path / "v32.db"
    _legacy_database(path, 32)
    with sqlite3.connect(path) as connection:
        _v32_workflow(connection, "wf-1", "20260101_aaaaaaaa", "2026-01-01T00:00:00Z")
        _v32_workflow(connection, "wf-2", "20260102_bbbbbbbb", "2026-01-02T00:00:00Z")
        connection.execute(
            "INSERT INTO task (id, workflow_id, role, title, instructions, state, created, updated)"
            " VALUES ('t1', 'wf-1', 'implementer', 'T', 'I', 'working',"
            " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO operator_question (workflow_id, asked, actor, question)"
            " VALUES ('wf-2', '2026-01-02T00:00:00Z', 'alice', 'Q?')"
        )
        # qid will be 1
        connection.execute(
            "INSERT INTO event (kind, payload_json, ts) VALUES"
            " ('task_progress', '{\"task_id\": \"t1\"}', '2026-01-01T00:00:00Z'),"
            " ('user_answered', '{\"question_id\": 1}', '2026-01-02T00:00:00Z'),"
            ' (\'work_submitted\', \'{"workflow_id": "wf-2", "run_id": "20260102_bbbbbbbb"}\','
            "  '2026-01-02T00:00:00Z'),"
            ' (\'task_progress\', \'{"task_id": "t1", "question_id": 1}\','
            "  '2026-01-03T00:00:00Z'),"
            " ('agent_checked_in', '{}', '2026-01-04T00:00:00Z'),"
            " ('task_progress', '{\"task_id\": \"missing\"}', '2026-01-05T00:00:00Z')"
        )

    initialize_database(path)

    with database(path) as connection:
        rows = connection.execute("SELECT kind, workflow_id FROM event ORDER BY id").fetchall()
        assert rows[0]["workflow_id"] == "wf-1"
        assert rows[1]["workflow_id"] == "wf-2"
        assert rows[2]["workflow_id"] == "wf-2"
        # Conflicting task (wf-1) vs question (wf-2) stays unscoped.
        assert rows[3]["workflow_id"] is None
        assert rows[4]["workflow_id"] is None
        assert rows[5]["workflow_id"] is None
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM event WHERE kind = 'agent_released'"
            ).fetchone()[0]
            == 0
        )


def test_migration_v33_leaves_legacy_decisions_unscoped(tmp_path: Path) -> None:
    """Old decisions never gain an owner from prose, keys or timestamps."""

    path = tmp_path / "v32.db"
    _legacy_database(path, 32)
    with sqlite3.connect(path) as connection:
        _v32_workflow(connection, "wf-1", "20260101_cccccccc", "2026-01-01T00:00:00Z")
        connection.execute(
            "INSERT INTO decision (ts, summary, rationale, key)"
            " VALUES ('2026-01-01T00:00:00Z', 'event:1:assign did work',"
            " 'for wf-1 at 2026-01-01', 'k-1')"
        )

    initialize_database(path)

    with database(path) as connection:
        row = connection.execute("SELECT workflow_id FROM decision").fetchone()
        assert row["workflow_id"] is None


def test_migration_v33_two_runs_with_equal_timestamps_use_refs_not_time(tmp_path: Path) -> None:
    """Equal/backward timestamps never steer attribution; stored refs do."""

    path = tmp_path / "v32.db"
    _legacy_database(path, 32)
    same_ts = "2026-05-05T05:05:05Z"
    with sqlite3.connect(path) as connection:
        _v32_workflow(connection, "wf-early", "20260505_early111", same_ts)
        _v32_workflow(connection, "wf-late", "20260505_late2222", same_ts)
        connection.execute(
            "INSERT INTO task (id, workflow_id, role, title, instructions, state, created, updated)"
            " VALUES ('t-early', 'wf-early', 'implementer', 'T', 'I', 'working',"
            f" '{same_ts}', '{same_ts}'),"
            " ('t-late', 'wf-late', 'implementer', 'T', 'I', 'working',"
            f" '{same_ts}', '{same_ts}')"
        )
        connection.execute(
            "INSERT INTO message (task_id, context_id, sender, direction, parts_json, ts)"
            f" VALUES ('t-early', 'c', 'a', 'to_alice', '[]', '{same_ts}'),"
            f" ('t-late', 'c', 'a', 'to_alice', '[]', '{same_ts}')"
        )
        connection.execute(
            "INSERT INTO event (kind, payload_json, ts) VALUES"
            f" ('task_progress', '{{\"task_id\": \"t-early\"}}', '{same_ts}'),"
            f" ('task_progress', '{{\"task_id\": \"t-late\"}}', '{same_ts}')"
        )

    initialize_database(path)

    with database(path) as connection:
        messages = connection.execute(
            "SELECT task_id, workflow_id FROM message ORDER BY id"
        ).fetchall()
        assert (messages[0]["task_id"], messages[0]["workflow_id"]) == ("t-early", "wf-early")
        assert (messages[1]["task_id"], messages[1]["workflow_id"]) == ("t-late", "wf-late")
        events = connection.execute("SELECT workflow_id FROM event ORDER BY id").fetchall()
        assert events[0]["workflow_id"] == "wf-early"
        assert events[1]["workflow_id"] == "wf-late"


def test_migration_v39_to_v40_adds_join_grants_and_adopted_workspace(tmp_path: Path) -> None:
    """#809 (v40): migrates v39 cleanly with join_grant, grant_session, join_route, start_from."""

    path = tmp_path / "v39.db"
    _legacy_database(path, 39)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO agent (name, status, context_id, last_seen)"
            " VALUES ('bob', 'idle', 'ctx-bob', '2026-12-24T00:00:00Z')"
        )

    initialize_database(path)
    initialize_database(path)

    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        tables = {
            row["name"]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"join_grant", "grant_session"} <= tables
        agent_row = connection.execute(
            "SELECT join_route, start_from FROM agent WHERE name = 'bob'"
        ).fetchone()
        assert (agent_row["join_route"], agent_row["start_from"]) == (None, None)
        # Widened CHECK admits workspace_kind='adopted' and join_route='grant'.
        connection.execute(
            "UPDATE agent SET workspace_kind = 'adopted', join_route = 'grant',"
            " start_from = 'proto/wip' WHERE name = 'bob'"
        )
        updated = connection.execute(
            "SELECT workspace_kind, join_route, start_from FROM agent WHERE name = 'bob'"
        ).fetchone()
        assert (
            updated["workspace_kind"],
            updated["join_route"],
            updated["start_from"],
        ) == ("adopted", "grant", "proto/wip")
