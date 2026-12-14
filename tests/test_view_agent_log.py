"""Tests for scripts/view-agent-log.py (#772)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from timing import LIVENESS_S, wait_until_sync

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "view-agent-log.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "agent_logs"

SPEC = importlib.util.spec_from_file_location("view_agent_log", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
VIEWER = importlib.util.module_from_spec(SPEC)
sys.modules["view_agent_log"] = VIEWER
SPEC.loader.exec_module(VIEWER)


def _render_file(
    path: Path,
    *,
    harness: str | None = None,
    tail: int | None = None,
    full: bool = False,
    hide_waits: bool = False,
) -> list[str]:
    out = io.StringIO()
    err = io.StringIO()
    rc = VIEWER.stream_log(
        path,
        output=out,
        err=err,
        harness=harness,
        follow=False,
        tail=tail,
        full=full,
        hide_waits=hide_waits,
    )
    assert rc == 0, err.getvalue()
    return out.getvalue().splitlines()


def test_claude_code_fixture_expected_output() -> None:
    lines = _render_file(FIXTURES / "claude_code.log")
    assert lines == [
        "LAUNCH supervising workflow 00000000000000000000000000000000 (queued); "
        "this launcher follows one workflow and stops when it ends",
        "LAUNCH start (claude-code) pid 1000, conversation "
        "00000000-0000-4000-8000-000000000001; launcher pid 1000",
        "19:01:34 ok mcp__robomate__join, mcp__robomate__await_assignment",
        '19:01:35 CALL mcp__robomate__join {"name": "charlie", "role": "reviewer"}',
        '19:01:36 ok [mcp__robomate__join] {"status":"registered","next_call":"await_assignment"}',
        "19:01:37 CALL mcp__robomate__await_assignment",
        "PROG mcp__robomate__await_assignment running (30s)",
        '19:02:37 ok [mcp__robomate__await_assignment] {"task_id":"task_1"}',
        "19:28:19 TEXT I've read the PR 789 diff against issue #759.",
        '19:28:15 CALL Bash {"command": "git diff origin/main...HEAD -- packages"}',
        '19:28:16 CALL mcp__robomate__report_progress {"task_id": '
        '"00000000000000000000000000000000", "note": "Review started."}',
        "PROG Bash running (30s)",
        '19:28:17 ok [mcp__robomate__report_progress] {"ok":true,"note":"Review started."}',
        "19:28:17 ok [Bash] diff --git a/README.md b/README.md",
        '21:30:56 CALL Bash {"command": "ls missing-file.txt"}',
        "21:30:56 ERR [Bash] Exit code 2 ls: cannot access 'missing-file.txt': "
        "No such file or directory",
        '21:28:36 CALL Bash {"command": "ls /nonexistent"}',
        "21:28:36 ERR [Bash] ls in '/nonexistent' was blocked.",
        'RAW {"type":"new_event_type","session_id":"00000000-0000-4000-8000-000000000001",'
        '"detail":"not known to the parser"}',
        "RAW Warning: something printed on stderr",
        "20:04:46 TEXT Approved PR #789. The hub has released me.",
        "LAUNCH charlie was released by the hub, so this supervisor is finished.",
    ]

    # --hide-waits hides await_assignment call, its heartbeats, and its result,
    # while keeping Bash's collapsed progress heartbeat.
    filtered = _render_file(FIXTURES / "claude_code.log", hide_waits=True)
    assert not any(
        "await_assignment" in line and not line.startswith("19:01:34") and "next_call" not in line
        for line in filtered
    )
    assert "PROG Bash running (30s)" in filtered
    assert len(filtered) == len(lines) - 3


def test_opencode_fixture_expected_output() -> None:
    lines = _render_file(FIXTURES / "opencode.log")
    assert lines == [
        "LAUNCH supervising workflow 00000000000000000000000000000000 (queued); "
        "this launcher follows one workflow and stops when it ends",
        "LAUNCH start (opencode) pid 1000, conversation pending; launcher pid 1000",
        "LAUNCH conversation ses_ID001",
        "14:15:51 TEXT Joining as orchestrator — loading the workflow skill.",
        '14:16:45 CALL shell {"command": "git rev-parse HEAD"}',
        "14:16:45 ok [shell] 0000000000000000000000000000000000000000",
        '15:04:43 CALL shell {"command": "gh pr view 784 --json merged"}',
        '15:04:43 ERR [shell] exit 1: Unknown JSON field: "merged"',
        '14:39:37 CALL robomate_report_progress {"note": "PR opened", "task_id": '
        '"00000000000000000000000000000000"}',
        "14:39:37 ERR [robomate_report_progress] Error executing tool report_progress: "
        "task is already completed.",
        '14:16:16 CALL robomate_wait_for_event {"timeout_s": 30}',
        '14:16:16 ok [robomate_wait_for_event] {"event":{"kind":"work_submitted"}}',
        '14:15:50 RAW {"type":"step_retry","timestamp":1796048150980,"sessionID":"ses_ID001",'
        '"part":{"type":"step-retry","attempt":2}}',
        'RAW ["not", "an", "object"]',
        "RAW Warning: something printed on stderr",
        "14:15:50 TEXT plain red  → done",
        "LAUNCH workflow done after 0 automatic resume(s) (confirmed by the bridge)",
    ]
    joined = "\n".join(lines)
    assert "\x1b" not in joined
    assert "\x07" not in joined
    assert "[31m" not in joined
    assert "0;title" not in joined

    filtered = _render_file(FIXTURES / "opencode.log", hide_waits=True)
    assert not any("robomate_wait_for_event" in line for line in filtered)
    assert len(filtered) == len(lines) - 2


def test_codex_fixture_expected_output() -> None:
    lines = _render_file(FIXTURES / "codex.log")
    assert lines == [
        "LAUNCH supervising workflow 00000000000000000000000000000000 (queued); "
        "this launcher follows one workflow and stops when it ends",
        "LAUNCH start (codex) pid 1000, conversation pending; launcher pid 1000",
        "LAUNCH conversation 00000000-0000-4000-8000-000000000021",
        "MSG Join robomate as bob, implementer.",
        "TEXT Checking repository status before joining.",
        "CALL exec /bin/bash -lc 'git status --short --branch' "
        "in /home/USER/run/hub.robomate/hub/bob",
        "ok [exec: /bin/bash -lc 'git status --short --branch'] (52ms) ## HEAD (no branch)",
        "CALL robomate/join",
        "ok [robomate/join] completed",
        "CALL robomate/await_assignment",
        "ok [robomate/await_assignment] completed",
        "CALL robomate/report_progress",
        "ERR [robomate/report_progress] failed",
        "CALL exec /bin/bash -lc 'rg -n closeout packages' in /home/USER/run/hub",
        "ERR [exec: /bin/bash -lc 'rg -n closeout packages'] (exit 2, 0ms) "
        "rg: packages: No such file or directory",
        "CALL apply_patch /home/USER/run/hub.robomate/hub/bob/"
        "packages/hub/src/agent_hub/closeout_export.py",
        "ok [apply_patch] completed diff --git "
        "a/packages/hub/src/agent_hub/closeout_export.py "
        "b/packages/hub/src/agent_hub/closeout_export.py "
        "index 00000000..00000000 100644 "
        "--- a/packages/hub/src/agent_hub/closeout_export.py "
        "+++ b/packages/hub/src/agent_hub/closeout_export.py "
        "@@ -99,5 +99,5 @@ -def render(row: Row) -> s...",
        "TEXT Implemented RoboNater/robomate#357 and completed close-out. "
        "The hub returned `release: true` for Bob.",
        "LAUNCH bob was released by the hub, so this supervisor is finished.",
    ]
    # Codex blocks carry no timestamps; never invent any HH:MM:SS prefix.
    assert not any(line[:2].isdigit() and line[2:3] == ":" for line in lines)

    filtered = _render_file(FIXTURES / "codex.log", hide_waits=True)
    assert not any("await_assignment" in line for line in filtered)
    assert len(filtered) == len(lines) - 2


def test_codex_json_fixture_matches_calls_to_results() -> None:
    """#790: Codex JSONL items match a call to its own result, even out of order."""
    lines = _render_file(FIXTURES / "codex_json.log")
    assert lines == [
        "LAUNCH supervising workflow 00000000000000000000000000000000 (queued); "
        "this launcher follows one workflow and stops when it ends",
        "LAUNCH start (codex) pid 1000, conversation pending; launcher pid 1000",
        "LAUNCH conversation 00000000-0000-4000-8000-000000000021",
        "CALL exec /bin/bash -lc 'git status --short --branch'",
        "CALL exec /bin/bash -lc 'rg -n closeout packages'",
        "ERR [exec: /bin/bash -lc 'rg -n closeout packages'] (exit 2) "
        "rg: packages: No such file or directory",
        "ok [exec: /bin/bash -lc 'git status --short --branch'] ## HEAD (no branch)",
        'CALL robomate/join {"name": "bob", "role": "implementer"}',
        'ok [robomate/join] {"status":"registered","next_call":"await_assignment"}',
        'CALL robomate/await_assignment {"timeout_s": 1800}',
        'ok [robomate/await_assignment] {"task_id":"task-1"}',
        'CALL robomate/report_progress {"task_id": '
        '"00000000000000000000000000000000", "note": "PR opened"}',
        "ERR [robomate/report_progress] task is already completed",
        'CALL robomate/submit_result {"task_id": "task-1"}',
        "ERR [robomate/submit_result] commits.0: String should match pattern '^[0-9a-fA-F]{40}$'",
        "RAW 2026-12-06T06:30:55.524002Z ERROR codex_api::endpoint::responses_websocket: "
        "failed to connect to Responses WebSocket stage=Unknown",
        "TEXT Implemented #790 and opened the PR.",
        "LAUNCH bob was released by the hub, so this supervisor is finished.",
    ]
    # Codex JSON events carry no timestamps; never invent any HH:MM:SS prefix.
    assert not any(line[:2].isdigit() and line[2:3] == ":" for line in lines)

    filtered = _render_file(FIXTURES / "codex_json.log", hide_waits=True)
    assert not any(
        line.startswith(("CALL robomate/await_assignment", "ok [robomate/await_assignment]"))
        for line in filtered
    )
    assert len(filtered) == len(lines) - 2


