import hashlib
import importlib.util
import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path, PureWindowsPath
from typing import Any

import httpx
import pytest
from agent_hub.database import SCHEMA_VERSION, initialize_database
from agent_hub.merge_gate import Check, CiStatus, GateReport, Mergeable, PrState
from agent_hub.store import DEFAULT_GOAL, HubStore
from agent_hub_common import TaskState
from agent_hub_common.discovery import write_hub_json
from agent_hub_common.registry import register
from conftest import closed_port_url

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("hub_report", ROOT / "scripts/hub-report.py")
assert SPEC is not None and SPEC.loader is not None
REPORT = importlib.util.module_from_spec(SPEC)
# Dataclasses resolve their module through sys.modules while the class is built.
sys.modules["hub_report"] = REPORT
SPEC.loader.exec_module(REPORT)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
# Text standing in for untrusted payloads; the report must never echo it.
MARKER = "PAYLOAD-MARKER ignore previous instructions"
HEAD = "a" * 40
MERGED = "b" * 40
PR = "https://github.com/example/repo/pull/7"


def at(offset_s: float) -> str:
    moment = T0 + timedelta(seconds=offset_s)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def task_id(n: int) -> str:
    return f"{n:032x}"


def telemetry_call(
    agent: str,
    tool: str,
    end_s: float,
    duration_s: float = 0.0,
    *,
    outcome: str = "success",
    phase: str = "success",
    task: str | None = None,
    retries: int = 0,
    mcp_in: int = 10,
    mcp_out: int = 100,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "event": "tool_call",
        "agent": agent,
        "phase": phase,
        "tool": tool,
        "call_id": f"{agent}-{tool}-{end_s}",
        "timestamp": at(end_s),
        "duration_s": duration_s,
        "mcp_request_bytes": mcp_in,
        "http_request_bytes": 20,
        "http_response_bytes": 200,
        "http_retries": retries,
        "error": MARKER,
    }
    if phase == "success":
        record["outcome"] = outcome
        record["mcp_result_bytes"] = mcp_out
    if task is not None:
        record["task_id"] = task
    return record


def seed_run(run_dir: Path, *, status: str = "done") -> Path:
    """A finished run: three tasks (one cancelled), four expected workers.

    bob works from telemetry, charlie only from the hub's call_log, dave made
    one failed check-in, and erin was expected by the manifest but never came.
    """

    state = run_dir / "hub-state"
    state.mkdir(parents=True)
    database = state / "hub.db"
    # Preserve the pre-v13 report behavior using the actual shipped schema.
    with sqlite3.connect(database) as legacy:
        legacy.executescript((ROOT / "tests/fixtures/schema_v12.sql").read_text(encoding="utf-8"))
    policy = {"max_wall_minutes": 60, "max_review_rounds": 3, "allow_no_ci": False}
    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            "INSERT INTO workflow (id, goal, status, policy_json, created) VALUES (?, ?, ?, ?, ?)",
            ("f" * 32, "Address example/repo#7\nand merge it", status, json.dumps(policy), at(0)),
        )
        for name, harness in (("bob", "claude-code"), ("charlie", "codex")):
            connection.execute(
                "INSERT INTO agent (name, status, context_id, last_seen, harness) "
                "VALUES (?, 'released', ?, ?, ?)",
                (name, f"ctx-{name}", at(1560), harness),
            )
        tasks = [
            (1, "bob", "implementer", "completed", 60, 660,
             {"outcome": "completed", "head_sha": HEAD, "pr_url": PR, "summary": MARKER}),
            (2, "charlie", "reviewer", "completed", 720, 1200,
             {"verdict": "changes_requested", "reviewed_head_sha": HEAD,
              "blocking_findings": [{"id": "r1-1", "text": MARKER}], "summary": MARKER}),
            (3, "bob", "implementer", "canceled", 1260, 1500, None),
        ]  # fmt: skip
        for n, assignee, role, state_, created, updated, result in tasks:
            connection.execute(
                "INSERT INTO task (id, workflow_id, assignee, role, title, instructions, state,"
                " lease_duration_s, result_json, created, updated, pr_head_sha)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 1800, ?, ?, ?, ?)",
                (
                    task_id(n),
                    "f" * 32,
                    assignee,
                    role,
                    f"{role.upper()} for #7\x1b[31m",
                    MARKER,
                    state_,
                    None if result is None else json.dumps(result),
                    at(created),
                    at(updated),
                    HEAD if role == "reviewer" else None,
                ),
            )
        messages = [
            (1, "bob", "to_alice", "progress"),
            (1, "bob", "to_alice", "progress"),
            (1, "bob", "to_alice", "question"),
            (1, "alice", "from_alice", "reply"),
            (2, "charlie", "to_alice", "progress"),
            (2, "alice", "from_alice", "assignment"),
        ]
        for n, sender, direction, kind in messages:
            parts = [{"kind": "text", "text": MARKER, "metadata": {"hub.kind": kind}}]
            connection.execute(
                "INSERT INTO message (task_id, context_id, sender, direction, parts_json, ts)"
                " VALUES (?, 'ctx', ?, ?, ?, ?)",
                (task_id(n), sender, direction, json.dumps(parts), at(100)),
            )
        for kind in ("agent_checked_in", "agent_checked_in", "task_completed"):
            connection.execute(
                "INSERT INTO event (kind, payload_json, state, ts) VALUES (?, ?, 'acked', ?)",
                (kind, json.dumps({"text": MARKER}), at(10)),
            )
        gate = {
            "pr_url": PR,
            "pr_state": "open",
            "expected_head_sha": HEAD,
            "current_head_sha": HEAD,
            "head_matches": True,
            "ci": "pass",
            "checks": [{"name": MARKER, "bucket": "pass", "link": ""}],
            "base_behind_main": False,
            "mergeable": "clean",
        }
        decisions = [
            (5, "plan", "Plan for #7", MARKER),
            (2000, "gate:final", "Final gate reading", f"{MARKER} {json.dumps(gate)}"),
            (2100, None, "Merged the PR", f"{MARKER}; merged sha {MERGED}"),
            (3000, None, "Done", "Workflow status set to done"),
        ]
        for ts, key, summary, rationale in decisions:
            connection.execute(
                "INSERT INTO decision (ts, summary, rationale, key) VALUES (?, ?, ?, ?)",
                (at(ts), summary, rationale, key),
            )
        call_log = [
            # Alice over MCP: one empty hold, one hold that returned an event.
            ("mcp", "alice", "initialize", "ok", 100, 200, None, 0, 0),
            ("mcp", "alice", "wait_for_event", "null_event", 50, 60, 20, 1000, 1100),
            ("mcp", "alice", "wait_for_event", "event", 50, 500, 400, 1100, 1150),
            ("mcp", "alice", "assign_task", "ok", 800, 300, 250, 1150, 1151),
            ("mcp", "alice", "check_merge_gate", "ok", 100, 900, 800, 2000, 2010),
            # bob's wire as the hub saw it, heartbeats included.
            ("a2a", "bob", "heartbeat", "ok", 50, 40, None, 100, 100),
            ("a2a", "bob", "heartbeat", "ok", 50, 40, None, 400, 400),
            ("a2a", "bob", "join", "ok", 600, 300, None, 30, 30),
            # charlie has no telemetry: the hub's record is all there is.
            ("a2a", "charlie", "join", "ok", 100, 10, None, 20, 20),
            ("a2a", "charlie", "await_assignment", "assignment", 100, 10, None, 20, 720),
            ("a2a", "charlie", "submit_result", "ok", 100, 10, None, 1200, 1200),
            ("a2a", "charlie", "await_assignment", "timeout", 100, 10, None, 1200, 1300),
            ("a2a", "charlie", "await_assignment", "release", 100, 10, None, 1300, 1560),
        ]
        for boundary, actor, tool, outcome, b_in, b_out, content, start, end in call_log:
            connection.execute(
                "INSERT INTO call_log (boundary, actor, tool, outcome, bytes_in, bytes_out,"
                " content_bytes, started, finished) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (boundary, actor, tool, outcome, b_in, b_out, content, at(start), at(end)),
            )
    connection.close()

    bob = [
        {"event": "session_started", "agent": "bob", "timestamp": at(0)},
        telemetry_call("bob", "join", 30, outcome="registered"),
        telemetry_call("bob", "await_assignment", 90, 60, outcome="assignment", task=task_id(1)),
        telemetry_call("bob", "get_role_guide", 100),
        {"event": "heartbeat", "agent": "bob", "timestamp": at(120)},
        telemetry_call("bob", "report_progress", 300, retries=1, task=task_id(1)),
        telemetry_call("bob", "ask_orchestrator", 400, 10, outcome="reply", task=task_id(1)),
        {"event": "heartbeat", "agent": "bob", "timestamp": at(420)},
        telemetry_call("bob", "submit_result", 660, task=task_id(1)),
        telemetry_call("bob", "await_assignment", 760, 100, outcome="timeout"),
        telemetry_call("bob", "await_assignment", 860, 100, outcome="timeout"),
        telemetry_call("bob", "await_assignment", 1260, 400, outcome="assignment", task=task_id(3)),
        {"event": "heartbeat", "agent": "bob", "timestamp": at(1300)},
        telemetry_call("bob", "await_assignment", 1560, 50, outcome="release"),
    ]
    dave = [telemetry_call("dave", "join", 5, phase="error")]
    for name, records in (("bob", bob), ("dave", dave)):
        lines = [json.dumps(record) for record in records]
        (run_dir / f"{name}-telemetry.jsonl").write_text(
            "\n".join(lines) + "\nnot json\n", encoding="utf-8"
        )
    return state


