"""M6 Step 1b measurement tools: catalog probe and deterministic byte replay.

The replay script is launched as a subprocess and serves its own in-process hub,
so pytest's ``ROBOMATE_TEST_DB_LATENCY_MS`` probe (which patches
``agent_hub.database.connect`` in the pytest process) does not add latency to
that hub. The checks here make no timing assumptions and are unaffected by the
probe; the script itself has no timing-dependent behavior.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from timing import LIVENESS_S

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "dev/measure-tool-catalog.py"
REPLAY = ROOT / "dev/replay-m6-bytes.py"


def _run(
    script: Path,
    *args: str,
    timeout: float = 6 * LIVENESS_S,
    cwd: Path = ROOT,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def test_tool_catalog_probe_reports_json_and_text_without_a_hub() -> None:
    result = _run(CATALOG, "--format", "json", timeout=3 * LIVENESS_S)
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr
    data = json.loads(result.stdout)
    assert {
        "tool_count",
        "array_bytes",
        "input_schema_bytes",
        "description_bytes",
        "per_tool",
    } <= set(data)
    assert data["tool_count"] == len(data["per_tool"]) > 0
    assert data["array_bytes"] > 0
    assert data["input_schema_bytes"] == sum(
        item["input_schema_bytes"] for item in data["per_tool"]
    )
    assert data["description_bytes"] == sum(item["description_bytes"] for item in data["per_tool"])
    names = {item["name"] for item in data["per_tool"]}
    assert {
        "join",
        "get_role_guide",
        "assign_task",
        "wait_for_event",
        "set_workflow_status",
    } <= names
    for item in data["per_tool"]:
        assert set(item) == {"name", "compact_bytes", "input_schema_bytes", "description_bytes"}
        assert item["compact_bytes"] > 0

    text_result = _run(CATALOG)
    assert text_result.returncode == 0, text_result.stderr
    assert "MCP tool catalog" in text_result.stdout
    assert f"tools:              {data['tool_count']}" in text_result.stdout
    assert "get_role_guide" in text_result.stdout


def _per_tool_bytes(data: dict[str, Any]) -> dict[tuple[str, str, str], tuple[int, ...]]:
    return {
        (str(row["boundary"]), str(row["actor"]), str(row["tool"])): (
            int(row["calls"]),
            int(row["bytes_in"]),
            int(row["bytes_out"]),
            int(row["content_bytes"]),
            int(row["repeat_bytes"]),
        )
        for row in data["per_tool"]
    }


def _assert_replay_shape(data: dict[str, Any]) -> None:
    assert {
        "kind",
        "run_id",
        "roles",
        "per_tool",
        "heartbeat_rows",
        "timeout_rows",
        "hub_report",
        "hub_report_markdown",
        "notes",
    } <= set(data)
    assert any("bridge-cwd" in note for note in data["notes"])
    report = data["hub_report"]
    assert report["workflow"]["status"] == "done"
    assert report["workflow"]["review_tasks"] == 2
    assert len(report["tasks"]) == 5
    # With the frozen replay clock all task rows share one created timestamp,
    # so hub-report's timestamp ordering falls back to their random UUIDs.
    assert sorted(task["role"] for task in report["tasks"]) == [
        "closeout",
        "implementer",
        "implementer",
        "reviewer",
        "reviewer",
    ]
    assert [role["actor"] for role in data["roles"]] == ["alice", "bob", "charlie"]
    for role in data["roles"]:
        assert role["bytes"]["mcp_bytes_out"] > 0
        assert role["bytes"]["a2a_bytes_out"] > 0
    # The deterministic per-tool table excludes heartbeat rows and timeout /
    # null-event rows; those are reported in their own sections.
    assert data["per_tool"]
    assert all(row["empty_outcomes"] == 0 for row in data["per_tool"])
    assert all(row["tool"] != "heartbeat" for row in data["per_tool"])
    per_tool_keys = {(row["boundary"], row["actor"], row["tool"]) for row in data["per_tool"]}
    assert {
        ("a2a", "alice", "get_role_guide"),
        ("mcp", "alice", "join"),
        ("mcp", "alice", "get_role_guide"),
        ("mcp", "alice", "get_state"),
        ("mcp", "alice", "assign_task"),
        ("mcp", "alice", "wait_for_event"),
        ("mcp", "alice", "request_closeout_reports"),
        ("mcp", "alice", "set_workflow_status"),
        ("mcp", "bob", "await_assignment"),
        ("mcp", "bob", "submit_result"),
        ("mcp", "bob", "submit_closeout_report"),
        ("mcp", "charlie", "get_role_guide"),
    } <= per_tool_keys
    assert any(
        row["tool"] == "wait_for_event" and row["outcome"] == "null_event"
        for row in data["timeout_rows"]
    )
    assert data["heartbeat_rows"]
    assert all(row["tool"] == "heartbeat" for row in data["heartbeat_rows"])
    assert "Hub run report" in data["hub_report_markdown"]
    assert "Role totals" in data["hub_report_markdown"]
    assert "Per-tool calls" in data["hub_report_markdown"]


def test_replay_reports_deterministic_per_tool_bytes_across_two_runs() -> None:
    first = _run(REPLAY, "--format", "json")
    assert first.returncode == 0, first.stderr
    assert "Traceback" not in first.stderr
    first_data = json.loads(first.stdout)
    _assert_replay_shape(first_data)

    second = _run(REPLAY, "--format", "json")
    assert second.returncode == 0, second.stderr
    assert "Traceback" not in second.stderr
    second_data = json.loads(second.stdout)
    _assert_replay_shape(second_data)

    assert _per_tool_bytes(first_data) == _per_tool_bytes(second_data)
    # Per-role byte figures are deterministic too (timing figures are not
    # compared).
    assert [role["bytes"] for role in first_data["roles"]] == [
        role["bytes"] for role in second_data["roles"]
    ]
    assert first_data["heartbeat_rows"] == second_data["heartbeat_rows"]
    assert first_data["timeout_rows"] == second_data["timeout_rows"]


def test_replay_renders_markdown_report() -> None:
    result = _run(REPLAY, "--format", "md")
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr
    assert "# M6 Step 1b deterministic multi-round replay" in result.stdout
    assert (
        "## Per-role bytes (raw; includes heartbeat and timeout/null-event rows)" in result.stdout
    )
    assert "## Deterministic non-heartbeat, non-timeout per-tool bytes" in result.stdout
    assert "## Heartbeat rows (excluded from per-tool)" in result.stdout
    assert "## Timeout/null-event rows (excluded from per-tool)" in result.stdout
    assert "bridge-cwd" in result.stdout


def test_replay_runs_from_a_clone_lane_checkout(tmp_path: Path) -> None:
    """A clone-lane identity at the script's checkout must not refuse joins."""

    clone = tmp_path / "clone-lane"
    (clone / "dev").mkdir(parents=True)
    (clone / "scripts").mkdir()
    shutil.copy2(REPLAY, clone / "dev/replay-m6-bytes.py")
    shutil.copy2(ROOT / "scripts/hub-report.py", clone / "scripts/hub-report.py")
    shutil.copytree(ROOT / "guides", clone / "guides")
    init = subprocess.run(
        ["git", "init", "-q", str(clone)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=LIVENESS_S,
        check=False,
    )
    assert init.returncode == 0, init.stderr
    identity = clone / ".git/robo-agents-workspace.json"
    identity.write_text(
        json.dumps(
            {
                "agent": "another-agent",
                "workspace_id": "0" * 64,
                "path": str(clone.resolve()),
                "repository": "https://github.com/example/another",
            }
        ),
        encoding="utf-8",
    )
    identity.chmod(0o600)

    result = _run(clone / "dev/replay-m6-bytes.py", "--format", "json", cwd=clone)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    _assert_replay_shape(data)