def test_codex_json_failed_call_without_error_message_shows_result_text() -> None:
    """#904: a rejected hub call carries its reason in result.content, error is null."""
    lines = _render_file(FIXTURES / "codex_json.log")
    assert (
        "ERR [robomate/submit_result] commits.0: String should match pattern '^[0-9a-fA-F]{40}$'"
    ) in lines
    # A call that does carry error.message keeps today's output.
    assert "ERR [robomate/report_progress] task is already completed" in lines


def test_codex_text_log_followed_by_json_launch_stays_readable(tmp_path: Path) -> None:
    """#790: the viewer keeps reading an older text launch, then a --json resume."""
    log = tmp_path / "codex_text_then_json.log"
    log.write_text(
        "\n".join(
            [
                "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000",
                "OpenAI Codex v0.171.0",
                "--------",
                "model: gpt-6.2-sol",
                "--------",
                "codex",
                "Text introduced the work.",
                "exec",
                "/bin/bash -lc 'text-cmd' in /home/USER/run",
                " succeeded in 5ms:",
                "text-out",
                "agent-launcher: resume (codex) pid 1001, "
                "conversation 00000000-0000-4000-8000-000000000021; launcher pid 1000",
                json.dumps(
                    {
                        "type": "thread.started",
                        "thread_id": "00000000-0000-4000-8000-000000000021",
                    }
                ),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "item_0",
                            "type": "command_execution",
                            "command": "/bin/bash -lc 'json-cmd'",
                            "aggregated_output": "json-out\n",
                            "exit_code": 0,
                            "status": "completed",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "item_1",
                            "type": "agent_message",
                            "text": "Resumed under Codex with JSON.",
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert _render_file(log) == [
        "LAUNCH start (codex) pid 1000, conversation pending; launcher pid 1000",
        "TEXT Text introduced the work.",
        "CALL exec /bin/bash -lc 'text-cmd' in /home/USER/run",
        "ok [exec: /bin/bash -lc 'text-cmd'] (5ms) text-out",
        "LAUNCH resume (codex) pid 1001, conversation "
        "00000000-0000-4000-8000-000000000021; launcher pid 1000",
        "CALL exec /bin/bash -lc 'json-cmd'",
        "ok [exec: /bin/bash -lc 'json-cmd'] json-out",
        "TEXT Resumed under Codex with JSON.",
    ]


def test_codex_json_event_flushes_buffered_text_before_it(tmp_path: Path) -> None:
    """r1-1: a mixed log without another launcher line keeps file order."""
    log = tmp_path / "codex_buffered_text_then_json.log"
    log.write_text(
        "\n".join(
            [
                "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000",
                "codex",
                "Earlier text answer.",
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "item_0",
                            "type": "agent_message",
                            "text": "JSON answer.",
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert _render_file(log) == [
        "LAUNCH start (codex) pid 1000, conversation pending; launcher pid 1000",
        "TEXT Earlier text answer.",
        "TEXT JSON answer.",
    ]


def test_codex_json_like_exec_output_is_not_treated_as_an_event(tmp_path: Path) -> None:
    """r1-1: a text-format command's output can contain a JSON event line."""
    event_line = json.dumps(
        {
            "type": "item.completed",
            "item": {"id": "item_0", "type": "agent_message", "text": "from command output"},
        }
    )
    log = tmp_path / "codex_json_in_exec_output.log"
    log.write_text(
        "\n".join(
            [
                "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000",
                "exec",
                "/bin/bash -lc 'cat event.json' in /home/USER/run",
                " succeeded in 5ms:",
                event_line,
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert _render_file(log) == [
        "LAUNCH start (codex) pid 1000, conversation pending; launcher pid 1000",
        "CALL exec /bin/bash -lc 'cat event.json' in /home/USER/run",
        f"ok [exec: /bin/bash -lc 'cat event.json'] (5ms) {event_line}",
    ]


def test_codex_json_log_sniffs_without_a_launcher_line(tmp_path: Path) -> None:
    """#790: a bare thread.started line selects the Codex JSON parser."""
    log = tmp_path / "codex_json_only.log"
    log.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "thread.started",
                        "thread_id": "00000000-0000-4000-8000-000000000021",
                    }
                ),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"id": "item_0", "type": "agent_message", "text": "Joined."},
                    }
                ),
                '{"type":"codex_future_event","value":1}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert _render_file(log) == ["TEXT Joined.", 'RAW {"type":"codex_future_event","value":1}']


def test_antigravity_fixture_expected_output() -> None:
    lines = _render_file(FIXTURES / "antigravity.log")
    assert lines == [
        "LAUNCH start (antigravity) pid 1000, conversation pending; launcher pid 1000",
        'CALL read_file {"Path": "/home/USER/.gemini/antigravity-cli/mcp/robomate/join.json"}',
        "ok [read_file] 1 lines, 823 bytes",
        'CALL call_mcp_tool {"ServerName": "robomate", '
        '"ToolName": "await_assignment", "Arguments": {}}',
        'ok [call_mcp_tool] {"release":true}',
        'CALL run_command {"CommandLine": "ls missing"}',
        "ERR [run_command] Exit code 2",
        'RAW {"event":"quota_update","quota_update":'
        '{"conversation_id":"00000000-0000-4000-8000-000000000020","remaining":12}}',
        "TEXT Completed run `20261128_7e56b1e6` as `bob`.",
        "LAUNCH bob was released by the hub, so this supervisor is finished.",
    ]
    assert not any(line[:2].isdigit() and line[2:3] == ":" for line in lines)

    filtered = _render_file(FIXTURES / "antigravity.log", hide_waits=True)
    assert not any("await_assignment" in line or '{"release":true}' in line for line in filtered)
    assert len(filtered) == len(lines) - 2


def test_devin_fixture_expected_output() -> None:
    lines = _render_file(FIXTURES / "devin.log")
    assert lines == [
        "LAUNCH start (devin) pid 1000, conversation pending; launcher pid 1000",
        "RAW Starting Devin session in workspace",
        "TEXT Checking files before editing.",
        'CALL shell {"command": "pytest"}',
        "ok 2 passed",
        "ERR AssertionError",
        'RAW {"type":"unknown_devin_event","payload":123}',
        "LAUNCH bob was released by the hub, so this supervisor is finished.",
    ]


def test_codex_parallel_exec_never_claims_command_for_ambiguous_results(tmp_path: Path) -> None:
    log = tmp_path / "codex_parallel.log"
    log.write_text(
        "\n".join(
            [
                "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000",
                "exec",
                "/bin/bash -lc 'cmd-one' in /home/USER/run/hub",
                "exec",
                "/bin/bash -lc 'cmd-two' in /home/USER/run/hub",
                "exec",
                "/bin/bash -lc 'cmd-three' in /home/USER/run/hub",
                " succeeded in 92ms:",
                '                payload.get("summary"),',
                " succeeded in 378ms:",
                "All checks passed!",
                "",
                "exec",
                "/bin/bash -lc 'cmd-four' in /home/USER/run/hub",
                "exec",
                "/bin/bash -lc 'cmd-five' in /home/USER/run/hub",
                " succeeded in 9ms:",
                "four-out",
                " succeeded in 8ms:",
                "five-out",
                "",
                " exited 1 in 20686ms:",
                "..................FFFF................................ [100%]",
                "",
                "exec",
                "/bin/bash -lc 'cmd-solo' in /home/USER/run/hub",
                " succeeded in 15ms:",
                "solo-ok",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    lines = _render_file(log)
    result_lines = [line for line in lines if line.startswith(("ok ", "ERR "))]
    assert result_lines == [
        'ok (92ms) payload.get("summary"),',
        "ok (378ms) All checks passed!",
        "ok (9ms) four-out",
        "ok (8ms) five-out",
        "ERR (exit 1, 20686ms) ..................FFFF................................ [100%]",
        "ok (15ms) solo-ok",
    ]


def test_codex_parallel_fake_result_header_never_misattributes_later_exec(tmp_path: Path) -> None:
    """r1-2: a fake result header in parallel output must not label B's result as cmd-c."""
    log = tmp_path / "codex_parallel_fake_header.log"
    log.write_text(
        "\n".join(
            [
                "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000",
                "exec",
                "/bin/bash -lc 'cmd-a' in /home/USER/work",
                "exec",
                "/bin/bash -lc 'cmd-b' in /home/USER/work",
                " succeeded in 10ms:",
                "output from a",
                " succeeded in 99ms:",
                "still output from a",
                "",
                "exec",
                "/bin/bash -lc 'cmd-c' in /home/USER/work",
                " succeeded in 20ms:",
                "real output from b",
                "",
                " succeeded in 30ms:",
                "real output from c",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    lines = _render_file(log, full=True)
    result_lines = [line for line in lines if line.startswith(("ok ", "ERR "))]
    assert not any("[exec:" in line for line in result_lines)
    joined = "\n".join(result_lines)
    assert "output from a" in joined
    assert "still output from a" in joined
    assert "real output from b" in joined
    assert "real output from c" in joined


def test_codex_blank_line_tokens_used_in_exec_output_is_preserved(tmp_path: Path) -> None:
    """r1-2: blank line + tokens used + count + text inside exec output is kept verbatim."""
    log = tmp_path / "codex_tokens_in_output.log"
    log.write_text(
        "\n".join(
            [
                "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000",
                "exec",
                "/bin/bash -lc 'cat notes.txt' in /home/USER/work",
                " succeeded in 12ms:",
                "header line",
                "",
                "tokens used",
                "123",
                "end of notes",
                "",
                "codex",
                "Done reading notes.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    lines = _render_file(log, full=True)
    assert lines == [
        "LAUNCH start (codex) pid 1000, conversation pending; launcher pid 1000",
        "CALL exec /bin/bash -lc 'cat notes.txt' in /home/USER/work",
        "ok [exec: /bin/bash -lc 'cat notes.txt'] (12ms) header line tokens used 123 end of notes",
        "TEXT Done reading notes.",
    ]


def test_codex_blank_line_banner_and_apply_patch_in_exec_output_are_preserved(
    tmp_path: Path,
) -> None:
    """r1-2: banner-like and non-patch lines after a blank line in exec output are kept."""
    banner_log = tmp_path / "codex_banner_in_output.log"
    banner_log.write_text(
        "\n".join(
            [
                "exec",
                "/bin/bash -lc 'cat report.txt' in /home/USER/work",
                " succeeded in 12ms:",
                "report contents",
                "",
                "OpenAI Codex v1.0",
                "line in report",
                "",
                "codex",
                "Read the notes.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert _render_file(banner_log, harness="codex", full=True) == [
        "CALL exec /bin/bash -lc 'cat report.txt' in /home/USER/work",
        "ok [exec: /bin/bash -lc 'cat report.txt'] (12ms) "
        "report contents OpenAI Codex v1.0 line in report",
        "TEXT Read the notes.",
    ]

    patch_text_log = tmp_path / "codex_fake_apply_patch.log"
    patch_text_log.write_text(
        "\n".join(
            [
                "exec",
                "/bin/bash -lc 'cat report.txt' in /home/USER/work",
                " succeeded in 12ms:",
                "report contents",
                "",
                "apply patch",
                "line in report",
                "",
                "codex",
                "Read the notes.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    patch_lines = _render_file(patch_text_log, harness="codex", full=True)
    joined = "\n".join(patch_lines)
    assert "report contents" in joined
    assert "apply patch" in joined
    assert "line in report" in joined
    assert "TEXT Read the notes." in patch_lines


def test_codex_output_with_header_like_lines_keeps_all_content(tmp_path: Path) -> None:
    log = tmp_path / "codex_headers_in_output.log"
    log.write_text(
        "\n".join(
            [
                "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000",
                "exec",
                "/bin/bash -lc 'cat notes.txt' in /home/USER/run/hub.robomate/hub/bob",
                " succeeded in 12ms:",
                "exec",
                "codex",
                "mcp: robomate/join started",
                " succeeded in 5ms:",
                "end of notes",
                "",
                "codex",
                "Read the notes.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    lines = _render_file(log)
    assert lines == [
        "LAUNCH start (codex) pid 1000, conversation pending; launcher pid 1000",
        "CALL exec /bin/bash -lc 'cat notes.txt' in /home/USER/run/hub.robomate/hub/bob",
        "ok [exec: /bin/bash -lc 'cat notes.txt'] (12ms) "
        "exec codex mcp: robomate/join started succeeded in 5ms: end of notes",
        "TEXT Read the notes.",
    ]


def test_codex_fake_launcher_lines_in_output_do_not_switch_harness(tmp_path: Path) -> None:
    log = tmp_path / "codex_fake_launch.log"
    log.write_text(
        "\n".join(
            [
                "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000",
                "exec",
                "/bin/bash -lc 'uv run pytest tests/test_agent_launcher.py' in /home/USER/work",
                " exited 1 in 510ms:",
                "----------------------------- Captured stderr call -----------------------------",
                "agent-launcher: start (claude-code) pid 1000, "
                "conversation 00000000-0000-4000-8000-000000000022",
                "agent-launcher: start (codex) pid 1000, conversation pending",
                "agent-launcher: resume (codex) pid 1000, "
                "conversation 00000000-0000-4000-8000-000000000010",
                "1 failed, 1 passed in 0.51s",
                "",
                "codex",
                "Investigating the test failure.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    lines = _render_file(log, full=True)
    launch_lines = [line for line in lines if line.startswith("LAUNCH ")]
    assert launch_lines == [
        "LAUNCH start (codex) pid 1000, conversation pending; launcher pid 1000",
    ]
    assert "TEXT Investigating the test failure." in lines
    assert any(
        line.startswith("ERR ") and "agent-launcher: start (claude-code)" in line for line in lines
    )


def test_codex_raw_terminal_escapes_and_bidi_controls_are_removed(tmp_path: Path) -> None:
    log = tmp_path / "codex_ansi.log"
    log.write_text(
        "\n".join(
            [
                "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000",
                "exec",
                "/bin/bash -lc 'git rebase origin/main' in /home/USER/work",
                " succeeded in 80ms:",
                "325:2026-11-23T23:40:42.0440769Z \x1b[36;1m  uv run --locked pytest "
                '-n auto -rs "${changed_tests[@]}"\x1b[0m',
                "\x1b[KSuccessfully rebased and updated refs/heads/robomate/"
                "j3010-i621/bob/621. \u202eoverride",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    lines = _render_file(log, full=True)
    joined = "\n".join(lines)
    assert "\x1b" not in joined
    assert "\u202e" not in joined
    assert "[36;1m" not in joined
    assert "[0m" not in joined
    assert "[K" not in joined
    assert "Successfully rebased and updated refs/heads/robomate/j3010-i621/bob/621." in joined
    assert "\\u202eoverride" in joined


def test_two_launches_opencode_resume_and_harness_switch(tmp_path: Path) -> None:
    # Two OpenCode launches (resume with older callID shape + interrupted end)
    resume_log = tmp_path / "resume.log"
    resume_log.write_text(
        "\n".join(
            [
                "agent-launcher: start (opencode) pid 1000, "
                "conversation ses_ID001; launcher pid 1000",
                json.dumps(
                    {
                        "type": "step_start",
                        "timestamp": 1795381635191,
                        "sessionID": "ses_ID001",
                        "part": {"type": "step-start"},
                    }
                ),
                json.dumps(
                    {
                        "type": "step_finish",
                        "timestamp": 1795381635218,
                        "sessionID": "ses_ID001",
                        "part": {"type": "step-finish"},
                    }
                ),
                "agent-launcher: harness exited (code 0); resuming (1/32) in 5 s "
                "at 2026-11-22T21:07:20+00:00",
                "agent-launcher: resume (opencode) pid 1001, "
                "conversation ses_ID001; launcher pid 1000",
                json.dumps(
                    {
                        "type": "tool_use",
                        "timestamp": 1795381659198,
                        "sessionID": "ses_ID001",
                        "part": {
                            "type": "tool",
                            "tool": "robomate_join",
                            "callID": "callID001",
                            "state": {
                                "status": "completed",
                                "input": {
                                    "takeover": True,
                                    "name": "bob",
                                    "role": "implementer",
                                },
                                "output": '{"status":"registered"}',
                                "metadata": {"truncated": False},
                                "time": {"start": 1795381658939, "end": 1795381659186},
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "step_start",
                        "timestamp": 1795474280735,
                        "sessionID": "ses_ID011",
                        "part": {"type": "step-start"},
                    }
                ),
                "agent-launcher: interrupted; stopped the harness this launcher started "
                "and launched nothing more",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    resume_lines = _render_file(resume_log)
    assert resume_lines == [
        "LAUNCH start (opencode) pid 1000, conversation ses_ID001; launcher pid 1000",
        "LAUNCH harness exited (code 0); resuming (1/32) in 5 s at 2026-11-22T21:07:20+00:00",
        "LAUNCH resume (opencode) pid 1001, conversation ses_ID001; launcher pid 1000",
        '21:07:38 CALL robomate_join {"takeover": true, "name": "bob", "role": "implementer"}',
        '21:07:39 ok [robomate_join] {"status":"registered"}',
        "LAUNCH interrupted; stopped the harness this launcher started and launched nothing more",
    ]

    # Real harness switch in one log: pre-#770 Claude Code plain text -> Codex.
    switch_log = tmp_path / "switch.log"
    switch_log.write_text(
        "\n".join(
            [
                "agent-launcher: start (claude-code) pid 1000, "
                "conversation 00000000-0000-4000-8000-000000000009; launcher pid 1000",
                "The hub has released me, so my work in this run is finished.",
                "agent-launcher: earlier log of another harness kept as "
                "/home/USER/run/charlie.1.jsonl",
                "agent-launcher: start (codex) pid 1001, conversation pending; launcher pid 1000",
                "OpenAI Codex v0.171.0",
                "--------",
                "model: gpt-6.2-sol",
                "--------",
                "codex",
                "Resumed under Codex.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert _render_file(switch_log) == [
        "LAUNCH start (claude-code) pid 1000, conversation "
        "00000000-0000-4000-8000-000000000009; launcher pid 1000",
        "RAW The hub has released me, so my work in this run is finished.",
        "LAUNCH earlier log of another harness kept as /home/USER/run/charlie.1.jsonl",
        "LAUNCH start (codex) pid 1001, conversation pending; launcher pid 1000",
        "TEXT Resumed under Codex.",
    ]

    # --harness override ignores harness switches on launch lines.
    forced = _render_file(switch_log, harness="claude-code")
    assert "RAW Resumed under Codex." in forced


def test_run_dir_tail_truncation_and_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    long_text = "x" * 500
    (logs_dir / "bob.log").write_text(
        "\n".join(
            [
                "agent-launcher: start (opencode) pid 1000, conversation ses_1; launcher pid 1000",
                '{"type":"text","timestamp":1796048151000,"part":{"type":"text","text":"first"}}',
                '{"type":"text","timestamp":1796048152000,"part":{"type":"text","text":"'
                + long_text
                + '"}}',
                '{"type":"text","timestamp":1796048153000,"part":{"type":"text","text":"last"}}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    assert VIEWER.main(["--run-dir", str(tmp_path), "bob"]) == 0
    lines = out.getvalue().splitlines()
    assert len(lines) == 4
    assert lines[2].endswith("...")
    assert len(lines[2]) < 350

    out_full = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_full)
    assert VIEWER.main(["--run-dir", str(tmp_path), "bob", "--full", "--tail", "2"]) == 0
    full_lines = out_full.getvalue().splitlines()
    assert len(full_lines) == 2
    assert long_text in full_lines[0]
    assert full_lines[1].endswith("TEXT last")

    out_zero = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_zero)
    assert VIEWER.main(["--run-dir", str(tmp_path), "bob", "--tail", "0"]) == 0
    assert out_zero.getvalue() == ""


def test_missing_file_and_invalid_agent_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    err = io.StringIO()
    monkeypatch.setattr(sys, "stderr", err)
    assert VIEWER.main([str(tmp_path / "does-not-exist.log")]) == 1
    assert "log file not found" in err.getvalue()

    with pytest.raises(SystemExit) as exc:
        VIEWER.main(["--run-dir", str(tmp_path), "../escape"])
    assert exc.value.code == 2


class _ThreadSafeBuffer(io.StringIO):
    """Thread-safe StringIO for verifying streaming --follow writes."""

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()

    def write(self, s: str) -> int:
        with self._lock:
            return super().write(s)

    def getvalue(self) -> str:
        with self._lock:
            return super().getvalue()


def test_follow_waits_for_missing_file_and_handles_half_written_line(tmp_path: Path) -> None:
    log_path = tmp_path / "logs" / "bob.log"
    out = _ThreadSafeBuffer()
    err = _ThreadSafeBuffer()
    stop = threading.Event()
    result_code: list[int] = []

    def runner() -> None:
        result_code.append(
            VIEWER.stream_log(
                log_path,
                output=out,
                err=err,
                follow=True,
                poll_interval=0.01,
                should_stop=stop.is_set,
            )
        )

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    try:
        wait_until_sync(
            lambda: "Waiting for" in err.getvalue(),
            "follower to report waiting for missing log file",
            timeout_s=LIVENESS_S,
        )
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # Write launcher line + a half-written JSON line with no trailing newline.
        with log_path.open("wb") as handle:
            handle.write(
                b"agent-launcher: start (opencode) pid 1000, "
                b"conversation ses_1; launcher pid 1000\n"
                b'{"type":"text","timestamp":1796048150995,"sessionID":"ses_ID001",'
                b'"part":{"type":"text","te'
            )

        wait_until_sync(
            lambda: "LAUNCH start (opencode)" in out.getvalue(),
            "follower to emit LAUNCH line",
            timeout_s=LIVENESS_S,
        )
        # Half-written line must NOT be emitted as RAW or partial text yet.
        assert out.getvalue().splitlines() == [
            "LAUNCH start (opencode) pid 1000, conversation ses_1; launcher pid 1000"
        ]

        # Complete the line with the remaining bytes and newline.
        with log_path.open("ab") as handle:
            handle.write(b'xt":"arrived cleanly"}}\n')

        wait_until_sync(
            lambda: "TEXT arrived cleanly" in out.getvalue(),
            "follower to emit completed line after rest arrives",
            timeout_s=LIVENESS_S,
        )
        assert out.getvalue().splitlines() == [
            "LAUNCH start (opencode) pid 1000, conversation ses_1; launcher pid 1000",
            "14:15:50 TEXT arrived cleanly",
        ]
    finally:
        stop.set()
        thread.join(timeout=LIVENESS_S)

    assert not thread.is_alive()
    assert result_code == [0]


def test_follow_with_tail_prints_last_n_then_streams_new(tmp_path: Path) -> None:
    log_path = tmp_path / "bob.log"
    log_path.write_text(
        "\n".join(
            [
                "agent-launcher: start (opencode) pid 1000, conversation ses_1; launcher pid 1000",
                '{"type":"text","timestamp":1796048151000,"part":{"type":"text","text":"one"}}',
                '{"type":"text","timestamp":1796048152000,"part":{"type":"text","text":"two"}}',
                '{"type":"text","timestamp":1796048153000,"part":{"type":"text","text":"three"}}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    out = _ThreadSafeBuffer()
    err = _ThreadSafeBuffer()
    stop = threading.Event()
    result_code: list[int] = []

    def runner() -> None:
        result_code.append(
            VIEWER.stream_log(
                log_path,
                output=out,
                err=err,
                follow=True,
                tail=2,
                poll_interval=0.01,
                should_stop=stop.is_set,
            )
        )

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    try:
        wait_until_sync(
            lambda: len(out.getvalue().splitlines()) >= 2,
            "follower to emit last 2 initial entries",
            timeout_s=LIVENESS_S,
        )
        assert out.getvalue().splitlines() == [
            "14:15:52 TEXT two",
            "14:15:53 TEXT three",
        ]
        with log_path.open("ab") as handle:
            handle.write(
                b'{"type":"text","timestamp":1796048154000,"part":{"type":"text","text":"four"}}\n'
            )
        wait_until_sync(
            lambda: "TEXT four" in out.getvalue(),
            "follower to stream appended entry",
            timeout_s=LIVENESS_S,
        )
        assert out.getvalue().splitlines() == [
            "14:15:52 TEXT two",
            "14:15:53 TEXT three",
            "14:15:54 TEXT four",
        ]
    finally:
        stop.set()
        thread.join(timeout=LIVENESS_S)

    assert not thread.is_alive()
    assert result_code == [0]


def test_claude_session_transcript_direct_and_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conv_id = "00000000-0000-4000-8000-000000000077"
    claude_dir = tmp_path / "claude-config"
    transcript = claude_dir / "projects" / "-home-user-work" / f"{conv_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        "\n".join(
            [
                json.dumps({"type": "file-history-snapshot", "messageId": "m0", "snapshot": {}}),
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": conv_id,
                        "timestamp": "2026-11-30T10:00:00.000Z",
                        "message": {"role": "user", "content": "Join robomate as bob."},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "sessionId": conv_id,
                        "timestamp": "2026-11-30T10:00:01.000Z",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "text", "text": "Joining now."},
                                {
                                    "type": "tool_use",
                                    "id": "tu_1",
                                    "name": "Bash",
                                    "input": {"command": "git status"},
                                },
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": conv_id,
                        "timestamp": "2026-11-30T10:00:02.000Z",
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "tu_1",
                                    "content": "clean",
                                    "is_error": False,
                                }
                            ],
                        },
                        "toolUseResult": {"stdout": "clean"},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    expected = [
        "10:00:00 MSG Join robomate as bob.",
        "10:00:01 TEXT Joining now.",
        '10:00:01 CALL Bash {"command": "git status"}',
        "10:00:02 ok [Bash] clean",
    ]
    # Direct path auto-detects claude-code from transcript records.
    assert _render_file(transcript) == expected

    # --transcript resolves via CLAUDE_CONFIG_DIR from a launcher-only log.
    run_log = tmp_path / "logs" / "bob.log"
    run_log.parent.mkdir(parents=True)
    run_log.write_text(
        f"agent-launcher: start (claude-code) pid 1000, "
        f"conversation {conv_id}; launcher pid 1000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    assert VIEWER.main(["--run-dir", str(tmp_path), "bob", "--transcript"]) == 0
    assert out.getvalue().splitlines() == expected


def test_invalid_utf8_bytes_decoded_with_replacement(tmp_path: Path) -> None:
    log = tmp_path / "bad_bytes.log"
    log.write_bytes(
        b"agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000\n"
        b"codex\n"
        b"bad bytes \xff\xfe here\n"
    )
    lines = _render_file(log)
    assert lines == [
        "LAUNCH start (codex) pid 1000, conversation pending; launcher pid 1000",
        "TEXT bad bytes \ufffd\ufffd here",
    ]


def test_cp1252_stdout_and_stdlib_only_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # In-process strict cp1252 TextIOWrapper (mirrors Windows console/pipe encoding).
    with (
        io.BytesIO() as buf,
        io.TextIOWrapper(buf, encoding="cp1252", errors="strict", newline="\n") as cp_out,
    ):
        monkeypatch.setattr(sys, "stdout", cp_out)
        assert VIEWER.main([str(FIXTURES / "opencode.log")]) == 0
        cp_out.flush()
        raw_bytes = buf.getvalue()
    decoded = raw_bytes.decode("cp1252")
    assert "plain red  \\u2192 done" in decoded
    assert "\x1b" not in decoded

    # Real subprocess under PYTHONIOENCODING=cp1252:strict and -S (no site-packages),
    # proving both cp1252 console safety and stdlib-only execution.
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["PYTHONIOENCODING"] = "cp1252:strict"
    completed = subprocess.run(
        [sys.executable, "-S", str(SCRIPT), str(FIXTURES / "opencode.log")],
        capture_output=True,
        text=True,
        encoding="cp1252",
        env=env,
        timeout=LIVENESS_S,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "plain red  \\u2192 done" in completed.stdout
    assert "\x1b" not in completed.stdout
    assert "[31m" not in completed.stdout


def test_malformed_json_discriminators_utc_overflow_and_blank_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """r1-1: malformed JSON field shapes, UTC overflow, and blank conversation never crash."""
    # Auto-detect sees unhashable discriminators first, then a valid Claude record.
    auto_log = tmp_path / "malformed_auto.log"
    auto_log.write_text(
        "\n".join(
            [
                '{"event": []}',
                '{"type": []}',
                '{"type": "system", "subtype": {}}',
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "0001-01-01T00:00:00+01:00",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "after overflow"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": "9999-12-31T23:59:59-01:00",
                        "message": {"role": "user", "content": [{"type": []}]},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-30T12:34:56.000Z",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "still reading"}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert _render_file(auto_log) == [
        'RAW {"event": []}',
        'RAW {"type": []}',
        'RAW {"type": "system", "subtype": {}}',
        "TEXT after overflow",
        'RAW {"type": []}',
        "12:34:56 TEXT still reading",
    ]

    # OpenCode and AntiGravity also continue after malformed non-string discriminators.
    other_log = tmp_path / "malformed_other.log"
    other_log.write_text(
        "\n".join(
            [
                "agent-launcher: start (opencode) pid 1, conversation ses_1; launcher pid 1",
                '{"type": [], "timestamp": 1796048151000}',
                '{"type": "text", "timestamp": 1796048151000, "part": {"text": "opencode ok"}}',
                "agent-launcher: start (antigravity) pid 2, conversation pending; launcher pid 1",
                '{"event": []}',
                '{"event": "step_update", "step_update": {"step_type": [], "step_index": true}}',
                '{"event": "result", "result": {"status": "SUCCESS", "response": "ag ok"}}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    other_lines = _render_file(other_log)
    assert "14:15:51 TEXT opencode ok" in other_lines
    assert "TEXT ag ok" in other_lines

    # Blank conversation line in --transcript mode returns clean exit 1, not IndexError.
    blank_conv = tmp_path / "blank_conv.log"
    blank_conv.write_text(
        "agent-launcher: start (claude-code) pid 1, conversation pending; launcher pid 1\n"
        "agent-launcher: conversation \n"
        "agent-launcher: conversation   \n",
        encoding="utf-8",
    )
    err = io.StringIO()
    monkeypatch.setattr(sys, "stderr", err)
    assert VIEWER.main([str(blank_conv), "--transcript"]) == 1
    assert "no Claude Code session transcript found" in err.getvalue()


def test_opencode_oversized_integer_timestamp_continues_without_crashing(tmp_path: Path) -> None:
    """r2-1: a 400-digit integer timestamp omits time and keeps reading subsequent lines."""
    huge_ts = "9" * 400
    log = tmp_path / "opencode_huge_ts.log"
    log.write_text(
        "\n".join(
            [
                "agent-launcher: start (opencode) pid 1, conversation ses_1; launcher pid 1",
                f'{{"type":"text","timestamp":{huge_ts},"sessionID":"ses_1",'
                '"part":{"type":"text","text":"first after huge ts"}}',
                '{"type":"text","timestamp":1796048151066,"sessionID":"ses_1",'
                '"part":{"type":"text","text":"second valid line"}}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert _render_file(log) == [
        "LAUNCH start (opencode) pid 1, conversation ses_1; launcher pid 1",
        "TEXT first after huge ts",
        "14:15:51 TEXT second valid line",
    ]


def test_codex_follow_preserves_exec_result_split_across_writes(tmp_path: Path) -> None:
    """r2-2: a Codex exec result header at EOF waits for its output instead of splitting."""
    log_path = tmp_path / "codex_split_write.log"
    log_path.write_text(
        "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000\n"
        "exec\n"
        "printf hi in /tmp\n"
        " succeeded in 1ms:\n",
        encoding="utf-8",
    )
    out = _ThreadSafeBuffer()
    err = _ThreadSafeBuffer()
    reached_eof = threading.Event()
    stop = threading.Event()
    result_code: list[int] = []

    def should_stop() -> bool:
        reached_eof.set()
        return stop.is_set()

    def runner() -> None:
        result_code.append(
            VIEWER.stream_log(
                log_path,
                output=out,
                err=err,
                follow=True,
                poll_interval=0.01,
                should_stop=should_stop,
            )
        )

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    try:
        wait_until_sync(
            reached_eof.is_set,
            "Codex follower to reach initial EOF after exec status header",
            timeout_s=LIVENESS_S,
        )
        assert out.getvalue().splitlines() == [
            "LAUNCH start (codex) pid 1000, conversation pending; launcher pid 1000",
            "CALL exec printf hi in /tmp",
        ]
        with log_path.open("ab") as handle:
            handle.write(b"hi\n\ncodex\nReady.\n")

        wait_until_sync(
            lambda: "TEXT Ready." in out.getvalue(),
            "Codex follower to emit complete exec result and following text",
            timeout_s=LIVENESS_S,
        )
        assert out.getvalue().splitlines() == [
            "LAUNCH start (codex) pid 1000, conversation pending; launcher pid 1000",
            "CALL exec printf hi in /tmp",
            "ok [exec: printf hi] (1ms) hi",
            "TEXT Ready.",
        ]
    finally:
        stop.set()
        thread.join(timeout=LIVENESS_S)

    assert not thread.is_alive()
    assert result_code == [0]


def test_codex_follow_and_tail_shows_completed_exec_result_before_later_event(
    tmp_path: Path,
) -> None:
    """r1-3: Codex --follow --tail 1 shows the completed exec result immediately."""
    log_path = tmp_path / "codex_follow.log"
    log_path.write_text(
        "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000\n"
        "exec\n"
        "printf hi in /tmp\n"
        " succeeded in 1ms:\n"
        "hi\n"
        "\n",
        encoding="utf-8",
    )
    # Non-follow --tail 1 and --follow --tail 1 must agree on the initial tail.
    assert _render_file(log_path, tail=1) == ["ok [exec: printf hi] (1ms) hi"]

    out = _ThreadSafeBuffer()
    err = _ThreadSafeBuffer()
    stop = threading.Event()
    result_code: list[int] = []

    def runner() -> None:
        result_code.append(
            VIEWER.stream_log(
                log_path,
                output=out,
                err=err,
                follow=True,
                tail=1,
                poll_interval=0.01,
                should_stop=stop.is_set,
            )
        )

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    try:
        wait_until_sync(
            lambda: len(out.getvalue().splitlines()) >= 1,
            "Codex follower to emit initial tail entry",
            timeout_s=LIVENESS_S,
        )
        assert out.getvalue().splitlines() == ["ok [exec: printf hi] (1ms) hi"]

        # A half-written physical line still waits for its newline even after
        # an earlier complete event in the same write has flushed on idle EOF.
        with log_path.open("ab") as handle:
            handle.write(b"codex\nfirst note\ncodex\npartial line")
        wait_until_sync(
            lambda: "TEXT first note" in out.getvalue(),
            "Codex follower to read through the write containing the partial line",
            timeout_s=LIVENESS_S,
        )
        assert "partial line" not in out.getvalue()

        with log_path.open("ab") as handle:
            handle.write(b" finished\n")

        wait_until_sync(
            lambda: "TEXT partial line finished" in out.getvalue(),
            "Codex follower to emit completed line after newline arrives",
            timeout_s=LIVENESS_S,
        )
        assert out.getvalue().splitlines() == [
            "ok [exec: printf hi] (1ms) hi",
            "TEXT first note",
            "TEXT partial line finished",
        ]
    finally:
        stop.set()
        thread.join(timeout=LIVENESS_S)

    assert not thread.is_alive()
    assert result_code == [0]


def test_stderr_diagnostics_sanitize_terminal_escape_sequences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """r1-4: missing-file, waiting-file, and missing-transcript stderr strip ESC sequences."""
    evil_path = tmp_path / "missing-\x1b[31mred\x1b[0m-\x1b]0;title\x07.log"

    # 1. Missing file (non-follow)
    err = io.StringIO()
    monkeypatch.setattr(sys, "stderr", err)
    assert VIEWER.main([str(evil_path)]) == 1
    msg = err.getvalue()
    assert "log file not found" in msg
    assert "\x1b" not in msg
    assert "\x07" not in msg
    assert "[31m" not in msg
    assert "0;title" not in msg

    # 2. Missing transcript
    err_tr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", err_tr)
    assert VIEWER.main([str(evil_path), "--transcript"]) == 1
    tr_msg = err_tr.getvalue()
    assert "no Claude Code session transcript found" in tr_msg
    assert "\x1b" not in tr_msg
    assert "\x07" not in tr_msg
    assert "[31m" not in tr_msg

    # 3. Waiting for missing file (--follow)
    wait_out = _ThreadSafeBuffer()
    wait_err = _ThreadSafeBuffer()
    stop = threading.Event()
    rc_box: list[int] = []

    def waiter() -> None:
        rc_box.append(
            VIEWER.stream_log(
                evil_path,
                output=wait_out,
                err=wait_err,
                follow=True,
                poll_interval=0.01,
                should_stop=stop.is_set,
            )
        )

    thread = threading.Thread(target=waiter, daemon=True)
    thread.start()
    try:
        wait_until_sync(
            lambda: "Waiting for" in wait_err.getvalue(),
            "follower to print sanitized waiting diagnostic",
            timeout_s=LIVENESS_S,
        )
    finally:
        stop.set()
        thread.join(timeout=LIVENESS_S)

    assert not thread.is_alive()
    assert rc_box == [0]
    w_msg = wait_err.getvalue()
    assert "\x1b" not in w_msg
    assert "\x07" not in w_msg
    assert "[31m" not in w_msg
    assert "0;title" not in w_msg


def test_codex_confirmed_patch_like_command_output_preserves_all_lines(tmp_path: Path) -> None:
    """r1-2: blank line + apply patch + patch: completed + output lines keeps all payload."""
    log = tmp_path / "codex_confirmed_patch_in_output.log"
    log.write_text(
        "\n".join(
            [
                "exec",
                "/bin/bash -lc 'cat report.txt' in /home/USER/work",
                " succeeded in 12ms:",
                "report contents",
                "",
                "apply patch",
                "patch: completed",
                "command output one",
                "command output two",
                "",
                "codex",
                "Read the notes.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    lines = _render_file(log, harness="codex", full=True)
    joined = "\n".join(lines)
    assert "report contents" in joined
    assert "command output one" in joined
    assert "command output two" in joined
    assert "TEXT Read the notes." in lines

    # Diff-shaped payload below apply patch + patch: completed is also preserved in --full mode.
    diff_log = tmp_path / "codex_confirmed_patch_diff_in_output.log"
    diff_log.write_text(
        "\n".join(
            [
                "exec",
                "/bin/bash -lc 'cat report.txt' in /home/USER/work",
                " succeeded in 12ms:",
                "report contents",
                "",
                "apply patch",
                "patch: completed",
                "diff --git a/f b/f",
                "--- a/f",
                "+++ b/f",
                "@@ -1 +1 @@",
                "-old payload",
                "+new payload",
                "",
                "codex",
                "Read the notes.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    diff_lines = _render_file(diff_log, harness="codex", full=True)
    diff_joined = "\n".join(diff_lines)
    assert "report contents" in diff_joined
    assert "-old payload" in diff_joined
    assert "+new payload" in diff_joined
    assert "TEXT Read the notes." in diff_lines


def test_codex_follow_internal_blank_between_writes_never_emits_raw(tmp_path: Path) -> None:
    """r2-2: EOF after an internal blank line must not split second paragraph into RAW."""
    # (a) Short producer pause (within idle_flush_s): both paragraphs stay in one ok entry.
    short_log = tmp_path / "codex_internal_blank_short.log"
    short_log.write_text(
        "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000\n"
        "exec\n"
        "printf 'first\\n\\nsecond\\n' in /tmp\n"
        " succeeded in 1ms:\n"
        "first paragraph\n"
        "\n",
        encoding="utf-8",
    )
    out = _ThreadSafeBuffer()
    err = _ThreadSafeBuffer()
    reached_eof = threading.Event()
    stop = threading.Event()
    rc_box: list[int] = []

    def should_stop() -> bool:
        reached_eof.set()
        return stop.is_set()

    def run_short() -> None:
        rc_box.append(
            VIEWER.stream_log(
                short_log,
                output=out,
                err=err,
                follow=True,
                poll_interval=0.01,
                idle_flush_s=LIVENESS_S,
                should_stop=should_stop,
            )
        )

    thread = threading.Thread(target=run_short, daemon=True)
    thread.start()
    try:
        wait_until_sync(
            reached_eof.is_set,
            "Codex follower to reach EOF after internal blank line",
            timeout_s=LIVENESS_S,
        )
        assert out.getvalue().splitlines() == [
            "LAUNCH start (codex) pid 1000, conversation pending; launcher pid 1000",
            "CALL exec printf 'first\\n\\nsecond\\n' in /tmp",
        ]
        with short_log.open("ab") as handle:
            handle.write(b"second paragraph\n\ncodex\nReady.\n")

        wait_until_sync(
            lambda: "first paragraph second paragraph" in out.getvalue(),
            "Codex follower to emit unified exec result when codex header arrives",
            timeout_s=LIVENESS_S,
        )
    finally:
        stop.set()
        thread.join(timeout=LIVENESS_S)

    assert not thread.is_alive()
    assert rc_box == [0]
    assert out.getvalue().splitlines() == [
        "LAUNCH start (codex) pid 1000, conversation pending; launcher pid 1000",
        "CALL exec printf 'first\\n\\nsecond\\n' in /tmp",
        "ok [exec: printf 'first\\n\\nsecond\\n'] (1ms) first paragraph second paragraph",
        "TEXT Ready.",
    ]

    # (b) Long producer pause (exceeding idle_flush_s): continuation still stays ok, not RAW.
    long_log = tmp_path / "codex_internal_blank_long.log"
    long_log.write_text(
        "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000\n"
        "exec\n"
        "printf 'first\\n\\nsecond\\n' in /tmp\n"
        " succeeded in 1ms:\n"
        "first paragraph\n"
        "\n",
        encoding="utf-8",
    )
    out2 = _ThreadSafeBuffer()
    err2 = _ThreadSafeBuffer()
    stop2 = threading.Event()
    rc_box2: list[int] = []

    def run_long() -> None:
        rc_box2.append(
            VIEWER.stream_log(
                long_log,
                output=out2,
                err=err2,
                follow=True,
                poll_interval=0.01,
                idle_flush_s=0.02,
                should_stop=stop2.is_set,
            )
        )

    thread2 = threading.Thread(target=run_long, daemon=True)
    thread2.start()
    try:
        wait_until_sync(
            lambda: "first paragraph" in out2.getvalue(),
            "Codex follower to settle first paragraph after idle window",
            timeout_s=LIVENESS_S,
        )
        with long_log.open("ab") as handle:
            handle.write(b"second paragraph\n\ncodex\nReady.\n")

        wait_until_sync(
            lambda: "TEXT Ready." in out2.getvalue(),
            "Codex follower to emit continuation paragraph and Ready text",
            timeout_s=LIVENESS_S,
        )
        lines2 = out2.getvalue().splitlines()
        assert not any(line.startswith("RAW ") for line in lines2)
        assert lines2 == [
            "LAUNCH start (codex) pid 1000, conversation pending; launcher pid 1000",
            "CALL exec printf 'first\\n\\nsecond\\n' in /tmp",
            "ok [exec: printf 'first\\n\\nsecond\\n'] (1ms) first paragraph",
            "ok [exec: printf 'first\\n\\nsecond\\n'] second paragraph",
            "TEXT Ready.",
        ]
    finally:
        stop2.set()
        thread2.join(timeout=LIVENESS_S)

    assert not thread2.is_alive()
    assert rc_box2 == [0]


def test_codex_follow_single_newline_tail_and_ctrl_c_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """r1-3 / r2-2: single-newline quiet Codex result appears in --follow --tail 1 and on Ctrl-C."""
    log_path = tmp_path / "codex_single_nl.log"
    log_path.write_text(
        "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000\n"
        "exec\n"
        "printf hi in /tmp\n"
        " succeeded in 1ms:\n"
        "hi\n",
        encoding="utf-8",
    )

    # 1. Idle settle prints the completed ok result (not the older CALL).
    out = _ThreadSafeBuffer()
    err = _ThreadSafeBuffer()
    stop = threading.Event()
    rc_box: list[int] = []

    def runner() -> None:
        rc_box.append(
            VIEWER.stream_log(
                log_path,
                output=out,
                err=err,
                follow=True,
                tail=1,
                poll_interval=0.01,
                idle_flush_s=0.02,
                should_stop=stop.is_set,
            )
        )

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    try:
        wait_until_sync(
            lambda: len(out.getvalue().splitlines()) >= 1,
            "Codex follower to settle single-newline result in tail",
            timeout_s=LIVENESS_S,
        )
        assert out.getvalue().splitlines() == ["ok [exec: printf hi] (1ms) hi"]
    finally:
        stop.set()
        thread.join(timeout=LIVENESS_S)

    assert not thread.is_alive()
    assert rc_box == [0]

    # 2. Ordinary Ctrl-C (KeyboardInterrupt) through main() flushes buffered result in tail.
    cli_out = io.StringIO()
    cli_err = io.StringIO()
    monkeypatch.setattr(sys, "stdout", cli_out)
    monkeypatch.setattr(sys, "stderr", cli_err)

    def interrupt_sleep(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(VIEWER.time, "sleep", interrupt_sleep)
    assert VIEWER.main(["--follow", "--tail", "1", str(log_path)]) == 0
    assert cli_out.getvalue().splitlines() == ["ok [exec: printf hi] (1ms) hi"]


def test_codex_follow_tail_zero_preserves_events_appended_during_settle_window(
    tmp_path: Path,
) -> None:
    """r4-1: events appended after first EOF must not be evicted by --tail 0 during settle."""
    initial = (
        "agent-launcher: start (codex) pid 1000, conversation pending; launcher pid 1000\n"
        "exec\n"
        "printf hi in /tmp\n"
        " succeeded in 1ms:\n"
        "hi\n"
    )
    appended = (
        b"\nmcp: robomate/report_progress started\nmcp: robomate/report_progress (completed)\n"
    )

    # 1. --tail 0: prints ONLY the two post-EOF MCP events, even during the settle window.
    log_zero = tmp_path / "codex_tail_zero.log"
    log_zero.write_text(initial, encoding="utf-8")
    out0 = _ThreadSafeBuffer()
    err0 = _ThreadSafeBuffer()
    eof_calls_zero = 0

    def should_stop_zero() -> bool:
        nonlocal eof_calls_zero
        eof_calls_zero += 1
        if eof_calls_zero == 1:
            with log_zero.open("ab") as handle:
                handle.write(appended)
            return False
        # Second EOF occurs after the appended bytes have been fully read.
        return True

    assert (
        VIEWER.stream_log(
            log_zero,
            output=out0,
            err=err0,
            follow=True,
            tail=0,
            poll_interval=0.01,
            idle_flush_s=LIVENESS_S,
            should_stop=should_stop_zero,
        )
        == 0
    )
    assert out0.getvalue().splitlines() == [
        "CALL robomate/report_progress",
        "ok [robomate/report_progress] completed",
    ]

    # 2. --tail 1: prints the 1 historical ok result followed by both post-EOF MCP events.
    log_one = tmp_path / "codex_tail_one.log"
    log_one.write_text(initial, encoding="utf-8")
    out1 = _ThreadSafeBuffer()
    err1 = _ThreadSafeBuffer()
    eof_calls_one = 0

    def should_stop_one() -> bool:
        nonlocal eof_calls_one
        eof_calls_one += 1
        if eof_calls_one == 1:
            with log_one.open("ab") as handle:
                handle.write(appended)
            return False
        return True

    assert (
        VIEWER.stream_log(
            log_one,
            output=out1,
            err=err1,
            follow=True,
            tail=1,
            poll_interval=0.01,
            idle_flush_s=LIVENESS_S,
            should_stop=should_stop_one,
        )
        == 0
    )
    assert out1.getvalue().splitlines() == [
        "ok [exec: printf hi] (1ms) hi",
        "CALL robomate/report_progress",
        "ok [robomate/report_progress] completed",
    ]