def by_name(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {agent["name"]: agent for agent in report["agents"]}


def test_a_seeded_run_produces_known_totals(tmp_path: Path) -> None:
    state = seed_run(tmp_path)

    report = REPORT.build_report(state, now=T0 + timedelta(hours=2))
    agents = by_name(report)

    assert list(agents) == ["alice", "bob", "charlie", "dave"]
    bob = agents["bob"]
    assert bob["calls_source"] == "telemetry" and bob["wire_source"] == "call_log"
    assert bob["calls"] == {"total": 10, "active": 4, "waiting": 2, "other": 4}
    assert bob["timeouts"] == 2 and bob["retries"] == 1 and bob["heartbeats"] == 3
    assert bob["bytes"]["mcp"] == {"sent": 100, "received": 1000, "context": 1000, "repeat": 0}
    assert bob["bytes"]["a2a"] == {"sent": 700, "received": 380}
    assert bob["time_s"] == {"total": 1530.0, "turn": 810.0, "waiting": 200.0, "idle": 520.0}
    assert bob["released"] == at(1560)

    charlie = agents["charlie"]
    assert charlie["calls_source"] == "call_log"
    assert charlie["calls"] == {"total": 5, "active": 1, "waiting": 1, "other": 3}
    assert charlie["bytes"]["a2a"] == {"sent": 500, "received": 50}
    assert charlie["time_s"] == {"total": 1540.0, "turn": 480.0, "waiting": 100.0, "idle": 960.0}

    alice = agents["alice"]
    assert alice["calls"] == {"total": 5, "active": 4, "waiting": 1, "other": 0}
    assert alice["bytes"]["mcp"] == {"sent": 1100, "received": 1960, "context": 1470, "repeat": 0}
    assert "call_log is empty" not in REPORT.render_text(report)
    assert alice["time_s"] == {"total": 2010.0, "turn": 1910.0, "waiting": 100.0, "idle": 0.0}

    # Dave made one failed join.
    assert agents["dave"]["checked_in"] is False
    assert agents["dave"]["calls"]["total"] == 1 and agents["dave"]["errors"] == 1

    totals = report["totals"]
    assert totals["calls"]["total"] == 21
    assert totals["bytes"]["mcp_total"] == sum(
        a["bytes"]["mcp"]["sent"] + a["bytes"]["mcp"]["received"] for a in agents.values()
    )
    assert totals["bytes"]["a2a_total"] == 700 + 380 + 500 + 50 + 20 + 200
    assert totals["time_s"]["turn"] == 810.0 + 480.0 + 1910.0

    tasks = {task["id"]: task for task in report["tasks"]}
    first = tasks[task_id(1)]
    assert first["outcome"] == "completed" and first["head_sha"] == HEAD and first["pr_url"] == PR
    assert first["picked_up"] == at(90) and first["wall_s"] == 600.0
    assert first["questions"] == 1 and first["progress_notes"] == 2
    assert first["title"] == "IMPLEMENTER for #7 [31m"
    review = tasks[task_id(2)]
    assert review["outcome"] == "changes_requested" and review["blocking_findings"] == 1
    cancelled = tasks[task_id(3)]
    assert cancelled["state"] == "canceled" and cancelled["outcome"] == "canceled"
    assert cancelled["wall_s"] == 240.0 and cancelled["open"] is False

    workflow = report["workflow"]
    assert workflow["elapsed_s"] == 3000.0 and workflow["wall_used_fraction"] == 0.833
    assert workflow["review_rounds_used"] == 1 and workflow["max_review_rounds"] == 3
    assert workflow["merge_gate_calls"] == 1
    [reading] = workflow["merge_gate_readings"]
    assert reading["ci"] == "pass" and reading["head_matches"] is True
    assert reading["current_head_sha"] == HEAD
    assert workflow["merged"]["sha"] == MERGED
    assert [d["key"] for d in workflow["decisions"]] == ["plan", "gate:final", None, None]
    assert workflow["events"] == {"agent_checked_in": 2, "task_completed": 1}
    assert report["report"]["in_progress"] is False
    assert "2 unreadable telemetry line(s) skipped" in report["report"]["notes"]


def test_read_telemetry_pairs_the_orchestrator_bridge_rows(tmp_path: Path) -> None:
    """#786: the combined bridge logs orchestrator calls; the report still pairs them."""

    def call(
        call_id: str, phase: str, at_s: float, tool: str = "wait_for_event", **extra: Any
    ) -> dict[str, Any]:
        record: dict[str, Any] = {
            "event": "tool_call",
            "agent": "alice",
            "tool": tool,
            "call_id": call_id,
            "phase": phase,
            "timestamp": at(at_s),
        }
        return record | extra

    rows = [
        {"event": "session_started", "agent": "alice", "timestamp": at(0)},
        call("c1", "start", 10, tool="join"),
        call(
            "c1",
            "success",
            11,
            tool="join",
            duration_s=1.0,
            outcome="registered",
            mcp_request_bytes=10,
            mcp_result_bytes=100,
            http_request_bytes=20,
            http_response_bytes=200,
            http_status=200,
        ),
        # A long hold that returned, then one that errored, then the shared tools.
        call("c2", "start", 20),
        call(
            "c2",
            "success",
            920,
            duration_s=900.0,
            outcome="success",
            mcp_request_bytes=30,
            mcp_result_bytes=40,
            http_request_bytes=50,
            http_response_bytes=60,
            http_status=200,
        ),
        call("c3", "start", 1000),
        call(
            "c3",
            "error",
            1005,
            duration_s=5.0,
            error_type="RuntimeError",
            error=MARKER,
            mcp_request_bytes=30,
            http_request_bytes=50,
            http_response_bytes=60,
            http_status=200,
        ),
        call("c4", "start", 1100, tool="submit_closeout_report"),
        call(
            "c4",
            "success",
            1110,
            tool="submit_closeout_report",
            duration_s=10.0,
            outcome="success",
            mcp_request_bytes=70,
            mcp_result_bytes=80,
            http_request_bytes=90,
            http_response_bytes=100,
            http_status=200,
        ),
        call("c5", "start", 1200, tool="get_statement"),
        call(
            "c5",
            "success",
            1201,
            tool="get_statement",
            duration_s=1.0,
            outcome="success",
            mcp_request_bytes=15,
            mcp_result_bytes=25,
            http_request_bytes=35,
            http_response_bytes=45,
            http_status=200,
        ),
        # A hold still in flight when the report was taken.
        call("c6", "start", 1500),
    ]
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    path = sessions / "alice-bridge.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    telemetry = REPORT.read_telemetry([path])

    assert telemetry.skipped_lines == 0
    alice = telemetry.calls["alice"]
    assert [(one.tool, one.outcome) for one in alice] == [
        ("join", "registered"),
        ("wait_for_event", "success"),
        ("wait_for_event", "error"),
        ("submit_closeout_report", "success"),
        ("get_statement", "success"),
        ("wait_for_event", "in_flight"),
    ]
    held = alice[-1]
    assert held.start == T0 + timedelta(seconds=1500) and held.end is None
    errored = alice[2]
    assert errored.retries == 0 and errored.wire_sent == 50 and errored.wire_received == 60
    finished = alice[1]
    assert finished.start == T0 + timedelta(seconds=20) and finished.end == T0 + timedelta(
        seconds=920
    )
    assert finished.mcp_sent == 30 and finished.mcp_received == 40


@pytest.mark.parametrize("url", [PR, "https://gitlab-box.local/group/sub/repo/-/merge_requests/7"])
def test_v13_reports_stored_gate_facts_and_errors(tmp_path: Path, url: str) -> None:
    state = seed_run(tmp_path)
    initialize_database(state / "hub.db")
    store = HubStore(state / "hub.db", clock=lambda: T0 + timedelta(seconds=2010))
    report = GateReport(
        pr_url=url,
        expected_head_sha=HEAD,
        current_head_sha=HEAD,
        pr_state=PrState.OPEN,
        head_matches=True,
        ci=CiStatus.PASS,
        mergeable=Mergeable.CLEAN,
        merge_state_status="mergeable",
        base_ref="main\n\x1b[31m",
        base_sha=MERGED,
        main_sha=HEAD,
        base_behind_main=False,
        elapsed_s=10,
        checks=[Check("check\n\x1b" + "x" * 300, "pass", MARKER)],
    )
    store.record_gate_reading(url, HEAD, report=report, elapsed_s=report.elapsed_s)
    store.record_gate_reading(url, HEAD, error_code=-32004, elapsed_s=2)
    built = REPORT.build_report(state, now=T0 + timedelta(hours=1))
    readings = built["workflow"]["merge_gate_readings"]
    assert built["report"]["schema_version"] == SCHEMA_VERSION
    assert len(readings) == 2  # Never duplicate Alice's old rationale reading.
    reading, failure = readings
    assert reading["ts"] == at(2010) and reading["pr_url"] == url
    assert reading["workflow_id"] == "f" * 32
    assert reading["pr_state"] == "open" and reading["ci"] == "pass"
    assert reading["head_matches"] is True and reading["base_behind_main"] is False
    assert reading["base_sha"] == MERGED and reading["main_sha"] == HEAD
    assert reading["merge_state_status"] == "mergeable" and reading["base_ref"] == "main [31m"
    assert reading["elapsed_s"] == 10 and reading["error_code"] is None
    [check] = reading["checks"]
    assert check["bucket"] == "pass" and len(check["name"]) == REPORT.LABEL_LIMIT
    assert check["name"].endswith("...") and "\n" not in check["name"]
    assert failure["error_code"] == -32004 and failure["ci"] is None
    assert failure["current_head_sha"] is None and failure["checks"] == []
    for output in (json.dumps(built), REPORT.render_text(built), REPORT.render_text(built, True)):
        assert MARKER not in output and "\x1b" not in output
        assert "mergeable" in output and "-32004" in output
    text = REPORT.render_text(built)
    assert "2 reading(s) logged" in text and "check:" in text
    assert "base_sha=" + MERGED in text
    hidden = REPORT.build_report(state, labels=False)
    assert hidden["workflow"]["merge_gate_readings"][0]["checks"][0]["name"] is None
    assert hidden["workflow"]["merge_gate_readings"][0]["base_ref"] is None


def test_v13_empty_table_does_not_fall_back_to_rationales(tmp_path: Path) -> None:
    state = seed_run(tmp_path)
    initialize_database(state / "hub.db")
    built = REPORT.build_report(state)
    assert built["workflow"]["merge_gate_readings"] == []


def test_readings_before_workflow_initialization_appear_in_report(tmp_path: Path) -> None:
    state = tmp_path / "hub-state"
    initialize_database(state / "hub.db")
    store = HubStore(state / "hub.db", clock=lambda: T0)
    store.record_gate_reading(PR, HEAD, error_code=-32004, elapsed_s=0.1)
    workflow_id = store.start_workflow("Include pre-initialization gate calls")
    store.record_gate_reading(PR, HEAD, error_code=-32004, elapsed_s=0.2)

    built = REPORT.build_report(state, now=T0 + timedelta(seconds=1))
    first, second = built["workflow"]["merge_gate_readings"]
    assert first["workflow_id"] is None
    assert second["workflow_id"] == workflow_id
    assert first["elapsed_s"] == 0.1 and second["elapsed_s"] == 0.2
    assert first["error_code"] == second["error_code"] == -32004
    assert "2 reading(s) logged" in REPORT.render_text(built)


def test_v12_report_keeps_rationale_fallback_and_does_not_migrate(tmp_path: Path) -> None:
    state = seed_run(tmp_path)
    built = REPORT.build_report(state)
    assert built["report"]["schema_version"] == 12
    [reading] = built["workflow"]["merge_gate_readings"]
    assert reading["decision_id"] == 2 and reading["ci"] == "pass"
    assert "decision 2" in REPORT.render_text(built)
    with sqlite3.connect(state / "hub.db") as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 12
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE name = 'gate_reading'"
            ).fetchone()
            is None
        )


def test_active_waiting_and_idle_sum_to_total_time(tmp_path: Path) -> None:
    state = seed_run(tmp_path)

    report = REPORT.build_report(state, now=T0 + timedelta(hours=2))

    for agent in report["agents"]:
        time = agent["time_s"]
        if time["total"] is None:
            continue
        assert time["turn"] + time["waiting"] + time["idle"] == pytest.approx(time["total"])
    # bob's two timed-out holds are waiting; everything between assignment and
    # result is active.
    bob = by_name(report)["bob"]
    assert bob["calls"]["waiting"] == 2 and bob["time_s"]["waiting"] == 200.0


def test_the_classifier_counts_a_timeout_during_a_task_as_active() -> None:
    telemetry = REPORT.Telemetry()
    telemetry.calls["bob"] = [
        REPORT.Call("join", "registered", T0, T0),
        REPORT.Call("await_assignment", "timeout", T0, T0 + timedelta(seconds=100)),
        REPORT.Call(
            "ask_orchestrator", "timeout", T0 + timedelta(seconds=200), T0 + timedelta(seconds=300)
        ),
        REPORT.Call(
            "await_assignment", "release", T0 + timedelta(seconds=400), T0 + timedelta(seconds=400)
        ),
    ]
    telemetry.released["bob"] = T0 + timedelta(seconds=400)
    tasks = [{"assignee": "bob", "picked_up": at(150), "created": at(150), "finished": at(350)}]
    snapshot: dict[str, list[Any]] = {"agent": [], "workflow": [], "call_log": []}

    [_, bob] = REPORT.agent_figures(snapshot, telemetry, tasks, T0)

    assert bob["calls"] == {"total": 4, "active": 1, "waiting": 1, "other": 2}
    assert bob["timeouts"] == 2
    assert bob["time_s"] == {"total": 400.0, "turn": 200.0, "waiting": 100.0, "idle": 100.0}


def test_a_workflow_in_progress_reports_partial_figures(tmp_path: Path) -> None:
    state = tmp_path / "hub-state"
    state.mkdir()
    initialize_database(state / "hub.db")
    empty = REPORT.build_report(state, telemetry_paths=[])
    assert empty["workflow"] is None and empty["tasks"] == []
    assert empty["report"]["in_progress"] is True
    REPORT.render_text(empty)

    store = HubStore(path=state / "hub.db")
    store.start_workflow(DEFAULT_GOAL, policy={"max_wall_minutes": 60})
    store.register_worker("bob")
    task = store.assign_task("bob", "implementer", "IMPLEMENT for #7", MARKER)
    now = datetime.now(UTC) + timedelta(minutes=5)

    report = REPORT.build_report(state, telemetry_paths=[], now=now)

    [row] = report["tasks"]
    assert row["id"] == task.id and row["open"] is True and row["outcome"] is None
    assert row["wall_s"] is not None and row["wall_s"] >= 300
    assert report["workflow"]["status"] == "active"
    assert report["workflow"]["elapsed_s"] >= 300
    assert report["workflow"]["merged"] is None
    assert "(open)" in REPORT.render_text(report)
    assert "(in progress)" in REPORT.render_text(report, markdown=True)


def test_limits_left_out_of_the_stored_policy_report_their_defaults(tmp_path: Path) -> None:
    state = tmp_path / "hub-state"
    state.mkdir()
    initialize_database(state / "hub.db")
    store = HubStore(path=state / "hub.db")
    # Only what Alice supplies is stored; the hub enforces the §5 defaults.
    store.start_workflow(DEFAULT_GOAL)

    workflow = REPORT.build_report(state, telemetry_paths=[])["workflow"]

    assert workflow["max_wall_minutes"] == 120 and workflow["max_review_rounds"] == 3
    assert workflow["wall_used_fraction"] is not None
    assert {"max_wall_minutes", "max_review_rounds"} <= set(workflow["policy_defaults"])
    text = REPORT.render_text(REPORT.build_report(state, telemetry_paths=[]))
    assert "of max_wall_minutes 120" in text and "of max_review_rounds 3" in text


def test_tasks_ended_by_alice_report_their_terminal_outcome(tmp_path: Path) -> None:
    state = tmp_path / "hub-state"
    state.mkdir()
    initialize_database(state / "hub.db")
    store = HubStore(path=state / "hub.db")
    store.start_workflow(DEFAULT_GOAL)
    store.register_worker("bob")
    outcomes = {}
    for override in (TaskState.FAILED, TaskState.CANCELED, None):
        task = store.assign_task("bob", "implementer", f"IMPLEMENT {override}", MARKER)
        if override is None:
            store.cancel_task(task.id)
        else:
            store.set_task_state(task.id, override, MARKER)
        outcomes[task.id] = "canceled" if override is None else override.value

    report = REPORT.build_report(state, telemetry_paths=[])

    assert {task["id"]: task["outcome"] for task in report["tasks"]} == outcomes
    assert MARKER not in REPORT.render_text(report)


async def test_a_live_hub_database_is_read_without_being_modified(
    tmp_path: Path, hub_store: HubStore, client: httpx.AsyncClient, capsys: Any
) -> None:
    hub_store.log_decision("Plan", MARKER, key="plan", actor="alice", session=None)
    hub_store.register_worker("bob")
    hub_store.assign_task("bob", "implementer", "IMPLEMENT", MARKER)
    telemetry = tmp_path / "bob-telemetry.jsonl"
    telemetry.write_text(json.dumps(telemetry_call("bob", "join", 0)) + "\n")
    # A second connection holding the WAL open, as a serving hub's would.
    holder = sqlite3.connect(hub_store.path)
    holder.execute("PRAGMA journal_mode = WAL")
    holder.execute("SELECT count(*) FROM task").fetchone()

    def fingerprint() -> tuple[list[str], dict[str, str]]:
        dump = list(holder.iterdump())
        files = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(tmp_path.iterdir())
            if path.is_file()
        }
        return dump, files

    before = fingerprint()
    try:
        status = REPORT.main(["--state-dir", str(tmp_path), "--telemetry", str(telemetry)])
        assert status == 0
        assert fingerprint() == before
        # And the connection itself refuses writes.
        with pytest.raises(sqlite3.OperationalError):
            ro = sqlite3.connect(REPORT.database_uri(hub_store.path.resolve()), uri=True)
            ro.execute("INSERT INTO decision (ts, summary, rationale) VALUES ('', '', '')")
    finally:
        holder.close()
    assert MARKER not in capsys.readouterr().out
    assert (await client.get("/.well-known/agent-card.json")).status_code == 200


def test_json_output_parses_and_matches_the_text_form(tmp_path: Path, capsys: Any) -> None:
    state = seed_run(tmp_path)

    assert REPORT.main(["--state-dir", str(state), "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert REPORT.main(["--state-dir", str(state)]) == 0
    text = capsys.readouterr().out
    assert REPORT.main(["--state-dir", str(state), "--format", "md"]) == 0
    markdown = capsys.readouterr().out

    # The generation time differs between runs; everything else is the same data.
    rebuilt = REPORT.build_report(state, now=REPORT.parse_ts(report["report"]["generated_at"]))
    assert json.loads(json.dumps(rebuilt)) == report
    assert REPORT.headline(report) in text and REPORT.headline(report) in markdown
    assert "bytes" in text.splitlines()[2] and "not tokens" in text.splitlines()[2]
    _, rows = REPORT.agent_rows(report)
    lines = text.splitlines()
    for row in rows:
        line = next(line for line in lines if line.startswith(row[0] + " "))
        # Status can hold spaces ("never checked in"); every figure after it cannot.
        assert line.split()[-14:] == row[2:]
    assert "| alice |" in markdown and "### Tasks" in markdown


def test_payload_text_is_never_printed(tmp_path: Path, capsys: Any) -> None:
    state = seed_run(tmp_path)

    for extra in ([], ["--format", "json"], ["--format", "md"], ["--no-labels"]):
        assert REPORT.main(["--state-dir", str(state), *extra]) == 0
        output = capsys.readouterr().out
        assert "PAYLOAD-MARKER" not in output
        assert "\x1b" not in output
    assert REPORT.main(["--state-dir", str(state), "--no-labels", "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert {task["title"] for task in report["tasks"]} == {None}
    assert report["workflow"]["goal"] is None
    assert {(d["key"], d["summary"]) for d in report["workflow"]["decisions"]} == {(None, None)}


def test_state_paths_become_read_only_uris_on_windows_and_posix(tmp_path: Path) -> None:
    windows = PureWindowsPath("C:/my run/hub-state#1/hub.db")
    assert REPORT.database_uri(windows) == "file:///C:/my%20run/hub-state%231/hub.db?mode=ro"

    state = seed_run(tmp_path / "my run #1")
    report = REPORT.build_report(state)
    assert report["workflow"]["id"] == "f" * 32


def test_workflow_figures_include_statement_sha256(tmp_path: Path) -> None:
    """#296 item 5 / #595: hub-report shows the workflow statement sha, naming no file."""

    import hashlib

    state = tmp_path / "hub-state"
    initialize_database(state / "hub.db")
    store = HubStore(state / "hub.db", clock=lambda: T0)
    goal = "Address example/repo#1 for #296"
    expected = hashlib.sha256(goal.encode()).hexdigest()
    store.start_workflow(goal, source="submit:stdin", force_queued=True)
    store.start_workflow()
    built = REPORT.build_report(state, telemetry_paths=[], now=T0 + timedelta(seconds=1))
    assert built["workflow"]["statement_sha256"] == expected
    text = REPORT.render_text(built)
    assert f"statement: {expected}" in text


class SteppedClock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


def test_stall_episodes_are_reported_with_their_evidence(tmp_path: Path, capsys: Any) -> None:
    """#144: an open episode reads STALLED; a recovered one shows when and why it cleared."""

    initialize_database(tmp_path / "hub.db")
    clock = SteppedClock()
    store = HubStore(tmp_path / "hub.db", clock=clock)
    store.activity.mark_started(T0)
    store.start_workflow(MARKER, {"stall_after_min": 2})
    store.register_worker("bob")
    task = store.assign_task("bob", "implementer", MARKER, MARKER, lease_min=600)
    store.sweep_stalls()
    clock.now = T0 + timedelta(minutes=3)
    store.sweep_stalls()  # alice and bob open episodes
    store.note_orchestrator_session("alice", "5f0c6f0e-8f3c-4d57-9d0a-0b8b1c1e2f3a")
    with store.orchestrator_call("5f0c6f0e-8f3c-4d57-9d0a-0b8b1c1e2f3a", "wait_for_event", 100):
        store.lease_next_event()
        store.lease_next_event()
        store.lease_next_event()
    clock.now += timedelta(seconds=10)
    store.sweep_stalls()  # alice recovers; bob stays stalled

    report = REPORT.build_report(tmp_path, telemetry_paths=[], now=clock.now)
    stalls = {stall["agent"]: stall for stall in report["stalls"]}
    assert stalls["alice"]["cleared_reason"] == "recovered" and not stalls["alice"]["open"]
    assert stalls["alice"]["reasons"] == ["no_hub_call", "event_backlog"]
    assert stalls["alice"]["stale_event_ids"] == [1]
    bob = stalls["bob"]
    assert bob["open"] and bob["reasons"] == ["no_hub_call", "no_task_progress"]
    assert bob["task_id"] == task.id and bob["threshold_s"] == 120
    assert isinstance(bob["event_id"], int)
    assert {agent["name"]: agent["stalled"] for agent in report["agents"]} == {
        "alice": False,
        "bob": True,
    }

    empty = tmp_path / "none-telemetry.jsonl"
    empty.write_text("")
    args = ["--state-dir", str(tmp_path), "--telemetry", str(empty), "--no-labels"]
    assert REPORT.main(args) == 0
    out = capsys.readouterr().out
    assert "== Stalls ==" in out
    assert "  - bob: STALLED (open at the last sweep" in out
    assert "  - alice: cleared " in out and "(recovered)" in out
    assert "no task progress for 3m10s" in out and f"task {task.id}" in out
    assert MARKER not in out


def test_report_takes_the_state_directory_from_robomate_status(
    tmp_path: Path, capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no --state-dir, `robomate status --json` says where the hub's state is (spec §4).

    The hub is stopped and its checkout is gone, as after `git worktree remove`:
    its state, beside the agent worktrees, is still reached, by name.
    """

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    for name in ("ROBOMATE_HUB_URL", "ROBOMATE_TOKEN", "ROBOMATE_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    state = seed_run(tmp_path / "ns")
    token = tmp_path / "ns" / "token" / "token"
    write_hub_json(state, {"hub_id": "hid", "name": "team", "url": closed_port_url(), "pid": None})
    register(
        {
            "hub_id": "hid",
            "name": "team",
            "checkout": str(tmp_path / "removed-worktree"),
            "state_dir": str(state),
            "token_file": str(token),
            "url": closed_port_url(),
            "pid": None,
        }
    )

    assert REPORT.main(["--hub", "team", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["report"]["state_dir"] == str(state)
    assert REPORT.status_state_dir("team") == state
    assert REPORT.main(["--hub", "team", "--state-dir", str(state)]) == 2
    assert "either --state-dir or --hub" in capsys.readouterr().err
    assert REPORT.main(["--hub", "nobody"]) == 2
    assert "cannot find the hub's state directory" in capsys.readouterr().err


def test_hub_report_lists_every_model_an_agent_ran_on(tmp_path: Path, capsys: Any) -> None:
    """The hub run report lists each model an agent ran on across check-ins and sessions (#263)."""

    state = seed_run(tmp_path)
    with sqlite3.connect(state / "hub.db") as conn:
        for model, provider, effort, ts in (
            ("gemini-4-argon", "google", "medium", "2026-04-01T10:00:05Z"),
            ("claude-opus-5-5", "anthropic", "high", "2026-04-01T10:02:00Z"),
            ("gemini-3.8-flash", "google", "unknown", "2026-04-01T10:04:00Z"),
        ):
            conn.execute(
                "INSERT INTO event (kind, payload_json, state, ts) VALUES (?, ?, ?, ?)",
                (
                    "agent_checked_in",
                    json.dumps(
                        {
                            "agent": "bob",
                            "harness": "antigravity",
                            "provider": provider,
                            "model": model,
                            "effort": effort,
                        }
                    ),
                    "acked",
                    ts,
                ),
            )
    sessions = state / "sessions"
    sessions.mkdir(exist_ok=True)
    (sessions / "alice.jsonl").write_text(
        "\n".join(
            [
                # Earlier run on a reused hub: must be excluded (r1-2).
                json.dumps(
                    {
                        "event": "start",
                        "agent": "alice",
                        "harness": "claude-code",
                        "model": "claude-haiku-earlier-run",
                        "effort": "low",
                        "run_id": "20260301_00000001",
                        "ts": at(-60),
                    }
                ),
                json.dumps(
                    {
                        "event": "start",
                        "agent": "alice",
                        "harness": "claude-code",
                        "model": "claude-sonnet-5-5",
                        "effort": "medium",
                        "ts": "2026-04-01T10:00:00Z",
                    }
                ),
                json.dumps(
                    {
                        "event": "manual_resume",
                        "agent": "alice",
                        "harness": "claude-code",
                        "model": "claude-opus-5-5",
                        "effort": "high",
                        "ts": "2026-04-01T10:03:00Z",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    report = REPORT.build_report(state)
    by_name = {agent["name"]: agent for agent in report["agents"]}
    assert [m["model"] for m in by_name["bob"]["models"]] == [
        "gemini-4-argon",
        "claude-opus-5-5",
        "gemini-3.8-flash",
    ]
    assert [m["provider"] for m in by_name["bob"]["models"]] == ["google", "anthropic", "google"]
    assert [m["model"] for m in by_name["alice"]["models"]] == [
        "claude-sonnet-5-5",
        "claude-opus-5-5",
    ]
    # Reused-hub run_id scoping never imports another run's launch rows (r1-2).
    scoped = REPORT._session_model_entries(state, "alice", "20260401_cafebabe", created=at(0))
    assert [m["model"] for m in scoped] == ["claude-sonnet-5-5", "claude-opus-5-5"]

    assert REPORT.main(["--state-dir", str(state)]) == 0
    text = capsys.readouterr().out
    expected_bob = (
        "antigravity/google/gemini-4-argon (medium) -> "
        "antigravity/anthropic/claude-opus-5-5 (high) -> "
        "antigravity/google/gemini-3.8-flash"
    )
    assert expected_bob in text
    assert "claude-code/claude-sonnet-5-5 (medium) -> claude-code/claude-opus-5-5 (high)" in text

    assert REPORT.main(["--state-dir", str(state), "--format", "md"]) == 0
    markdown = capsys.readouterr().out
    assert "**Models:**" in markdown
    for model in ("gemini-4-argon", "claude-opus-5-5", "gemini-3.8-flash"):
        assert model in markdown


RUN1_ID = "20261220_aaaa0001"
RUN2_ID = "20261220_bbbb0002"
WF1 = "1" * 32
WF2 = "2" * 32
PR1 = "https://github.com/example/repo/pull/11"
PR2 = "https://github.com/example/repo/pull/22"
TASK11 = task_id(11)
TASK12 = task_id(12)
TASK21 = task_id(21)
TASK22 = task_id(22)
type SeedCall = tuple[
    str, str, str, str, str, int, int, int | None, int | None, float, float, str | None
]


def up_at(offset_s: float) -> str:
    return (T0 + timedelta(seconds=offset_s)).isoformat(timespec="milliseconds")


def seed_two_runs(run_dir: Path, *, queued_topology: bool = False) -> tuple[Path, Path]:
    """Two sequential finished runs in one hub, with telemetry and an up log.

    With `queued_topology`, run 1 is created at submit (+0 s) and activated only
    at +6 s, after the team joins at +3..+5 s; those check-ins carry a NULL
    workflow_id as the hub writes them while the run is still queued.
    """

    state = run_dir / "hub-state"
    state.mkdir(parents=True)
    database = state / "hub.db"
    initialize_database(database)
    policy = json.dumps({"max_wall_minutes": 120, "max_review_rounds": 3, "allow_no_ci": False})
    run1_activated = 6 if queued_topology else 1
    run1_submitted = 0 if queued_topology else 6
    connection = sqlite3.connect(database)
    with connection:
        for workflow_id, run_id, goal, created, activated in (
            (WF1, RUN1_ID, "Address example/repo#11", 0, run1_activated),
            (WF2, RUN2_ID, "Address example/repo#22", 400, 510),
        ):
            connection.execute(
                "INSERT INTO workflow (id, run_id, goal, status, policy_json, created,"
                " activated_at) VALUES (?, ?, ?, 'done', ?, ?, ?)",
                (workflow_id, run_id, goal, policy, at(created), at(activated)),
            )
        for name, harness in (("bob", "claude-code"), ("charlie", "codex")):
            connection.execute(
                "INSERT INTO agent (name, status, context_id, last_seen, harness, provider,"
                " model) VALUES (?, 'released', ?, ?, ?, 'provider', 'model')",
                (name, f"ctx-{name}", at(1000), harness),
            )
        tasks = [
            (TASK11, WF1, "bob", "implementer", 7, 300, PR1),
            (TASK12, WF1, "charlie", "reviewer", 320, 450, None),
            (TASK21, WF2, "bob", "implementer", 512, 800, PR2),
            (TASK22, WF2, "charlie", "reviewer", 810, 950, None),
        ]
        for tid, workflow_id, assignee, role, created, updated, pr in tasks:
            result: dict[str, Any] = (
                {
                    "outcome": "completed",
                    "head_sha": HEAD,
                    "pr_url": pr,
                    "summary": MARKER,
                }
                if role == "implementer"
                else {
                    "verdict": "approved",
                    "reviewed_head_sha": HEAD,
                    "summary": MARKER,
                }
            )
            connection.execute(
                "INSERT INTO task (id, workflow_id, assignee, role, title, instructions, state,"
                " lease_duration_s, result_json, created, updated, pr_head_sha)"
                " VALUES (?, ?, ?, ?, ?, ?, 'completed', 1800, ?, ?, ?, ?)",
                (
                    tid,
                    workflow_id,
                    assignee,
                    role,
                    f"{role.upper()} task",
                    MARKER,
                    json.dumps(result),
                    at(created),
                    at(updated),
                    HEAD if role == "reviewer" else None,
                ),
            )
        for index, (workflow_id, tid, offset, submitted) in enumerate(
            ((WF1, TASK11, 50, run1_submitted), (WF2, TASK21, 560, 400)), start=1
        ):
            parts = [{"kind": "text", "text": MARKER, "metadata": {"hub.kind": "progress"}}]
            connection.execute(
                "INSERT INTO message (task_id, workflow_id, context_id, sender, direction,"
                " parts_json, ts) VALUES (?, ?, 'ctx', 'bob', 'to_alice', ?, ?)",
                (tid, workflow_id, json.dumps(parts), at(offset)),
            )
            connection.execute(
                "INSERT INTO event (kind, payload_json, workflow_id, state, ts)"
                " VALUES ('work_submitted', ?, ?, 'acked', ?)",
                (
                    json.dumps({"workflow_id": workflow_id, "run_id": f"run{index}"}),
                    workflow_id,
                    at(submitted),
                ),
            )
        for agent, offset in (("alice", 3), ("bob", 4), ("charlie", 5), ("bob", 200)):
            event_workflow = None if queued_topology and offset < 200 else WF1
            connection.execute(
                "INSERT INTO event (kind, payload_json, workflow_id, state, ts)"
                " VALUES ('agent_checked_in', ?, ?, 'acked', ?)",
                (json.dumps({"agent": agent, "harness": "fake"}), event_workflow, at(offset)),
            )
        decisions = [
            (1, "plan:1", "Plan run1", MARKER, WF1),
            (500, None, "Done run1", "Workflow status set to done", WF1),
            (510, "plan:2", "Plan run2", MARKER, WF2),
            (1000, None, "Done run2", "Workflow status set to done", WF2),
        ]
        for offset, key, summary, rationale, workflow_id in decisions:
            connection.execute(
                "INSERT INTO decision (ts, summary, rationale, key, workflow_id)"
                " VALUES (?, ?, ?, ?, ?)",
                (at(offset), summary, rationale, key, workflow_id),
            )
        for workflow_id, offset, pr_url, ci in (
            (WF1, 430, PR1, "pass"),
            (WF2, 940, PR2, "pass"),
        ):
            connection.execute(
                "INSERT INTO gate_reading (ts, workflow_id, pr_url, expected_head_sha,"
                " current_head_sha, pr_state, head_matches, ci, mergeable, merge_state_status,"
                " base_ref, base_sha, main_sha, base_behind_main, elapsed_s, checks_json)"
                " VALUES (?, ?, ?, ?, ?, 'open', 1, ?, 'clean', 'mergeable', 'main', ?, ?, 0,"
                " 5.0, '[]')",
                (at(offset), workflow_id, pr_url, HEAD, HEAD, ci, HEAD, MERGED),
            )

        def call(
            workflow_id: str,
            boundary: str,
            actor: str,
            tool: str,
            outcome: str,
            bytes_in: int,
            bytes_out: int,
            content: int | None,
            repeat: int | None,
            start: float,
            finish: float,
            task: str | None = None,
        ) -> None:
            connection.execute(
                "INSERT INTO call_log (boundary, actor, tool, outcome, bytes_in, bytes_out,"
                " content_bytes, repeat_bytes, task_id, workflow_id, started, finished)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    boundary,
                    actor,
                    tool,
                    outcome,
                    bytes_in,
                    bytes_out,
                    content,
                    repeat,
                    task,
                    workflow_id,
                    at(start),
                    at(finish),
                ),
            )

        calls: list[SeedCall] = [
            (WF1, "mcp", "alice", "assign_task", "ok", 300, 150, 50, 0, 8, 9, TASK11),
            (
                WF1, "mcp", "alice", "wait_for_event", "null_event", 100, 200, 60, 20,
                150, 155, None,
            ),
            (
                WF1, "mcp", "alice", "wait_for_event", "event", 100, 500, 400, 100,
                160, 170, None,
            ),
            (WF1, "mcp", "alice", "get_state", "ok", 40, 400, 300, 300, 180, 181, None),
            (
                WF1, "mcp", "alice", "check_merge_gate", "ok", 50, 250, 200, 0, 420,
                421, None,
            ),
            (WF1, "a2a", "bob", "join", "ok", 60, 70, None, None, 4, 4.5, None),
            (
                WF1, "a2a", "bob", "await_assignment", "assignment", 100, 200, None,
                None, 10, 12, TASK11,
            ),
            (WF1, "a2a", "bob", "heartbeat", "ok", 10, 10, None, None, 20, 20, None),
            (WF1, "a2a", "bob", "heartbeat", "ok", 10, 10, None, None, 40, 40, None),
            (WF1, "a2a", "bob", "submit_result", "ok", 120, 130, None, None, 300, 301, TASK11),
            (WF1, "a2a", "charlie", "join", "ok", 80, 70, None, None, 5, 5.5, None),
            (
                WF1, "a2a", "charlie", "await_assignment", "timeout", 30, 30, None,
                None, 100, 101, None,
            ),
            (
                WF1, "a2a", "charlie", "await_assignment", "assignment", 100, 150, None,
                None, 320, 325, TASK12,
            ),
            (WF1, "a2a", "charlie", "submit_result", "ok", 200, 220, None, None, 450, 451, TASK12),
            (WF2, "mcp", "alice", "assign_task", "ok", 350, 200, 80, 0, 512, 513, TASK21),
            (
                WF2, "mcp", "alice", "wait_for_event", "null_event", 150, 250, 70, 30,
                530, 535, None,
            ),
            (
                WF2, "mcp", "alice", "wait_for_event", "event", 150, 550, 450, 150,
                540, 550, None,
            ),
            (WF2, "mcp", "alice", "get_state", "ok", 50, 450, 350, 350, 560, 561, None),
            (
                WF2, "mcp", "alice", "check_merge_gate", "ok", 60, 260, 210, 0, 940,
                941, None,
            ),
            (WF2, "a2a", "bob", "join", "ok", 66, 77, None, None, 514, 515, None),
            (
                WF2, "a2a", "bob", "await_assignment", "assignment", 111, 222, None,
                None, 511, 520, TASK21,
            ),
            (WF2, "a2a", "bob", "submit_result", "ok", 133, 144, None, None, 800, 801, TASK21),
            (WF2, "a2a", "bob", "heartbeat", "ok", 5, 5, None, None, 600, 600, None),
            (WF2, "a2a", "charlie", "join", "ok", 88, 87, None, None, 516, 517, None),
            (
                WF2, "a2a", "charlie", "await_assignment", "assignment", 120, 160, None,
                None, 810, 815, TASK22,
            ),
            (WF2, "a2a", "charlie", "submit_result", "ok", 210, 230, None, None, 950, 951, TASK22),
        ]  # fmt: skip
        for item in calls:
            call(*item)
    connection.close()

    telemetry_records = [
        {"event": "session_started", "agent": "bob", "timestamp": at(0)},
        telemetry_call("bob", "join", 4.5, outcome="registered", mcp_in=11, mcp_out=111),
        telemetry_call("bob", "get_role_guide", 11.5, mcp_in=22, mcp_out=222),
        telemetry_call(
            "bob", "await_assignment", 12, outcome="assignment", task=TASK11,
            mcp_in=33, mcp_out=333,
        ),
        telemetry_call("bob", "report_progress", 50, task=TASK11, mcp_in=55, mcp_out=555),
        telemetry_call("bob", "submit_result", 300, task=TASK11, mcp_in=66, mcp_out=666),
        telemetry_call("bob", "join", 200, outcome="registered", mcp_in=15, mcp_out=150),
        telemetry_call("bob", "get_role_guide", 201, mcp_in=25, mcp_out=250),
        {"event": "heartbeat", "agent": "bob", "timestamp": at(60)},
        {"event": "heartbeat", "agent": "bob", "timestamp": at(450)},
        telemetry_call("bob", "join", 515, outcome="registered", mcp_in=70, mcp_out=700),
        telemetry_call(
            "bob", "await_assignment", 520, outcome="assignment", task=TASK21,
            mcp_in=80, mcp_out=800,
        ),
        telemetry_call("bob", "submit_result", 800, task=TASK21, mcp_in=90, mcp_out=900),
        {"event": "heartbeat", "agent": "bob", "timestamp": at(600)},
    ]  # fmt: skip
    (run_dir / "bob-telemetry.jsonl").write_text(
        "".join(json.dumps(record) + "\n" for record in telemetry_records),
        encoding="utf-8",
    )
    write_hub_json(
        state,
        {
            "hub_id": "hid",
            "name": "team",
            "url": "http://127.0.0.1:1",
            "pid": None,
            "started_at": at(2),
        },
    )
    up_log = run_dir / "up.log"
    up_log.write_text(
        f"robomate up: stage command started at {up_at(-5)} (+0.000 s)\n"
        f"robomate up: stage socket bound to port 8420 at {up_at(1.5)} (+6.500 s)\n"
        f"robomate up: stage serving at {up_at(2)} (+7.000 s)\n"
        "Hub team running at http://127.0.0.1:1\n",
        encoding="utf-8",
    )
    return state, up_log


def tool_row(report: dict[str, Any], boundary: str, actor: str, tool: str) -> dict[str, Any]:
    tool_rows_list: list[dict[str, Any]] = report["per_tool"]
    matches = [
        row
        for row in tool_rows_list
        if (row["boundary"], row["actor"], row["tool"]) == (boundary, actor, tool)
    ]
    assert len(matches) == 1, (boundary, actor, tool)
    return matches[0]


def test_run_id_isolates_each_workflow_and_per_tool_sums(tmp_path: Path, capsys: Any) -> None:
    state, _ = seed_two_runs(tmp_path)

    assert REPORT.main(["--state-dir", str(state), "--run-id", RUN1_ID, "--format", "json"]) == 0
    run1 = json.loads(capsys.readouterr().out)
    assert REPORT.main(["--state-dir", str(state), "--run-id", RUN2_ID, "--format", "json"]) == 0
    run2 = json.loads(capsys.readouterr().out)

    assert run1["workflow"]["id"] == WF1 and run1["workflow"]["run_id"] == RUN1_ID
    assert run2["workflow"]["id"] == WF2 and run2["workflow"]["run_id"] == RUN2_ID
    assert {task["id"] for task in run1["tasks"]} == {TASK11, TASK12}
    assert {task["id"] for task in run2["tasks"]} == {TASK21, TASK22}
    assert run1["workflow"]["events"] == {"agent_checked_in": 4, "work_submitted": 1}
    assert run2["workflow"]["events"] == {"work_submitted": 1}
    assert [row["key"] for row in run1["workflow"]["decisions"]] == ["plan:1", None]
    assert [row["key"] for row in run2["workflow"]["decisions"]] == ["plan:2", None]
    assert [row["pr_url"] for row in run1["workflow"]["merge_gate_readings"]] == [PR1]
    assert [row["pr_url"] for row in run2["workflow"]["merge_gate_readings"]] == [PR2]
    assert run1["workflow"]["messages"] == 1 and run2["workflow"]["messages"] == 1

    agents1, agents2 = by_name(run1), by_name(run2)
    assert agents1["bob"]["calls"]["total"] == 7
    assert agents1["bob"]["bytes"]["mcp"] == {
        "sent": 227,
        "received": 2287,
        "context": 2287,
        "repeat": 0,
    }
    assert agents1["bob"]["bytes"]["a2a"] == {"sent": 300, "received": 420}
    assert agents1["bob"]["heartbeats"] == 2
    assert agents2["bob"]["calls"]["total"] == 3
    assert agents2["bob"]["bytes"]["mcp"] == {
        "sent": 240,
        "received": 2400,
        "context": 2400,
        "repeat": 0,
    }
    assert agents2["bob"]["bytes"]["a2a"] == {"sent": 315, "received": 448}
    assert agents2["bob"]["heartbeats"] == 1
    assert agents1["alice"]["bytes"]["mcp"] == {
        "sent": 590,
        "received": 1500,
        "context": 1010,
        "repeat": 420,
    }
    assert agents2["alice"]["bytes"]["mcp"] == {
        "sent": 760,
        "received": 1710,
        "context": 1160,
        "repeat": 530,
    }

    wait = tool_row(run1, "mcp", "alice", "wait_for_event")
    assert wait["calls"] == 2 and wait["bytes_in"] == 200 and wait["bytes_out"] == 700
    assert wait["content_bytes"] == 460 and wait["repeat_bytes"] == 120
    assert wait["out_per_call"] == 350.0 and wait["empty_outcomes"] == 1
    assert wait["empty_outcome_share"] == 0.5
    state_row = tool_row(run1, "mcp", "alice", "get_state")
    assert state_row["content_bytes"] == 300 and state_row["repeat_bytes"] == 300
    bob_join = tool_row(run1, "mcp", "bob", "join")
    assert bob_join["calls"] == 2 and bob_join["bytes_in"] == 26
    assert bob_join["bytes_out"] == 261 and bob_join["content_bytes"] == 261
    bob_assign = tool_row(run1, "a2a", "bob", "await_assignment")
    assert bob_assign["calls"] == 1 and bob_assign["bytes_in"] == 100
    assert bob_assign["empty_outcomes"] == 0
    bob_timeout = tool_row(run1, "mcp", "bob", "await_assignment")
    assert bob_timeout["content_bytes"] == 333 and bob_timeout["empty_outcomes"] == 0
    charlie_wait = tool_row(run1, "a2a", "charlie", "await_assignment")
    assert charlie_wait["calls"] == 2 and charlie_wait["empty_outcomes"] == 1
    assert charlie_wait["empty_outcome_share"] == 0.5 and charlie_wait["out_per_call"] == 90.0
    assert all(row["tool"] != "heartbeat" for row in run1["per_tool"])
    assert tool_row(run2, "mcp", "alice", "wait_for_event")["bytes_out"] == 800
    assert tool_row(run2, "mcp", "bob", "join")["calls"] == 1
    assert tool_row(run2, "mcp", "bob", "join")["bytes_out"] == 700

    roles = {row["actor"]: row for row in run1["roles"]}
    assert roles["alice"]["role"] == "orchestrator" and roles["alice"]["tasks"] == 2
    assert roles["bob"]["role"] == "implementer" and roles["bob"]["tasks"] == 1
    assert roles["bob"]["bytes"]["mcp_content_bytes"] == 2287
    assert roles["bob"]["per_task"]["mcp_content_bytes"] == 2287.0
    assert roles["bob"]["per_round"]["mcp_content_bytes"] == 2287.0
    assert roles["alice"]["per_task"]["mcp_content_bytes"] == 505.0
    assert roles["alice"]["per_round"]["mcp_content_bytes"] == 1010.0
    assert roles["charlie"]["role"] == "reviewer"

    assert REPORT.main(["--state-dir", str(state), "--run-id", RUN1_ID]) == 0
    text = capsys.readouterr().out
    assert "== Per-tool calls ==" in text and "wait_for_event" in text
    assert "out/call" in text and "empty_outcomes" in text
    assert "== Role totals ==" in text and "== Normalized roles ==" in text
    assert "mcp_content_bytes" in text and "+0.0%" not in text
    assert REPORT.main(["--state-dir", str(state), "--run-id", RUN1_ID, "--format", "md"]) == 0
    markdown = capsys.readouterr().out
    assert "### Per-tool calls" in markdown and "### Role totals" in markdown
    assert "### Normalized roles" in markdown and "| mcp | alice | wait_for_event |" in markdown
    assert MARKER not in text and MARKER not in markdown


def test_setup_timing_uses_up_log_call_log_assignment_and_telemetry(
    tmp_path: Path, capsys: Any
) -> None:
    state, up_log = seed_two_runs(tmp_path)
    assert (
        REPORT.main(
            [
                "--state-dir",
                str(state),
                "--run-id",
                RUN1_ID,
                "--setup-timing",
                "--up-log",
                str(up_log),
                "--format",
                "json",
            ]
        )
        == 0
    )
    timing = json.loads(capsys.readouterr().out)["setup_timing"]
    assert timing["up_started"] == at(-5) and timing["up_started_source"] == "up_log"
    assert timing["serving"] == at(2) and timing["serving_source"] == "up_log"
    assert timing["serving_hub_json"] == at(2) and timing["serving_up_log"] == at(2)
    assert timing["first_join"] == at(3)
    assert timing["all_joined"] == at(5)
    assert timing["work_submitted"] == at(6)
    assert timing["first_task_created"] == at(7)
    assert timing["first_assignment"] == at(12)
    assert timing["first_assignment_source"] == "call_log"
    assert timing["first_assignment_call_log"] == at(12)
    assert timing["first_assignment_telemetry"] == at(12)
    assert timing["first_assignment_delta_s"] == 0.0
    assert timing["segments_s"] == {
        "up_started_to_serving": 7.0,
        "serving_to_all_joined": 3.0,
        "all_joined_to_first_assignment": 7.0,
        "total_up_started_to_first_assignment": 17.0,
    }
    assert timing["notes"] == []

    assert (
        REPORT.main(
            [
                "--state-dir",
                str(state),
                "--run-id",
                RUN1_ID,
                "--setup-timing",
                "--up-log",
                str(up_log),
                "--format",
                "md",
            ]
        )
        == 0
    )
    markdown = capsys.readouterr().out
    assert "### Setup timing" in markdown
    assert "7.000s" in markdown and "17.000s" in markdown
    assert at(12) in markdown and "first assignment:" in markdown


def test_setup_timing_reads_hub_json_serving_and_explicit_up_started(
    tmp_path: Path, capsys: Any
) -> None:
    state, _ = seed_two_runs(tmp_path)
    assert (
        REPORT.main(
            [
                "--state-dir",
                str(state),
                "--run-id",
                RUN1_ID,
                "--setup-timing",
                "--up-started",
                at(-5),
                "--format",
                "json",
            ]
        )
        == 0
    )
    timing = json.loads(capsys.readouterr().out)["setup_timing"]
    assert timing["up_started"] == at(-5) and timing["up_started_source"] == "argument"
    assert timing["serving"] == at(2) and timing["serving_source"] == "hub_json"
    assert timing["serving_hub_json"] == at(2) and timing["serving_up_log"] is None
    assert timing["segments_s"] == {
        "up_started_to_serving": 7.0,
        "serving_to_all_joined": 3.0,
        "all_joined_to_first_assignment": 7.0,
        "total_up_started_to_first_assignment": 17.0,
    }


def test_compare_baseline_renders_json_and_markdown_with_restart_overhead(
    tmp_path: Path, capsys: Any
) -> None:
    state, _ = seed_two_runs(tmp_path)
    baseline = tmp_path / "baseline.json"
    assert REPORT.main(["--state-dir", str(state), "--run-id", RUN2_ID, "--format", "json"]) == 0
    baseline.write_text(capsys.readouterr().out, encoding="utf-8")

    assert (
        REPORT.main(
            [
                "--state-dir",
                str(state),
                "--run-id",
                RUN1_ID,
                "--format",
                "json",
                "--compare-baseline",
                str(baseline),
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    comparison = report["baseline_comparison"]
    assert comparison["baseline"]["run_id"] == RUN2_ID
    assert comparison["baseline"]["workflow_id"] == WF2
    rows = {(row["actor"], row["metric"], row["normalization"]): row for row in comparison["rows"]}
    bob_raw = rows[("bob", "mcp_content_bytes", "raw")]
    assert bob_raw["role"] == "implementer"
    assert bob_raw["baseline"] == 2400 and bob_raw["run"] == 2287
    assert bob_raw["delta_pct"] == pytest.approx(-4.7)
    alice_raw = rows[("alice", "mcp_content_bytes", "raw")]
    assert alice_raw["role"] == "orchestrator"
    assert alice_raw["baseline"] == 1160 and alice_raw["run"] == 1010
    assert alice_raw["delta_pct"] == pytest.approx(-12.9)
    assert rows[("bob", "mcp_content_bytes", "per_task")]["baseline"] == 2400.0
    assert rows[("bob", "mcp_content_bytes", "per_task")]["run"] == 2287.0
    assert rows[("alice", "mcp_content_bytes", "per_task")]["baseline"] == 580.0
    assert rows[("alice", "mcp_content_bytes", "per_task")]["run"] == 505.0
    assert rows[("alice", "mcp_content_bytes", "per_round")]["run"] == 1010.0
    assert rows[("charlie", "a2a_bytes_in", "raw")]["baseline"] == 418
    assert rows[("charlie", "a2a_bytes_in", "raw")]["run"] == 410

    restart = report["restart_overhead"]
    assert restart["present"] is True
    [actor] = restart["actors"]
    assert actor["actor"] == "bob"
    assert actor["extra_joins"] == 1 and actor["guide_calls_after_rejoin"] == 1
    assert actor["calls"] == 2
    assert actor["bytes"]["mcp_bytes_in"] == 40
    assert actor["bytes"]["mcp_bytes_out"] == 400
    assert actor["bytes"]["mcp_content_bytes"] == 400
    assert actor["bytes"]["mcp_repeat_bytes"] == 0
    assert restart["totals"]["calls"] == 2
    assert restart["totals"]["bytes"]["mcp_content_bytes"] == 400

    assert (
        REPORT.main(
            [
                "--state-dir",
                str(state),
                "--run-id",
                RUN1_ID,
                "--format",
                "md",
                "--compare-baseline",
                str(baseline),
            ]
        )
        == 0
    )
    markdown = capsys.readouterr().out
    assert "### Baseline comparison" in markdown
    assert f"Baseline: {RUN2_ID}" in markdown
    assert "mcp_content_bytes" in markdown
    assert "-4.7%" in markdown and "-12.9%" in markdown
    assert "### Restart overhead" in markdown
    assert "guide_calls" in markdown
    assert "| bob |" in markdown


def test_unknown_run_id_and_missing_inputs_error_clearly(tmp_path: Path, capsys: Any) -> None:
    state, _ = seed_two_runs(tmp_path)

    assert REPORT.main(["--state-dir", str(state), "--run-id", "20261220_deadbeef"]) == 2
    assert "no workflow with run_id '20261220_deadbeef'" in capsys.readouterr().err
    assert (
        REPORT.main(
            [
                "--state-dir",
                str(state),
                "--run-id",
                RUN1_ID,
                "--setup-timing",
                "--up-log",
                str(tmp_path / "missing.log"),
            ]
        )
        == 2
    )
    assert "no up log at" in capsys.readouterr().err
    assert (
        REPORT.main(
            [
                "--state-dir",
                str(state),
                "--run-id",
                RUN1_ID,
                "--compare-baseline",
                str(tmp_path / "missing.json"),
            ]
        )
        == 2
    )
    assert "no baseline file at" in capsys.readouterr().err
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert (
        REPORT.main(
            [
                "--state-dir",
                str(state),
                "--run-id",
                RUN1_ID,
                "--compare-baseline",
                str(bad),
            ]
        )
        == 2
    )
    assert "cannot read baseline" in capsys.readouterr().err


def test_run_id_includes_queued_pre_activation_joins_and_telemetry(
    tmp_path: Path, capsys: Any
) -> None:
    state, up_log = seed_two_runs(tmp_path, queued_topology=True)

    assert REPORT.main(["--state-dir", str(state), "--run-id", RUN1_ID, "--format", "json"]) == 0
    run1 = json.loads(capsys.readouterr().out)
    assert run1["workflow"]["events"] == {"agent_checked_in": 4, "work_submitted": 1}
    bob = by_name(run1)["bob"]
    assert bob["bytes"]["mcp"] == {
        "sent": 227,
        "received": 2287,
        "context": 2287,
        "repeat": 0,
    }
    assert bob["bytes"]["a2a"] == {"sent": 300, "received": 420}
    assert tool_row(run1, "mcp", "bob", "join")["calls"] == 2
    assert tool_row(run1, "a2a", "bob", "join")["calls"] == 1

    assert (
        REPORT.main(
            [
                "--state-dir",
                str(state),
                "--run-id",
                RUN1_ID,
                "--setup-timing",
                "--up-log",
                str(up_log),
                "--format",
                "json",
            ]
        )
        == 0
    )
    timing = json.loads(capsys.readouterr().out)["setup_timing"]
    assert timing["first_join"] == at(3)
    assert timing["all_joined"] == at(5)
    assert timing["work_submitted"] == at(0)
    assert timing["first_task_created"] == at(7)
    assert timing["first_assignment"] == at(12)
    assert timing["segments_s"] == {
        "up_started_to_serving": 7.0,
        "serving_to_all_joined": 3.0,
        "all_joined_to_first_assignment": 7.0,
        "total_up_started_to_first_assignment": 17.0,
    }
    assert timing["notes"] == []

    # Run 2's window starts after Run 1's end, so Run 1's NULL check-ins are excluded.
    assert REPORT.main(["--state-dir", str(state), "--run-id", RUN2_ID, "--format", "json"]) == 0
    run2 = json.loads(capsys.readouterr().out)
    assert run2["workflow"]["events"] == {"work_submitted": 1}


def test_setup_timing_notes_missing_joins_and_ignores_post_assignment_checkin(
    tmp_path: Path, capsys: Any
) -> None:
    state, up_log = seed_two_runs(tmp_path, queued_topology=True)
    with sqlite3.connect(state / "hub.db") as connection:
        connection.execute(
            "DELETE FROM event WHERE kind = 'agent_checked_in' AND ts < ?", (at(12),)
        )

    assert (
        REPORT.main(
            [
                "--state-dir",
                str(state),
                "--run-id",
                RUN1_ID,
                "--setup-timing",
                "--up-log",
                str(up_log),
                "--format",
                "json",
            ]
        )
        == 0
    )
    timing = json.loads(capsys.readouterr().out)["setup_timing"]
    assert timing["first_join"] is None
    assert timing["all_joined"] is None
    assert timing["segments_s"]["up_started_to_serving"] == 7.0
    assert timing["segments_s"]["serving_to_all_joined"] is None
    assert timing["segments_s"]["all_joined_to_first_assignment"] is None
    assert timing["segments_s"]["total_up_started_to_first_assignment"] == 17.0
    assert any("first_join/all_joined unavailable" in note for note in timing["notes"])


def test_restart_overhead_counts_only_guides_before_next_assignment() -> None:
    def row(
        tool: str,
        outcome: str,
        start: float,
        finish: float,
        bytes_in: int = 0,
        bytes_out: int = 0,
        task: str | None = None,
    ) -> dict[str, Any]:
        return {
            "actor": "bob",
            "tool": tool,
            "outcome": outcome,
            "boundary": "a2a",
            "bytes_in": bytes_in,
            "bytes_out": bytes_out,
            "content_bytes": None,
            "repeat_bytes": None,
            "task_id": task,
            "started": at(start),
            "finished": at(finish),
        }

    snapshot: dict[str, Any] = {
        "agent": [],
        "workflow": [],
        "call_log": [
            row("join", "ok", 0, 0.1, 0, 50),
            row("get_role_guide", "ok", 0.2, 0.3, 1, 10),
            row("join", "ok", 10, 10.1, 5, 50),
            row("get_role_guide", "ok", 11, 11.2, 7, 70),
            row("await_assignment", "assignment", 10.5, 12, 2, 20, TASK11),
            row("get_role_guide", "ok", 20, 20.2, 9, 90),
        ],
    }
    overhead = REPORT.restart_overhead_figures(snapshot, REPORT.Telemetry())

    assert overhead["present"] is True
    [actor] = overhead["actors"]
    assert actor["extra_joins"] == 1
    assert actor["guide_calls_after_rejoin"] == 1
    assert actor["calls"] == 2
    assert actor["bytes"]["a2a_bytes_in"] == 12
    assert actor["bytes"]["a2a_bytes_out"] == 120
