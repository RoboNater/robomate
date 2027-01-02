"""The joined agents' launcher: start, resume, ask and Denise's doctor entry (#247).

The fake harness stands in for each CLI here
too, extended to record its working directory and to stay running until a
test kills it. The hub is a reader whose answers each test scripts; its
`read()` is the real bearer-only parser. The hub's checkout is a git checkout
with legacy state, so `--hub <checkout>` finds the state directory and
`sessions/` locally, and its URL answers nothing: no test needs HTTP.
"""

from __future__ import annotations

import _thread
import argparse
import ast
import importlib.util
import io
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import traceback
from collections.abc import Callable, Mapping
from contextlib import redirect_stderr, redirect_stdout, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import fake_harness
import pytest
from agent_hub_common import discovery, registry
from agent_hub_common.launcher_observations import permission_diagnostic
from fake_harness import (
    CODEX_TEXT_ID_LINE,
    ID_LINES,
    IDS,
    SUPERVISED_MAX_RESUMES,
    attempts,
    bounded,
    exit_codes,
    live_own_pids,
)
from timing import LIVENESS_S, wait_until_sync

# One shared autouse fixture (fake_harness.py), re-exported here by alias so
# ruff does not treat the pytest fixture as an unused import (#464 r1-3).
fake_supervision = fake_harness.fake_supervision

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("launcher_cli", ROOT / "scripts/agent-launcher.py")
assert SPEC and SPEC.loader
CLI = importlib.util.module_from_spec(SPEC)
sys.modules["launcher_cli"] = CLI
SPEC.loader.exec_module(CLI)
LAUNCHER = CLI.common
WORKER = sys.modules["agent_worker"]
RECOVERY = importlib.import_module("agent_recovery")

HUB = "hub-1"
RUN = "20261109_abcdef12"
WORKFLOW = "wf-1"
HARNESSES = ("claude-code", "codex", "opencode", "antigravity", "devin")


def test_identity_prepares_agent_directories_with_agent_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path, int]] = []
    original = Path.mkdir

    def mkdir(path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
        calls.append((path, mode))
        original(path, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(CLI, "agent_dir_mode", lambda: 0o755)
    monkeypatch.setattr(Path, "mkdir", mkdir)
    lane = tmp_path / "lane"
    cache = tmp_path / "cache-parent" / "cache"
    CLI.Identity("codex", lane_tmp=lane, uv_cache=cache).prepare()
    assert calls == [(lane, 0o755), (cache.parent, 0o755), (cache, 0o755)]


def assert_streaming_claude_argv(
    argv: list[str], *, session: str | None = None, resume: str | None = None
) -> None:
    """#770: Claude Code streams one JSON event per line, and ``-p`` still takes the prompt."""

    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert "--verbose" in argv
    assert argv[-2] == "-p"
    if session is not None:
        assert argv[argv.index("--session-id") + 1] == session
    if resume is not None:
        assert argv[argv.index("--resume") + 1] == resume


REAL_SANDBOX_PREFLIGHT = CLI.sandbox_preflight


@pytest.fixture(autouse=True)
def stub_sandbox_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(CLI, "sandbox_preflight", lambda *args, **kwargs: None)


def test_sandbox_preflight_runs_required_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    monkeypatch.setattr(CLI.sys, "platform", "linux")
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(CLI.subprocess, "run", run)
    CLI.sandbox_preflight("claude-code")
    CLI.sandbox_preflight("codex")
    CLI.sandbox_preflight("opencode")
    assert [call[-1] for call in calls] == ["--claude", "--codex"]


def test_sandbox_preflight_refuses_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    monkeypatch.setattr(CLI.sys, "platform", "linux")
    monkeypatch.setattr(
        CLI.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 1, "", "denied")
    )
    with pytest.raises(CLI.Usage, match="denied.*linux-sandbox-grants"):
        CLI.sandbox_preflight("codex")


def test_headless_policy_replaces_inherited_external_rules(tmp_path: Path) -> None:
    from opencode_headless import policy  # type: ignore[import-not-found]

    root = tmp_path / "allowed"
    inherited: dict[str, Any] = {
        "agent": {
            "build": {
                "variant": "high",
                "permission": {
                    "external_directory": {"/broader/*": "allow"},
                    "*": "allow",
                    "bash": {"rm *": "deny"},
                },
            }
        },
        "mcp": {"robomate": {"enabled": True}},
    }
    agent = policy(inherited, [root], "unique")["agent"]["unique"]
    assert agent["variant"] == "high"
    assert list(agent["permission"])[-1] == "external_directory"
    assert agent["permission"]["bash"] == {"rm *": "deny"}
    assert agent["permission"]["external_directory"] == {
        "*": "deny",
        root.as_posix() + "/*": "allow",
    }
    assert "/broader/*" in inherited["agent"]["build"]["permission"]["external_directory"]


def test_opencode_token_deny_preserves_inherited_read_precedence(tmp_path: Path) -> None:
    from opencode_headless import policy

    token_dir = tmp_path / ".robomate"
    config = {
        "agent": {
            "build": {
                "permission": {
                    "read": {"*": "allow", ".robomate/*": "allow"},
                    "*": "deny",
                    "r?ad": {"public/*": "allow"},
                    "READ": {"public/private/*": "deny"},
                }
            }
        }
    }
    permission = policy(config, [tmp_path, token_dir], "unique", token_dir=token_dir)["agent"][
        "unique"
    ]["permission"]
    assert list(permission["read"].items()) == [
        ("*", "deny"),
        ("public/*", "allow"),
        *([("public/private/*", "deny")] if os.name == "nt" else []),
        (token_dir.as_posix(), "deny"),
        (token_dir.as_posix() + "/*", "deny"),
        (".robomate", "deny"),
        (".robomate/*", "deny"),
    ]
    assert permission["external_directory"][token_dir.as_posix() + "/*"] == "deny"


def test_opencode_roots_use_git_common_dir_without_broadening_missing_metadata(
    tmp_path: Path,
) -> None:
    from opencode_headless import allowed_roots

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")
    git(
        checkout,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-qm",
        "base",
    )
    worktree = tmp_path / "worktree"
    git(checkout, "worktree", "add", "--detach", str(worktree))
    lane_tmp = tmp_path / "lane" / "tmp"
    roots = allowed_roots(worktree, checkout, lane_tmp)
    assert roots == [
        worktree.resolve(),
        checkout.resolve(),
        (checkout / ".git").resolve(),
        lane_tmp.resolve(),
    ]
    assert allowed_roots(worktree, None, None) == [
        worktree.resolve(),
        (checkout / ".git").resolve(),
    ]
    assert tmp_path not in roots
    assert allowed_roots(worktree, worktree, worktree).count(worktree.resolve()) == 1
    # #796: when the lane tmp moves, its uv cache can stay in the run directory.
    uv_cache = tmp_path / "run" / "tmp" / "bob" / "uv-cache"
    roots = allowed_roots(worktree, checkout, lane_tmp, uv_cache)
    assert roots[-2:] == [lane_tmp.resolve(), uv_cache.resolve()]


def test_opencode_start_and_resume_preserve_config_with_distinct_policies(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_harness("opencode", monkeypatch)
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    inherited: dict[str, Any] = {
        "agent": {
            "build": {
                "variant": "high",
                "permission": {
                    "external_directory": {"/too-broad/*": "allow"},
                    "*": "allow",
                },
            }
        },
        "mcp": {"custom": {"enabled": False}},
        "plugin": ["file:///existing.mjs"],
    }
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps(inherited))
    monkeypatch.setenv("FAKE_OPENCODE_CONFIG", json.dumps(inherited))
    lane_tmp = area["root"] / "assigned tmp"
    token_dir = area["state"].resolve()
    detached = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released")]}
    hub = FakeHub(after_launches(area, detached, detached, released))
    assert (
        invoke(
            start_words(area, "bob", "implementer", "opencode", "--lane-tmp-dir", str(lane_tmp)),
            programs=programs(area),
            reader=hub,
            workspace=workspace_of(area),
        )
        == 0
    )
    names = []
    for launch in launches(area):
        argv = launch["argv"]
        assert "--auto" not in argv
        name = argv[argv.index("--agent") + 1]
        names.append(name)
        content = json.loads(launch["env"]["OPENCODE_CONFIG_CONTENT"])
        assert content["mcp"] == inherited["mcp"]
        assert "file:///existing.mjs" in content["plugin"]
        assert any(p.endswith("/permission-events.mjs") for p in content["plugin"])
        assert content["agent"][name]["variant"] == "high"
        permission = content["agent"][name]["permission"]
        rules = permission["external_directory"]
        assert rules["*"] == "deny" and "/too-broad/*" not in rules
        assert rules[area["worktree"].as_posix() + "/*"] == "allow"
        assert rules[area["checkout"].as_posix() + "/*"] == "allow"
        assert rules[lane_tmp.as_posix() + "/*"] == "allow"
        assert list(rules.items())[-1] == (token_dir.as_posix() + "/*", "deny")
        read_dir = "../" + token_dir.relative_to(area["root"].resolve()).as_posix()
        assert permission["read"][read_dir] == "deny"
        assert permission["read"][read_dir + "/*"] == "deny"
        assert launch["cwd"] == launch["env"]["PWD"] == str(area["worktree"])
    assert len(names) == len(set(names)) == 2
    saved = CLI.saved_identity(rows(area)[0], "opencode", "", "")
    assert saved.lane_tmp == lane_tmp


@pytest.mark.parametrize("failure", ["invalid", "exit"])
def test_opencode_probe_reports_configuration_failure(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    use_harness("opencode", monkeypatch)
    monkeypatch.setenv(
        "FAKE_OPENCODE_INVALID" if failure == "invalid" else "FAKE_OPENCODE_EXIT",
        "{bad" if failure == "invalid" else "1",
    )
    hub = FakeHub(after_launches(area, {"workflow": workflow(), "agents": [agent_row()]}))
    assert (
        invoke(
            start_words(area, "bob", "implementer", "opencode"),
            programs=programs(area),
            reader=hub,
            workspace=workspace_of(area),
        )
        == LAUNCHER.EXIT_CANNOT_RESUME
    )
    error = capsys.readouterr().err
    expected = "returned invalid JSON (4 bytes)" if failure == "invalid" else "could not be read"
    assert expected in error
    assert "configuration failure" in error
    assert "hub reachability" not in error


@pytest.mark.parametrize("system_cache", [False, True])
def test_ambient_uv_cache_never_grants_its_parent(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    system_cache: bool,
) -> None:
    import tempfile

    cache = (
        Path(tempfile.gettempdir()) if system_cache else area["root"] / "unrelated"
    ) / "uv-cache"
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    hub = FakeHub(
        after_launches(
            area,
            {"workflow": workflow(), "agents": [agent_row()]},
            {"workflow": workflow(), "agents": [agent_row("released")]},
        )
    )
    assert (
        invoke(
            start_words(area, "bob", "implementer", "opencode"),
            programs=programs(area),
            reader=hub,
            workspace=workspace_of(area),
        )
        == 0
    )
    launch = launches(area)[0]
    content = json.loads(launch["env"]["OPENCODE_CONFIG_CONTENT"])
    name = launch["argv"][launch["argv"].index("--agent") + 1]
    rules = content["agent"][name]["permission"]["external_directory"]
    assert cache.parent.resolve().as_posix() + "/*" not in rules


def test_permission_trace_is_incremental_and_matches_session_request(tmp_path: Path) -> None:
    from permission_trace import PermissionTrace  # type: ignore[import-not-found]

    path = tmp_path / "trace"
    path.touch()
    observer = PermissionTrace(path, "launch")

    def append(**fields: Any) -> None:
        with path.open("a") as stream:
            stream.write(
                json.dumps({"launch_id": "launch", "session": "s", "request": "r", **fields}) + "\n"
            )

    append(type="permission.asked", permission="external_directory", patterns=["/path/\x1b[31m*"])
    assert observer.read() and len(observer.pending) == 1
    append(type="permission.replied", session="other")
    append(type="permission.replied", request="other")
    append(type="permission.replied", launch_id="old")
    with path.open("a") as stream:
        stream.write('malformed\n{"type":')
    assert not observer.read() and len(observer.pending) == 1
    with path.open("a") as stream:
        stream.write("null}\n")
    append(type="permission.replied")
    assert observer.read() and not observer.pending
    append(type="permission.asked", permission="external_directory", patterns=["/path/*"])
    assert observer.read() and observer.pending
    path.write_text("")
    assert observer.read() and not observer.pending
    append(type="permission.asked", launch_id="stale", permission="external_directory", patterns=[])
    assert not observer.read()


@pytest.mark.parametrize("probe", ["config", "git"])
def test_opencode_probe_timeouts_have_clear_fail_closed_messages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probe: str,
) -> None:
    from opencode_headless import OpenCodeConfigError, allowed_roots, prepare

    def timeout(command: list[str], **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    expected = "OpenCode effective configuration" if probe == "config" else "Git common-directory"
    with pytest.raises(
        OpenCodeConfigError if probe == "config" else ValueError,
        match=expected + " probe failed or timed out",
    ):
        if probe == "config":
            prepare(["opencode", "run"], {}, tmp_path, tmp_path / "journal")
        else:
            allowed_roots(tmp_path, None, None)


def test_permission_publisher_throttles_and_recovers_transient_replace_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_hub_common import launcher_observations as observations

    now = [0.0]
    errors: list[str] = []
    publisher = observations.ObservationPublisher(
        tmp_path, "bob", errors.append, clock=lambda: now[0]
    )
    pending = {"pending": [{"request": "r"}]}
    publisher.publish({"pending": []})
    assert not list(tmp_path.iterdir())
    original = os.replace
    attempts = []

    def locked(source: str, target: Path) -> None:
        attempts.append(now[0])
        raise PermissionError("sharing violation")

    monkeypatch.setattr(os, "replace", locked)
    for tick in (0.0, 0.2, 0.4, 1.0, 1.2, 2.0):
        now[0] = tick
        publisher.publish(pending)
    assert attempts == [0.0, 1.0, 2.0]
    assert len(errors) == 1
    assert not list(tmp_path.iterdir())  # temporary replace files are removed on failure
    monkeypatch.setattr(os, "replace", original)
    now[0] = 3.0
    publisher.publish(pending)
    snapshot = tmp_path / "bob.permission.json"
    assert json.loads(snapshot.read_text())["pending"] == pending["pending"]
    before = snapshot.read_bytes()
    now[0] = 3.2
    publisher.publish(pending)
    assert snapshot.read_bytes() == before
    publisher.publish({"pending": []})
    assert json.loads(snapshot.read_text())["pending"] == []
    before = snapshot.read_bytes()
    now[0] = 9.0
    publisher.publish({"pending": []})
    assert snapshot.read_bytes() == before
    publisher.close()
    assert "pending" not in json.loads(snapshot.read_text())


@pytest.mark.parametrize("supported", [False, True])
def test_claude_headless_permission_prompts_capability(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    supported: bool,
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_HELP", "--permission-prompts <mode>" if supported else "")
    hub = FakeHub(
        after_launches(
            area,
            {"workflow": workflow(), "agents": [agent_row()]},
            {"workflow": workflow(), "agents": [agent_row("released")]},
        )
    )
    assert (
        invoke(
            start_words(
                area,
                "bob",
                "implementer",
                "claude-code",
                "--harness-version",
                "2.1.325" if supported else "2.1.100",
            ),
            programs=programs(area),
            reader=hub,
            workspace=workspace_of(area),
        )
        == 0
    )
    argv = launches(area)[0]["argv"]
    assert ("--permission-prompts" in argv) == supported
    if supported:
        assert argv[argv.index("--permission-prompts") + 1] == "none"
    assert argv[argv.index("--permission-mode") + 1] == "auto"


def test_claude_code_start_and_resume_stream_their_output(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#770: both launches print stream-json events, and the prompt stays the -p word."""

    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0"]))
    active = {"workflow": workflow(), "agents": [agent_row(context="c1")]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, active, active, released))

    assert (
        invoke(
            start_words(area, "bob", "implementer", "claude-code"),
            programs=programs(area),
            reader=hub,
            workspace=workspace_of(area),
        )
        == 0
    )

    first, second = launches(area)
    conversation = first["argv"][first["argv"].index("--session-id") + 1]
    assert_streaming_claude_argv(first["argv"], session=conversation)
    assert first["argv"][-1].startswith("Join robomate as bob, implementer.")
    assert_streaming_claude_argv(second["argv"], resume=conversation)
    assert second["argv"][-1] == CLI.continuation("bob", "implementer", joined=True)


def test_codex_start_and_resume_print_json_events_and_keep_prompt_on_stdin(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#790: both codex exec launches use --json, and the prompt stays on stdin."""

    use_harness("codex", monkeypatch)
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0"]))
    active = {"workflow": workflow(), "agents": [agent_row(context="c1")]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, active, active, released))

    assert (
        invoke(
            start_words(area, "bob", "implementer", "codex"),
            programs=programs(area),
            reader=hub,
            workspace=workspace_of(area),
        )
        == 0
    )

    first, second = launches(area)
    assert "--json" in first["argv"] and "--json" in second["argv"]
    assert first["argv"][-1] == "-" and second["argv"][-1] == "-"
    assert first["stdin"].startswith("Join robomate as bob, implementer.")
    assert second["stdin"] == CLI.continuation("bob", "implementer", joined=True)
    assert "resume" in second["argv"] and IDS["codex"] in second["argv"]
    # The start's thread.started JSON event supplied the exact conversation ID.
    conversation_rows = [row for row in rows(area) if row["event"] == "conversation"]
    assert conversation_rows[-1]["conversation_id"] == IDS["codex"]


def test_codex_conversation_id_accepts_text_and_json_output() -> None:
    """#790: older text logs keep working while --json supplies thread.started."""

    assert LAUNCHER.conversation_in("codex", CODEX_TEXT_ID_LINE) == IDS["codex"]
    assert LAUNCHER.conversation_in("codex", ID_LINES["codex"]) == IDS["codex"]
    assert (
        LAUNCHER.conversation_in("codex", '{"type":"thread.started","thread_id":"thread-name"}')
        is None
    )


def test_hanging_opencode_reports_pending_before_exit(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_harness("opencode", monkeypatch)
    monkeypatch.setenv("FAKE_PLAN", '["hang"]')
    monkeypatch.setenv("FAKE_PERMISSION_ASK", "1")
    detached = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released")]}
    hub = FakeHub(after_launches(area, detached, released))
    errors: list[str] = []
    from agent_hub_common.discovery import HubEndpoint
    from robomate import cli as status_cli

    status = {
        "hub_id": HUB,
        "workflow": workflow(headline="work"),
        "repo_root": str(area["checkout"]),
        "url": "http://hub.test",
        "origin": "o/r",
        "forge": "github",
        "default_branch": "main",
        "orchestrator": None,
        "agents": [
            {
                "name": "bob",
                "harness": "opencode",
                "model": "test",
                "status": "busy",
                "alive": True,
                "stalled": True,
                "activity": {},
                "current_task": "task",
            }
        ],
        "tasks": [],
        "pending_questions": [],
    }
    monkeypatch.setattr(
        status_cli, "find_hub", lambda *a, **kw: HubEndpoint("http://hub.test", "t")
    )
    monkeypatch.setattr(status_cli, "_rpc", lambda *a, **kw: status)
    monkeypatch.setattr(
        status_cli, "_hub_location", lambda *a: (area["state"], area["state"] / "token")
    )

    def inspect_and_kill() -> None:
        pid_file = area["harness_dir"] / "pid"
        pid = None
        try:
            wait_until_sync(pid_file.exists, "the fake harness starts")
            pid = int(wait_until_sync(lambda: pid_file.read_text(), "its pid"))
            diagnostic = wait_until_sync(
                lambda: permission_diagnostic(area["sessions"], "bob", HUB, WORKFLOW),
                "the live permission diagnostic",
            )
            assert (
                diagnostic == "opencode permission ask pending: external_directory /outside/path/*"
            )
            output = io.StringIO()
            with redirect_stdout(output):
                status_cli._status(False, None)
            assert f"STALLED — {diagnostic}" in output.getvalue()
            assert any(
                row["event"] == "permission_observation" and row["pending"] for row in rows(area)
            )
            trace_path = next(area["sessions"].glob("permission-*.jsonl"))
            launch_id = trace_path.stem.removeprefix("permission-")

            def reply(session: str, request: str) -> None:
                with trace_path.open("a") as stream:
                    stream.write(
                        json.dumps(
                            {
                                "launch_id": launch_id,
                                "type": "permission.replied",
                                "session": session,
                                "request": request,
                            }
                        )
                        + "\n"
                    )

            snapshot = area["sessions"] / "bob.permission.json"

            def observed() -> float:
                # The publisher replaces this file atomically; Windows can deny
                # a read that lands during the replace (the viewer retries).
                try:
                    return float(json.loads(snapshot.read_text())["observed_at"])
                except OSError:
                    return 0.0

            before = wait_until_sync(observed, "the permission snapshot is readable")
            reply("unrelated", "per_1")
            reply("ses_7Fa9b2C", "unrelated")
            wait_until_sync(
                lambda: observed() > before,
                "the observer reads unrelated replies",
            )
            assert permission_diagnostic(area["sessions"], "bob", HUB, WORKFLOW) == diagnostic
            reply("ses_7Fa9b2C", "per_1")
            wait_until_sync(
                lambda: not permission_diagnostic(area["sessions"], "bob", HUB, WORKFLOW),
                "the matching reply clears the diagnostic",
            )
        except BaseException:
            errors.append(traceback.format_exc())
        finally:
            if pid is not None:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass  # POSIX: the harness already exited.
                except OSError:
                    errors.append(traceback.format_exc())

    inspector = threading.Thread(target=inspect_and_kill)
    inspector.start()
    try:
        assert (
            invoke(
                start_words(area, "bob", "implementer", "opencode"),
                programs=programs(area),
                reader=hub,
                workspace=workspace_of(area),
            )
            == 0
        )
    finally:
        inspector.join()
    assert not errors, "\n\n".join(errors)
    assert permission_diagnostic(area["sessions"], "bob", HUB, WORKFLOW) is None
    assert not list(area["sessions"].glob("permission-*.jsonl"))


FAKE_HARNESS = (
    """\
import json, os, shutil, stat, sys, time
"""
    + fake_harness.CHILD_PID_RECORD
    + """\
argv = sys.argv[1:]
if argv == ["--help"]:
    print(os.environ.get("FAKE_CLAUDE_HELP", ""))
    sys.exit(0)
if argv == ["--version"]:
    print(os.environ.get("FAKE_OPENCODE_VERSION", "1.19.5"))
    sys.exit(0)
if argv == ["login", "--status"]:
    sys.exit(int(os.environ.get("FAKE_AGY_LOGIN_EXIT", "0")))
if argv[:1] == ["auth"]:
    import sqlite3
    from pathlib import Path

    data = Path(os.environ.get("XDG_DATA_HOME", ""))
    action = argv[1]
    record = {"argv": argv, "data_home": str(data)}
    if action == "export":
        payload = [
            {"id": "cred_synthetic", "integration_id": "provider", "value": "synthetic-secret"}
        ]
        if len(argv) > 3:
            payload = [item for item in payload if item["integration_id"] == argv[3]]
        print(json.dumps(payload))
    elif action == "import":
        payload = json.load(sys.stdin)
        marker = data.with_name(data.name + ".cleanup.json")
        record["marker_before_import"] = json.loads(marker.read_text(encoding="utf-8"))
        record["mode"] = stat.S_IMODE(data.stat().st_mode)
        record["marker_mode"] = stat.S_IMODE(marker.stat().st_mode)
        db = data / "opencode" / "opencode.db"
        db.parent.mkdir()
        with sqlite3.connect(db) as connection:
            connection.execute("CREATE TABLE credential (id TEXT, integration_id TEXT, value TEXT)")
            connection.executemany(
                "INSERT INTO credential VALUES (:id, :integration_id, :value)", payload
            )
        record["providers"] = [row["integration_id"] for row in payload]
    elif action == "logout":
        marker = data.with_name(data.name + ".cleanup.json")
        record["credential_ids"] = json.loads(marker.read_text(encoding="utf-8"))["credential_ids"]
    with open(os.environ["FAKE_AUTH_LOG"], "a", encoding="utf-8") as stream:
        print(json.dumps(record), file=stream)
    sys.exit(int(os.environ.get("FAKE_AUTH_IMPORT_EXIT", "0")) if action == "import" else 0)
if argv[:2] == ["debug", "agents"]:
    raw_agents = os.environ.get("FAKE_OPENCODE_AGENTS")
    if raw_agents is None:
        sys.exit(1)
    print(raw_agents)
    sys.exit(0)
if argv[:2] == ["debug", "config"]:
    if os.environ.get("FAKE_OPENCODE_EXIT"):
        sys.exit(1)
    raw = os.environ.get("FAKE_OPENCODE_INVALID")
    if raw is None:
        config = json.loads(os.environ.get("FAKE_OPENCODE_CONFIG", "{}"))
        if isinstance(config, dict):
            config["provider"] = {"catalog": "x" * 100_000}
        if os.environ.get("FAKE_POST_RUN_REPORT") and not os.environ.get("FAKE_IGNORE_MCP_OFF"):
            overlay = json.loads(os.environ.get("OPENCODE_CONFIG_CONTENT", "{}"))
            if isinstance(config, list):
                config.append({"info": overlay})
            elif "mcp" in overlay:
                config.setdefault("mcp", {}).update(overlay["mcp"])
        raw = json.dumps(config)
    data = raw.encode("utf-8")
    if stat.S_ISFIFO(os.fstat(1).st_mode):
        data = data[:65_536]
    sys.stdout.buffer.write(data)
    sys.exit(0)
if argv[:1] == ["models"]:
    data_home = os.environ.get("XDG_DATA_HOME", "")
    config_home = os.environ.get("XDG_CONFIG_HOME", "")
    isolated = (
        "--standalone" in argv
        and bool(data_home)
        and (
            os.path.basename(data_home).startswith("robomate-doctor-")
            or os.path.dirname(data_home) == os.path.dirname(config_home)
            and os.path.basename(data_home) == "data"
        )
        and os.path.basename(config_home) == "config"
    )
    probe = {
        "argv": argv,
        "cwd": os.getcwd(),
        "isolated": isolated,
        "xdg_config_home": config_home,
        "xdg_data_home": data_home,
    }
    models_log = os.environ.get("FAKE_MODELS_LOG")
    if models_log:
        with open(models_log, "a", encoding="utf-8") as stream:
            print(json.dumps(probe), file=stream)
    if not isolated or os.environ.get("FAKE_OPENCODE_MODELS_EXIT"):
        sys.exit(1)
    raw = os.environ.get("FAKE_OPENCODE_MODELS")
    if raw is None:
        # A signed-in profile lists its own model; echo the one the doctor pinned.
        overlay = json.loads(os.environ.get("OPENCODE_CONFIG_CONTENT", "{}"))
        model = overlay.get("model") if isinstance(overlay, dict) else None
        raw = model.split("#", 1)[0] if isinstance(model, str) else ""
    print(raw)
    sys.exit(0)
if argv == ["list", "--format", "json"]:
    # Devin's own session list; FAKE_DEVIN_STORE holds the rows.
    store = os.environ.get("FAKE_DEVIN_STORE")
    if store and os.path.exists(store):
        with open(store, encoding="utf-8") as stream:
            print(stream.read())
    else:
        print("[]")
    sys.exit(int(os.environ.get("FAKE_DEVIN_LIST_EXIT", "0")))
if "mcp" in argv and "list" in argv and "--json" in argv:
    entries = json.loads(os.environ.get("FAKE_MCP_SERVERS", "[]"))
    if any("enabled=false" in word for word in argv) and not os.environ.get("FAKE_IGNORE_MCP_OFF"):
        for entry in entries:
            entry["enabled"] = False
    print(json.dumps(entries))
    sys.exit(0)
if argv[-2:] == ["app-server", "--print-startup-config"]:
    requirements = json.loads(os.environ.get("FAKE_CODEX_REQUIREMENTS", "null"))
    print(json.dumps({"configRequirements": {"requirements": requirements}}))
    sys.exit(0)
stdin = (sys.stdin.buffer.read().decode("utf-8") if argv and
         (argv[-1] in ("-", "-p") or argv[:1] == ["run"] and "--format" in argv) else None)
keys = ("FAKE_MARK", "OPENCODE_CONFIG_CONTENT", "TMPDIR", "ROBOMATE_HUB_URL", "ROBOMATE_TOKEN",
        "ROBOMATE_TOKEN_FILE", "ROBOMATE_HUB_ID", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "HUB_HARNESS",
        "HUB_HARNESS_VERSION", "HUB_HARNESS_MODE", "HUB_PROVIDER", "HUB_MODEL", "HUB_EFFORT",
        "UV_CACHE_DIR",
        "PYTEST_XDIST_AUTO_NUM_WORKERS", "HUB_TELEMETRY_LOG", "AGENT_NAME", "AGENT_RUNTIME",
        "PWD", "VIRTUAL_ENV", "UV_RUN_RECURSION_DEPTH", "PATH", "HOME", "USERPROFILE", "AGY_HOME",
        "OPENCODE_CONFIG", "OPENCODE_PERMISSION", "OPENCODE_DISABLE_PROJECT_CONFIG",
        "OPENCODE_DISABLE_CLAUDE_CODE", "HUB_DB_PATH", "ROBOMATE_OPERATOR_TOKEN_FILE",
        "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")
profile = os.environ.get("AGY_HOME")
agy_files = {}
if profile:
    for name in (".gemini/config/mcp_config.json", ".gemini/antigravity-cli/settings.json"):
        path = os.path.join(profile, name)
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as stream:
                agy_files[name] = json.load(stream)
record = {"argv": argv, "stdin": stdin, "cwd": os.getcwd(),
          "env": {k: os.environ.get(k) for k in keys}, "agy_files": agy_files,
          "bridge_executable": shutil.which("robomate")}
log = os.environ["FAKE_LOG"]
count = 0
if os.path.exists(log):
    with open(log, encoding="utf-8") as stream:
        count = len(stream.readlines())
with open(log, "a", encoding="utf-8") as stream:
    stream.write(json.dumps(record) + "\\n")
bridge_join = os.environ.get("FAKE_BRIDGE_JOIN")
telemetry = os.environ.get("HUB_TELEMETRY_LOG")
if bridge_join and telemetry:
    if bridge_join in ("success-then-takeover-refused", "success-then-no-hub"):
        bridge_join = "success" if count == 0 else bridge_join.removeprefix("success-then-")
    rows = [{"event": "session_started"},
            {"event": "tool_call", "tool": "join", "phase": "start"}]
    if bridge_join == "success":
        rows.append({"event": "tool_call", "tool": "join", "phase": "success"})
    elif bridge_join == "takeover-refused":
        rows.append({"event": "tool_call", "tool": "join", "phase": "error",
                     "error": "takeover refused: workspace: elsewhere; retry"})
    elif bridge_join == "no-hub":
        rows.append({"event": "tool_call", "tool": "join", "phase": "error",
                     "error": "this robomate bridge has no hub: unbound"})
    with open(telemetry, "a", encoding="utf-8") as stream:
        stream.write("".join(json.dumps(row) + "\\n" for row in rows))
if created := json.loads(os.environ.get("FAKE_DEVIN_CREATES", "[]")):
    store, listed = os.environ["FAKE_DEVIN_STORE"], []
    if os.path.exists(store):
        with open(store, encoding="utf-8") as stream:
            listed = json.load(stream)
    known = {row["id"] for row in listed}
    listed += [{"id": row["id"], "working_directory": row.get("cwd", os.getcwd())}
               for row in created if row["id"] not in known]
    with open(store + ".new", "w", encoding="utf-8") as stream:
        json.dump(listed, stream)
    os.replace(store + ".new", store)
export = os.environ.get("FAKE_EXPORT_ID")
if export and "--export" in argv:
    with open(argv[argv.index("--export") + 1], "w", encoding="utf-8") as stream:
        json.dump({"schema_version": "ATIF-v1.2", "session_id": export, "steps": []}, stream)
rollout = os.environ.get("FAKE_CODEX_ROLLOUT")
if rollout:
    # Codex's own session store: rollout-<time>-<id>.jsonl, working directory first.
    store = os.path.join(os.environ["CODEX_HOME"], "sessions", "2026", "11", "09")
    os.makedirs(store, exist_ok=True)
    name = os.path.join(store, "rollout-2026-11-09T00-00-00-" + rollout + ".jsonl")
    with open(name, "w", encoding="utf-8") as stream:
        named = os.environ.get("FAKE_CODEX_META_ID", rollout)
        meta = {"type": "session_meta", "payload": {"id": named, "cwd": os.getcwd()}}
        stream.write(json.dumps(meta) + "\\n")
appended = os.environ.get("FAKE_CODEX_APPEND")
if appended:
    # An earlier conversation's rollout grows while this harness runs.
    with open(appended, "a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "event_msg"}) + "\\n")
line = os.environ.get("FAKE_ID_LINE")
if line:
    print(line, flush=True)
report = os.environ.get("FAKE_POST_RUN_REPORT")
if report:
    if "exec" in argv:
        print(json.dumps({"type": "item.completed", "item":
              {"id": "item_0", "type": "agent_message", "text": "Progress only"}}), flush=True)
        print(json.dumps({"type": "item.completed", "item":
              {"id": "item_1", "type": "command_execution", "aggregated_output": "Tool output"}}),
              flush=True)
        print(json.dumps({"type": "item.completed", "item":
              {"id": "item_2", "type": "agent_message", "text": report}}), flush=True)
        if not os.environ.get("FAKE_PLAN"):
            print(json.dumps({"type": "turn.completed"}), flush=True)
    elif argv[:1] == ["run"]:
        print(json.dumps({"type": "tool_use", "part": {"text": "Tool output"}}), flush=True)
        print(json.dumps({"type": "text", "part": {"messageID": "msg_1", "text": report}}),
              flush=True)
    else:
        session = os.environ.get("FAKE_CLAUDE_SESSION")
        if session is None and "--session-id" in argv:
            session = argv[argv.index("--session-id") + 1]
        if session:
            init = {"type": "system", "subtype": "init", "session_id": session}
            if model_name := os.environ.get("FAKE_CLAUDE_MODEL"):
                init["model"] = model_name
            print(json.dumps(init), flush=True)
        partial = {"type": "stream_event", "event": {"type": "content_block_delta",
                   "delta": {"type": "text_delta", "text": report}}}
        print(json.dumps(partial), flush=True)
        if not os.environ.get("FAKE_PLAN"):
            code = int(os.environ.get("FAKE_POST_RUN_EXIT", "0"))
            denials = json.loads(os.environ.get("FAKE_POST_RUN_DENIALS", "[]"))
            print(json.dumps({"type": "result", "result": report, "is_error": bool(code),
                              "permission_denials": denials}), flush=True)
            sys.exit(code)
if output_line := os.environ.get("FAKE_OUTPUT_LINE"):
    for output in output_line.splitlines():
        print(output, flush=True)
plan = json.loads(os.environ.get("FAKE_PLAN", "[]"))
step = plan[count] if count < len(plan) else "exit:0"
if step == "hang":
    if descendant := os.environ.get("FAKE_POST_RUN_DESCENDANT"):
        import subprocess
        subprocess.Popen([sys.executable, descendant])
    if os.environ.get("FAKE_PERMISSION_ASK"):
        with open(os.environ["ROBOMATE_PERMISSION_EVENTS"], "a", encoding="utf-8") as stream:
            row = {"launch_id": os.environ["ROBOMATE_PERMISSION_LAUNCH"],
                   "type": "permission.asked", "session": "ses_7Fa9b2C",
                   "request": "per_1", "permission": "external_directory",
                   "patterns": ["/outside/path/*"]}
            stream.write(json.dumps(row) + "\\n")
    with open(os.environ["FAKE_PID"], "w", encoding="utf-8") as stream:
        stream.write(str(os.getpid()))
    if terminal_result := os.environ.get("FAKE_TERMINAL_RESULT"):
        with open("/dev/tty", encoding="utf-8") as terminal:
            line = terminal.readline().strip()
        with open(terminal_result, "w", encoding="utf-8") as stream:
            json.dump({"line": line, "foreground": os.tcgetpgrp(0),
                       "group": os.getpgrp()}, stream)
        print(f"received {line}", flush=True)
    time.sleep(600)
sys.exit(int(step.split(":")[1]))
"""
)


def git(cwd: Path, *words: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *words], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def area(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """A hub checkout with legacy state, an agent worktree, and the fake harness outside both."""

    monkeypatch.setattr(CLI, "check_mcp_entry", lambda harness, mode=None: None)

    for name in (
        "ROBOMATE_HUB_URL",
        "ROBOMATE_TOKEN",
        "ROBOMATE_TOKEN_FILE",
        "ROBOMATE_RUN_LOG_FILE",
        "FAKE_ID_LINE",
        "FAKE_CODEX_ROLLOUT",
        "FAKE_CODEX_META_ID",
        "FAKE_CODEX_APPEND",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("FAKE_EXPORT_ID", raising=False)
    monkeypatch.delenv("FAKE_PLAN", raising=False)
    checkout = tmp_path / "hub checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")
    git(checkout, "remote", "add", "origin", "https://github.com/example/target.git")
    state = checkout / ".robomate"
    state.mkdir()
    (state / "hub.json").write_text(
        json.dumps({"hub_id": HUB, "name": "hub", "url": "http://127.0.0.1:9"}), encoding="utf-8"
    )
    (state / "token").write_text("secret-token-value\n", encoding="utf-8")
    worktree = tmp_path / "bob worktree"
    worktree.mkdir()
    harness_dir = tmp_path / "fake harness"
    harness_dir.mkdir()
    fake = harness_dir / "fake harness.py"
    fake.write_text(FAKE_HARNESS, encoding="utf-8")
    monkeypatch.setenv("FAKE_LOG", str(harness_dir / "launches.jsonl"))
    monkeypatch.setenv("FAKE_MODELS_LOG", str(harness_dir / "models.jsonl"))
    monkeypatch.setenv("FAKE_PID", str(harness_dir / "pid"))
    monkeypatch.setenv("FAKE_MARK", "kept")
    # A real launch prepares the gh and uv cache directories it grants (#953):
    # keep them inside the test area, never in the runner's home.
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "shared uv cache"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    return {
        "root": tmp_path,
        "checkout": checkout,
        "state": state,
        "sessions": state / "sessions",
        "worktree": worktree,
        "fake": fake,
        "harness_dir": harness_dir,
    }


def programs(area: dict[str, Path]) -> dict[str, list[str]]:
    return {name: [sys.executable, str(area["fake"])] for name in HARNESSES}


def use_harness(harness: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if harness in ID_LINES:
        monkeypatch.setenv("FAKE_ID_LINE", ID_LINES[harness])
    elif harness == "devin":
        monkeypatch.setenv("FAKE_EXPORT_ID", str(IDS["devin"]))


def launches(area: dict[str, Path]) -> list[dict[str, Any]]:
    path = area["harness_dir"] / "launches.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def models_probes(area: dict[str, Path]) -> list[dict[str, Any]]:
    path = area["harness_dir"] / "models.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def rows(area: dict[str, Path], agent: str = "bob") -> list[dict[str, Any]]:
    path = area["sessions"] / f"{agent}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def workflow(status: str = "active", **extra: Any) -> dict[str, Any]:
    return {"id": WORKFLOW, "run_id": RUN, "status": status, **extra}


def agent_row(status: str = "busy", context: str = "c1", **extra: Any) -> dict[str, Any]:
    return {
        "name": "bob",
        "status": status,
        "alive": False,
        "activity": {"instance": None},
        "context_id": context,
        **extra,
    }


class FakeHub(WORKER.WorkerReader):  # type: ignore[misc,name-defined]
    """Answers the bearer-only RPCs from ``answer(method)``; the real `read()` parses them."""

    def __init__(self, answer: Callable[[str], dict[str, Any]], agent: str = "bob") -> None:
        super().__init__("http://127.0.0.1:9", Path("unused"), agent)
        self.answer = answer
        self.methods: list[str] = []
        self.notices: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.notice_updates: list[dict[str, Any]] = []
        self.notice_clears: list[dict[str, Any]] = []
        self.notice_calls: list[tuple[str, dict[str, Any]]] = []
        self.max_active_notices = 0

    def notice_call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.notice_calls.append((method, params))
        key = (
            str(params.get("workflow_id") or ""),
            str(params.get("agent") or ""),
            str(params.get("kind") or ""),
        )
        if method == "hub.raise_operator_notice":
            notice = self.notices.get(key)
            if notice is None:
                notice = {"id": len(self.notices) + 1}
            notice = {**notice, **params}
            self.notices[key] = notice
            self.notice_updates.append(dict(notice))
            self.max_active_notices = max(self.max_active_notices, len(self.notices))
            return dict(notice)
        assert method == "hub.clear_operator_notice", method
        cleared = self.notices.pop(key, None) is not None
        self.notice_clears.append({**params, "cleared": cleared})
        return {"cleared": cleared, "notice_ids": [1] if cleared else [], "cleared_at": None}

    def call(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if method in ("hub.raise_operator_notice", "hub.clear_operator_notice"):
            return self.notice_call(method, dict(params or {}))
        self.methods.append(method)
        result = self.answer(method)
        if method == "hub.status":
            agents = result.setdefault("agents", [])
            self.current_agent = next((a for a in agents if a.get("name") == self.agent), None)
        return result


class FakeOrchestratorHub(LAUNCHER.HubReader):  # type: ignore[misc,name-defined]
    """Use the production orchestrator reader with scripted bearer responses."""

    def __init__(self, answer: Callable[[str], dict[str, Any]]) -> None:
        super().__init__("http://127.0.0.1:9", Path("unused"))
        self.answer = answer
        self.notices: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.notice_updates: list[dict[str, Any]] = []
        self.notice_clears: list[dict[str, Any]] = []

    def call(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if method in ("hub.raise_operator_notice", "hub.clear_operator_notice"):
            values = dict(params or {})
            key = (
                str(values.get("workflow_id") or ""),
                str(values.get("agent") or ""),
                str(values.get("kind") or ""),
            )
            if method == "hub.raise_operator_notice":
                notice = self.notices.get(key) or {"id": len(self.notices) + 1}
                notice = {**notice, **values}
                self.notices[key] = notice
                self.notice_updates.append(dict(notice))
                return dict(notice)
            cleared = self.notices.pop(key, None) is not None
            self.notice_clears.append({**values, "cleared": cleared})
            return {"cleared": cleared, "notice_ids": [1] if cleared else [], "cleared_at": None}
        return self.answer(method)


def after_launches(
    area: dict[str, Path], *phases: dict[str, Any]
) -> Callable[[str], dict[str, Any]]:
    """Hub status by how many harness launches have happened: phase N after N launches."""

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.info":
            return {"hub_id": HUB}
        phase = phases[min(len(launches(area)), len(phases) - 1)]
        copied: dict[str, Any] = json.loads(json.dumps(phase))
        return copied

    return answer


def after_attempts(
    area: dict[str, Path],
    *phases: dict[str, Any],
    events: tuple[str, ...] = ("start", "resume"),
    agent: str = "bob",
) -> Callable[[str], dict[str, Any]]:
    """Hub status by launcher attempts: phase N after N logged ``events`` rows.

    Unlike ``after_launches``, this advances for a child that dies or hangs
    before writing its harness launch marker. ``events`` excludes rows a test
    pre-seeded in the saved log.
    """

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.info":
            return {"hub_id": HUB}
        try:
            log = rows(area, agent)
        except FileNotFoundError:
            log = []
        attempts = sum(1 for row in log if row.get("event") in events)
        phase = phases[min(attempts, len(phases) - 1)]
        copied: dict[str, Any] = json.loads(json.dumps(phase))
        return copied

    return answer


def files(root: Path, skip: Path) -> dict[str, float]:
    return {
        str(path): path.stat().st_mtime_ns
        for path in root.rglob("*")
        if path.is_file() and skip not in path.parents and ".git" not in path.parts
    }


def start_words(
    area: dict[str, Path], agent: str, role: str, harness: str, *extra: str
) -> list[str]:
    # A broken fake child must not loop through the launcher's unlimited
    # production resume count / ~12-hour budget (#464). `bounded` keeps the
    # production defaults unchanged and gives every scenario a finite, explicit
    # count. `invoke` below also bounds the inline start/resume word lists.
    return bounded(
        [
            "start",
            agent,
            "--role",
            role,
            "--harness",
            harness,
            "--hub",
            str(area["checkout"]),
            "--resume-delay-s",
            "0",
            "--read-retry-delay-s",
            "0",
            "--predecessor-poll-s",
            "0.01",
            *extra,
        ],
        total=True,
    )


def invoke(words: list[str], **kwargs: Any) -> int:
    """Bound every supervised start/resume command; leave ask/doctor untouched."""
    if words and words[0] in ("start", "resume"):
        words = bounded(words, total=True)
    return int(CLI.main(words, **kwargs))


def workspace_of(
    area: dict[str, Path], calls: list[str] | None = None
) -> Callable[[str, str | None], Path]:
    def workspace(agent: str, selector: str | None) -> Path:
        if calls is not None:
            calls.append(agent)
        assert selector == str(area["checkout"])
        return area["worktree"]

    return workspace


def test_orchestrator_first_prompt_and_continuation_share_kickoff() -> None:
    first = CLI.join_line("alice", "orchestrator")
    resumed = CLI.continuation("alice", "orchestrator", joined=True)
    for text in (first, resumed):
        assert CLI.common.ORCHESTRATOR_KICKOFF in text
        assert "get_state" in text
        assert "start_workflow()" in text
        assert CLI.common.ORCHESTRATOR_TURN_RULE in text
    assert CLI.common.ORCHESTRATOR_RESUME_RULE in resumed
    assert CLI.common.ORCHESTRATOR_RESUME_RULE in CLI.common.CONTINUE_PROMPT
    assert "Use the alice-orchestrator skill." in first
    assert "\n" not in first


@pytest.mark.parametrize("role", ["worker", "implementer", "reviewer"])
def test_worker_first_prompt_and_continuations_share_turn_rule(role: str) -> None:
    first = CLI.join_line("bob", role)
    for text in (
        first,
        CLI.continuation("bob", role, joined=True),
        CLI.continuation("bob", role, joined=False),
    ):
        assert CLI.common.WORKER_TURN_RULE in text
        assert (
            "Every reply must contain a tool call until await_assignment returns release: true"
            in text
        )
        assert "If you wait for CI or other work, wait in the foreground" in text
        assert "Wait for CI" + " and other work in the foreground" not in text
        assert "Do not end your turn until await_assignment returns release: true" in text
        assert "await_assignment without timeout_s" in text
    assert "Then await your assignment with await_assignment without timeout_s" in first
    assert "return to await_assignment without timeout_s" in CLI.continuation(
        "bob", role, joined=True
    )
    assert "Then await your assignment with await_assignment without timeout_s" in CLI.continuation(
        "bob", role, joined=False
    )
    assert "\n" not in first


@pytest.mark.parametrize("harness", HARNESSES)
@pytest.mark.parametrize("role", ["orchestrator", "implementer"])
def test_start_sends_the_join_line_and_resumes_with_takeover(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    role: str,
    fake_supervision: Any,
) -> None:
    use_harness(harness, monkeypatch)
    monkeypatch.setenv("ROBOMATE_HUB_URL", "http://another-hub:1")
    monkeypatch.setenv("ROBOMATE_TOKEN", "ambient-token")
    # The first child's bridge records its join, so its resume is a takeover.
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    agent = "alice" if role == "orchestrator" else "bob"
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0"]))
    active = {"workflow": workflow(), "agents": [agent_row(context="c1")]}
    final = (
        {"workflow": workflow("done"), "agents": []}
        if role == "orchestrator"
        else {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    )
    hub = FakeHub(after_launches(area, active, active, final), agent)
    before = files(area["root"], area["harness_dir"])
    calls: list[str] = []

    code = invoke(
        start_words(area, agent, role, harness, "--model", "m-1"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area, calls),
    )

    # Wire the diagnostic guard into a real supervision scenario (#464 r1-2):
    # a fixture that dies before its marker fails clearly here too, not only in
    # the dedicated regressions. A passing scenario has all its markers.
    fake_supervision.check(
        expect=2,
        markers=len(launches(area)),
        sessions=(area["sessions"] / f"{agent}.jsonl",),
        output="",
    )

    assert code == 0
    assert calls == [agent]
    first, second = launches(area)
    line = f"Join robomate as {agent}, {role}."
    sent = first["stdin"] if harness == "codex" else first["argv"][-1]
    if role == "orchestrator":
        assert sent.startswith(line)
        assert sent == CLI.join_line(agent, role)
        assert "get_state" in sent and "start_workflow()" in sent
        assert "operator abandonment procedure" in sent
        assert "Use only the configured robomate MCP tools" in sent
        assert "report the missing tools in your final message and end the turn" in sent
    else:
        assert sent == CLI.join_line(agent, role)
        assert CLI.common.WORKER_TURN_RULE in sent
    for run in (first, second):
        assert Path(run["cwd"]).resolve() == area["worktree"].resolve()
        assert run["argv"][run["argv"].index("--model") : run["argv"].index("--model") + 2] == [
            "--model",
            "m-1",
        ]
        assert run["env"]["FAKE_MARK"] == "kept"
        # The worktree's binding names a local hub; an ambient selection is cleared.
        assert run["env"]["ROBOMATE_HUB_URL"] is None and run["env"]["ROBOMATE_TOKEN"] is None
        # Every harness's bridge is pinned to the launcher's hub by id (#511).
        assert run["env"]["ROBOMATE_HUB_ID"] == HUB
        # Every harness gets a bridge telemetry log in the hub's sessions/ (#512).
        assert run["env"]["HUB_TELEMETRY_LOG"] == str(
            (area["sessions"] / f"{agent}-bridge.jsonl").resolve()
        )
        # No rendered config, prompt file or MCP config path is passed.
        assert not any("--mcp-config" in word or "prompt.md" in word for word in run["argv"])
        # The same configured robomate server and approval policy apply to both roles.
        assert all(
            "enabled_tools" not in word and "disabled_tools" not in word for word in run["argv"]
        )
        if harness == "opencode":
            overlay = json.loads(run["env"]["OPENCODE_CONFIG_CONTENT"])
            assert "mcp" not in overlay
            (profile,) = overlay["agent"].values()
            assert not any("robomate" in tool for tool in profile["permission"])
        else:
            for word in CLI.RUN_PERMISSIONS[harness]:
                assert word in run["argv"]
    resumed = second["stdin"] if harness == "codex" else second["argv"][-1]
    assert resumed == CLI.continuation(agent, role, joined=True)
    for prompt in (sent, resumed):
        assert "closeout/" not in prompt and "closeout\\" not in prompt
    assert f'join(name="{agent}", role="{role}", takeover=true)' in resumed
    if role == "orchestrator":
        assert "report the missing tools in your final message and end the turn" in resumed
    conversation = IDS[harness] or rows(area, agent)[0]["conversation_id"]
    assert conversation in second["argv"]
    # Nothing outside the hub's sessions/ was written or changed.
    after = files(area["root"], area["harness_dir"])
    changed = {path for path in after if before.get(path) != after[path]}
    assert changed and all(Path(path).parent == area["sessions"] for path in changed)
    events = [row["event"] for row in rows(area, agent)]
    assert events[0] == "start" and "resume" in events and events[-1] == "stop"
    assert events.count("joined") == 1
    launch_rows = [row for row in rows(area, agent) if row["event"] in ("start", "resume")]
    assert all(row["run_id"] == RUN and row["role"] == role for row in launch_rows)
    assert launch_rows[0]["workdir"] == str(area["worktree"].resolve())
    # Launch rows already record the hub id the child is pinned to (#511).
    assert all(row["hub_id"] == HUB for row in launch_rows)


@pytest.mark.parametrize(
    ("depth", "copies", "retained"),
    [("1", 1, False), ("1", 2, True), ("2", 2, False), ("7", 2, False), (None, 1, True)],
    ids=["single", "single-explicit", "nested", "inherited-depth", "activated"],
)
def test_start_and_resume_name_the_worktree_and_drop_the_launcher_venv(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    depth: str | None,
    copies: int,
    retained: bool,
) -> None:
    """#486: opencode takes its project from PWD, so a start elsewhere must not leak it."""

    use_harness("opencode", monkeypatch)
    checkout = area["root"] / "prep checkout"
    launcher_venv = checkout / ".venv"
    venv_bin = launcher_venv / ("Scripts" if os.name == "nt" else "bin")
    venv_bin.mkdir(parents=True)
    operator_bin = area["root"] / "operator bin"
    operator_bin.mkdir()
    bridge_name = "robomate.exe" if os.name == "nt" else "robomate"
    for directory in (venv_bin, operator_bin):
        bridge = directory / bridge_name
        bridge.touch()
        bridge.chmod(0o700)
    monkeypatch.setenv("PWD", str(checkout))
    monkeypatch.setenv("VIRTUAL_ENV", str(launcher_venv))
    if depth is None:
        monkeypatch.delenv("UV_RUN_RECURSION_DEPTH", raising=False)
    else:
        monkeypatch.setenv("UV_RUN_RECURSION_DEPTH", depth)
    prefix = area["root"] / "launcher tools"
    prefix.mkdir()
    paths = [str(prefix), *([str(venv_bin)] * copies), str(operator_bin), os.environ["PATH"]]
    monkeypatch.setenv("PATH", os.pathsep.join(paths))
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0"]))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, active, active, released))

    code = invoke(
        start_words(area, "bob", "implementer", "opencode"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 0
    start, resumed = launches(area)
    for run in (start, resumed):
        # The harness starts in the worktree, and its own idea of PWD agrees.
        assert Path(run["cwd"]).resolve() == area["worktree"].resolve()
        assert run["env"]["PWD"] == str(area["worktree"].resolve())
        # The launcher's uv project venv is not handed on; the operator's PATH is.
        assert run["env"]["VIRTUAL_ENV"] is None
        entries = [Path(entry).resolve() for entry in run["env"]["PATH"].split(os.pathsep)]
        assert (venv_bin.resolve() in entries) is retained
        assert operator_bin.resolve() in entries
        expected = (venv_bin if retained else operator_bin) / bridge_name
        assert Path(run["bridge_executable"]).resolve() == expected.resolve()
        assert run["env"]["UV_RUN_RECURSION_DEPTH"] is None


def test_grants_are_flags_for_the_measured_harnesses(
    area: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "c",
    )
    linked = tmp_path / "linked bob"
    git(repo, "worktree", "add", "-q", "--detach", str(linked))
    common = Path(git(linked, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    own = git(linked, "rev-parse", "--absolute-git-dir")
    # #883: gh's cache resolves through XDG_CACHE_HOME, and the shared uv cache
    # through UV_CACHE_DIR, without a uv subprocess. #953: only existing
    # directories are granted.
    shared_cache = tmp_path / "shared-uv-cache"
    shared_cache.mkdir(parents=True)
    monkeypatch.setenv("UV_CACHE_DIR", str(shared_cache))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    gh_cache = tmp_path / "xdg-cache" / "gh"
    gh_cache.mkdir(parents=True)

    words = CLI.grants("codex", linked, area["state"] / "token")
    roots = json.loads(words[-1].split("=", 1)[1])
    assert words[:4] == [
        "-c",
        "sandbox_mode=workspace-write",
        "-c",
        "sandbox_workspace_write.network_access=true",
    ]
    assert roots[:4] == [own, *(str(common / leaf) for leaf in ("objects", "refs", "logs"))]
    assert roots[4:] == [str(shared_cache), str(gh_cache)]
    assert str(common) not in roots

    monkeypatch.setattr(sys, "platform", "linux")
    settings = CLI.grants("claude-code", area["checkout"], area["state"] / "token")
    sandbox = json.loads(settings[1])["sandbox"]
    assert settings[0] == "--settings"
    assert sandbox["failIfUnavailable"] is True
    # #936: the worker/orchestrator profile forbids the unsandboxed bypass.
    assert sandbox["allowUnsandboxedCommands"] is False
    assert sandbox["filesystem"]["denyRead"] == [str(area["state"])]
    assert sandbox["filesystem"]["allowWrite"] == [str(shared_cache), str(gh_cache)]
    assert sandbox["network"]["allowedDomains"] == ["github.com", "api.github.com"]
    monkeypatch.setattr(sys, "platform", "win32")
    windows = json.loads(CLI.grants("claude-code", area["checkout"], area["state"] / "token")[1])[
        "sandbox"
    ]
    assert not windows.get("failIfUnavailable", False)
    assert windows["enabled"] is True
    assert windows["allowUnsandboxedCommands"] is False
    assert windows["filesystem"] == sandbox["filesystem"]
    assert windows["network"] == sandbox["network"]
    assert CLI.grants("opencode", linked, None) == []

    # #796: both the moved lane tmp directory and the run's uv cache are writable.
    lane_tmp = tmp_path / "lanes" / "run" / "bob"
    lane_tmp.mkdir(parents=True)
    cache = tmp_path / "run" / "tmp" / "bob" / "uv-cache"
    cache.mkdir(parents=True)
    words = CLI.grants("codex", linked, area["state"] / "token", cache, lane_tmp)
    roots = json.loads(words[-1].split("=", 1)[1])
    assert roots[-3:] == [str(cache), str(gh_cache), str(lane_tmp)]
    settings = CLI.grants("claude-code", area["checkout"], area["state"] / "token", cache, lane_tmp)
    sandbox = json.loads(settings[1])["sandbox"]
    assert sandbox["filesystem"]["allowWrite"] == [str(lane_tmp), str(cache), str(gh_cache)]


def test_forge_exclusion_is_narrow_and_only_for_a_non_github_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#974: a non-GitHub forge gets `robomate forge*`, with the token deny intact."""

    monkeypatch.setattr(sys, "platform", "linux")
    repos: dict[str, Path] = {}
    for name, origin in (
        ("github", "https://github.com/example/target.git"),
        ("gitlab-https", "https://gitlab-box.local/group/target.git"),
        ("gitlab-ssh", "git@gitlab-box.local:group/target.git"),
    ):
        repo = tmp_path / name
        repo.mkdir()
        git(repo, "init", "-q")
        git(repo, "remote", "add", "origin", origin)
        repos[name] = repo

    token = tmp_path / "token" / "token"
    github = json.loads(CLI.grants("claude-code", repos["github"], token)[1])["sandbox"]
    assert github["allowUnsandboxedCommands"] is False
    assert "excludedCommands" not in github
    assert github["network"]["allowedDomains"] == ["github.com", "api.github.com"]

    for name in ("gitlab-https", "gitlab-ssh"):
        sandbox = json.loads(CLI.grants("claude-code", repos[name], token)[1])["sandbox"]
        assert sandbox["excludedCommands"] == ["robomate forge*"]
        # #936: the narrow forge exclusion is not an unsandboxed bypass.
        assert sandbox["allowUnsandboxedCommands"] is False
        assert sandbox["network"]["allowedDomains"] == ["gitlab-box.local"]
        # The exclusion is command-scoped: the token-directory read deny and
        # every other sandboxed command stay in force.
        assert sandbox["filesystem"]["denyRead"] == [str(token.parent)]

    assert CLI.forge_sandbox_exclusions(tmp_path / "not-a-repository") == []


def _cli_top_level_subcommands() -> dict[str, str]:
    """Top-level `robomate` subcommands found from the CLI's parser producers (#1034).

    Walks every module under ``packages/cli/src/robomate``: it locates the
    ``add_subparsers()`` action built in ``cli.main``, reads the string literal
    of each ``add_parser`` call on it, and follows calls that pass that action
    to a registration helper (for example ``forge.add_subparser(commands)``),
    reading the helper's ``add_parser`` literals too. Returns
    ``{name: "path:line"}`` without a hand-kept list.
    """

    package = ROOT / "packages" / "cli" / "src" / "robomate"
    parsed: dict[Path, ast.Module] = {
        path: ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for path in sorted(package.glob("*.py"))
    }
    functions: dict[Path, dict[str, ast.FunctionDef]] = {
        path: {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        for path, tree in parsed.items()
    }

    def import_map(path: Path) -> dict[str, tuple[Path, str | None]]:
        aliases: dict[str, tuple[Path, str | None]] = {}
        for node in ast.walk(parsed[path]):
            if not isinstance(node, ast.ImportFrom) or node.level != 1:
                continue
            if node.module:
                target = package / f"{node.module}.py"
                if not target.exists():
                    continue
                for alias in node.names:
                    aliases[alias.asname or alias.name] = (target, alias.name)
            else:
                for alias in node.names:
                    target = package / f"{alias.name}.py"
                    if target.exists():
                        aliases[alias.asname or alias.name] = (target, None)
        return aliases

    def resolve_call(node: ast.Call, current: Path) -> tuple[Path, str] | None:
        aliases = import_map(current)
        func = node.func
        if isinstance(func, ast.Name):
            if func.id in aliases:
                target, name = aliases[func.id]
                if name is not None and target in parsed:
                    return target, name
                return None
            if func.id in functions[current]:
                return current, func.id
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            imported = aliases.get(func.value.id)
            if imported is not None and imported[1] is None:
                target = imported[0]
                if target in functions and func.attr in functions[target]:
                    return target, func.attr
        return None

    cli_path = package / "cli.py"
    main = functions[cli_path]["main"]
    top_var: str | None = None
    for node in main.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target, value = node.targets[0], node.value
        if (
            isinstance(target, ast.Name)
            and isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "add_subparsers"
        ):
            top_var = target.id
            break
    assert top_var is not None, "cli.main no longer builds its subparsers action plainly"

    found: dict[str, str] = {}
    seen: set[tuple[Path, str, str]] = set()

    def collect(function: ast.FunctionDef, path: Path, variable: str) -> None:
        key = (path, function.name, variable)
        if key in seen:
            return
        seen.add(key)
        for node in ast.walk(function):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "add_parser"
                and isinstance(func.value, ast.Name)
                and func.value.id == variable
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                found[node.args[0].value] = f"{path.relative_to(ROOT).as_posix()}:{node.lineno}"
                continue
            resolved = resolve_call(node, path)
            if resolved is None:
                continue
            target_path, target_name = resolved
            target_function = functions.get(target_path, {}).get(target_name)
            if target_function is None:
                continue
            params = [
                argument.arg
                for argument in (target_function.args.posonlyargs + target_function.args.args)
            ]
            passed: list[str] = []
            for index, argument in enumerate(node.args):
                if (
                    isinstance(argument, ast.Name)
                    and argument.id == variable
                    and index < len(params)
                ):
                    passed.append(params[index])
            for keyword in node.keywords:
                if (
                    keyword.arg is not None
                    and keyword.arg in params
                    and isinstance(keyword.value, ast.Name)
                    and keyword.value.id == variable
                ):
                    passed.append(keyword.arg)
            for param in passed:
                collect(target_function, target_path, param)

    collect(main, cli_path, top_var)
    return dict(sorted(found.items()))


# #1034: the only top-level CLI name sharing the measured "robomate forge"
# prefix. It is operator-only and refuses launcher-injected agent environment
# (test_cli.py::test_forget_refuses_a_launched_agent_environment). Any new
# overlap must be renamed or guarded and reviewed here.
REVIEWED_FORGE_PREFIX_OVERLAPS = {"forget"}


def test_no_unreviewed_cli_subcommand_shares_the_forge_exclusion_prefix(
    tmp_path: Path,
) -> None:
    """#1034: grep the CLI producers for top-level names matching `robomate forge*`."""

    repo = tmp_path / "gitlab"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "remote", "add", "origin", "https://gitlab-box.local/group/target.git")
    [pattern] = CLI.forge_sandbox_exclusions(repo)
    assert pattern.endswith("*")
    command, intended = pattern[:-1].split()
    assert command == "robomate"
    subcommands = _cli_top_level_subcommands()
    assert intended in subcommands
    collisions = sorted(
        name
        for name in subcommands
        if name != intended and f"{command} {name}".startswith(pattern[:-1])
    )
    assert collisions == sorted(REVIEWED_FORGE_PREFIX_OVERLAPS), (
        "top-level robomate subcommands share the Claude Code excludedCommands "
        f"prefix {pattern!r} beyond {intended!r}: "
        + ", ".join(f"{name} ({subcommands[name]})" for name in collisions)
        + ". Rename a colliding subcommand or guard it and update the review here (#1034)."
    )


def test_grants_omit_paths_that_are_not_existing_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#953: a missing or non-directory grant path never reaches the sandbox."""

    shared_cache = tmp_path / "missing" / "uv-cache"
    monkeypatch.setenv("UV_CACHE_DIR", str(shared_cache))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    gh_cache = tmp_path / "xdg-cache" / "gh"
    explicit_cache = tmp_path / "explicit" / "uv-cache"
    lane_tmp = tmp_path / "lanes" / "bob"

    # Codex's bwrap fails at startup on a missing writable root, so none is passed.
    words = CLI.grants("codex", tmp_path, None, explicit_cache, lane_tmp)
    assert json.loads(words[-1].split("=", 1)[1]) == []
    settings = CLI.grants("claude-code", tmp_path, None)
    assert "filesystem" not in json.loads(settings[1])["sandbox"]

    # A path that exists as a regular file is not a grantable directory either.
    gh_cache.parent.mkdir(parents=True)
    gh_cache.write_text("", encoding="utf-8")
    shared_cache.mkdir(parents=True)
    explicit_cache.mkdir(parents=True)
    lane_tmp.mkdir(parents=True)
    words = CLI.grants("codex", tmp_path, None, explicit_cache, lane_tmp)
    assert json.loads(words[-1].split("=", 1)[1]) == [str(explicit_cache), str(lane_tmp)]
    settings = CLI.grants("claude-code", tmp_path, None, explicit_cache, lane_tmp)
    assert json.loads(settings[1])["sandbox"]["filesystem"]["allowWrite"] == [
        str(lane_tmp),
        str(explicit_cache),
    ]


def test_prepare_cache_grant_creates_missing_and_skips_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#953: pre-launch creation makes the first cache write work and never raises."""

    cache = tmp_path / "xdg-cache" / "gh"
    assert CLI.prepare_cache_grant(cache) == str(cache)
    assert cache.is_dir()

    regular_file = tmp_path / "not-a-directory"
    regular_file.write_text("", encoding="utf-8")
    assert CLI.prepare_cache_grant(regular_file) is None
    assert regular_file.is_file()

    blocked = tmp_path / "blocked" / "gh"
    (tmp_path / "blocked").write_text("", encoding="utf-8")
    assert CLI.prepare_cache_grant(blocked) is None
    assert not (tmp_path / "blocked" / "gh").exists()

    def deny(*args: object, **kwargs: object) -> None:
        raise PermissionError("denied")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "mkdir", deny)
        assert CLI.prepare_cache_grant(tmp_path / "uncreatable") is None


def test_prepare_sandbox_caches_creates_the_granted_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#953: the launch preparation step creates the caches grants() will offer."""

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "shared-uv-cache"))

    CLI.prepare_sandbox_caches("claude-code", None)

    assert (tmp_path / "xdg-cache" / "gh").is_dir()
    assert (tmp_path / "shared-uv-cache").is_dir()

    # The ask path reads an explicit per-agent cache from a saved row.
    explicit = tmp_path / "agent" / "uv-cache"
    CLI.prepare_sandbox_caches("codex", explicit)
    assert explicit.is_dir()

    # Harnesses with no measured cache grants get no directories made for them.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "other" / "xdg-cache"))
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "other" / "uv-cache"))
    CLI.prepare_sandbox_caches("opencode", None)
    assert not (tmp_path / "other").exists()


def test_gh_cache_grant_skips_an_unresolvable_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#883: resolve gh's cache as gh does, and grant nothing when it can't be named."""

    uv_cache = tmp_path / "uv-cache"
    uv_cache.mkdir()
    monkeypatch.setenv("UV_CACHE_DIR", str(uv_cache))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert CLI.default_gh_cache() == str(tmp_path / "home" / ".cache" / "gh")

    # A relative XDG_CACHE_HOME is not a usable grant, and gh's temp fallback is
    # world-writable, so neither is granted.
    monkeypatch.setenv("XDG_CACHE_HOME", "relative-cache")
    assert CLI.default_gh_cache() is None
    words = CLI.grants("codex", tmp_path, None)
    assert json.loads(words[-1].split("=", 1)[1]) == [str(uv_cache)]
    settings = CLI.grants("claude-code", tmp_path, None)
    assert json.loads(settings[1])["sandbox"]["filesystem"]["allowWrite"] == [str(uv_cache)]

    monkeypatch.delenv("XDG_CACHE_HOME")
    monkeypatch.delenv("HOME")
    assert CLI.default_gh_cache() is None


def test_launcher_main_configures_output_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
    stderr = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", stdout)
        patch.setattr(sys, "stderr", stderr)
        with pytest.raises(SystemExit) as exc:
            CLI.main(["--help"])
        assert exc.value.code == 0
        assert stdout.encoding == stderr.encoding == "utf-8"
        assert stdout.errors == stderr.errors == "backslashreplace"
    stdout.close()
    stderr.close()


def test_relay_survives_unencodable_output(monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = CLI.common.Launcher.__new__(CLI.common.Launcher)
    launcher.harness = "codex"
    launcher.conversation = None
    launcher.log = lambda *args, **kwargs: None
    output = io.BytesIO()
    stream = io.TextIOWrapper(output, encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdout", stream)
    launcher.relay(io.StringIO("bad ∧\n" + ID_LINES["codex"] + "\nlater\n"), [])
    stream.flush()
    assert b"later" in output.getvalue()
    assert launcher.conversation == IDS["codex"]


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_windows_sandbox_warning_once_per_start_and_manual_resume(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    platform: str,
) -> None:
    # The conftest `warm_windows_kernel32` fixture (#1104) has already cached the
    # kernel32 handle under the real platform, so faking "linux" here cannot make
    # the first `_kernel32()` call raise on Windows.
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0"]))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    active = {"workflow": workflow(), "agents": [agent_row(context="c1")]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, active, active, released))
    assert (
        invoke(
            start_words(area, "bob", "implementer", "claude-code"),
            programs=programs(area),
            reader=hub,
            workspace=workspace_of(area),
        )
        == 0
    )
    output = capsys.readouterr()
    assert output.err.count("warning: bob (claude-code) on Windows") == (platform == "win32")
    assert "warning: bob" not in output.out

    (area["harness_dir"] / "launches.jsonl").unlink()
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0"]))
    now = datetime.now(UTC)
    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00003"
    saved_log(area, conversation, now - timedelta(minutes=10), now - timedelta(minutes=1))
    live = workflow(created=(now - timedelta(minutes=5)).isoformat())
    status = after_launches(
        area,
        {"workflow": live, "agents": [agent_row()]},
        {"workflow": live, "agents": [agent_row("released", context="c2")]},
    )

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.snapshot":
            return {"hub_id": HUB, "workflow": live, "tasks": [], "taken_at": now.isoformat()}
        if method == "hub.questions":
            return {"questions": []}
        return status(method)

    assert (
        invoke(
            [
                "resume",
                "bob",
                "--hub",
                str(area["checkout"]),
                "--read-retry-delay-s",
                "0",
                "--resume-session",
                conversation,
            ],
            programs=programs(area),
            reader=FakeHub(answer),
        )
        == 0
    )
    output = capsys.readouterr()
    assert output.err.count("warning: bob (claude-code) on Windows") == (platform == "win32")
    assert "warning: bob" not in output.out


def test_kill_mid_task_resumes_the_same_conversation_with_backoff(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["hang", "exit:0"]))
    # The killed child's bridge had already recorded its join (#512).
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    # The killed harness's bridge is still attached: the successor's join with
    # takeover supersedes it and keeps the task, so the launcher does not wait.
    orphan = {"alive": True, "activity": {"instance": "orphan-bridge"}}
    busy = {"workflow": workflow(), "agents": [agent_row(context="c1") | orphan]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    detached = {"workflow": workflow(), "agents": [agent_row(context="c1")]}
    hub = FakeHub(after_launches(area, detached, busy, released))

    def kill() -> None:
        pid_file = area["harness_dir"] / "pid"
        wait_until_sync(pid_file.exists, "the fake harness hangs mid-task")
        pid = int(wait_until_sync(lambda: pid_file.read_text(encoding="utf-8"), "its pid"))
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))

    killer = threading.Thread(target=kill)
    killer.start()
    code = invoke(
        start_words(area, "bob", "implementer", "claude-code")
        + ["--resume-delay-s", "0.05", "--predecessor-wait-s", "0"],
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )
    killer.join()

    assert code == 0
    first, second = launches(area)
    conversation = first["argv"][first["argv"].index("--session-id") + 1]
    assert_streaming_claude_argv(first["argv"], session=conversation)
    assert_streaming_claude_argv(second["argv"], resume=conversation)
    assert second["argv"][-1] == CLI.continuation("bob", "implementer", joined=True)
    log = rows(area)
    assert [row["event"] for row in log] == [
        "start",
        "joined",
        "exit",
        "wait",
        "resume",
        "exit",
        "stop",
    ]
    assert log[2]["exit_code"] != 0
    assert log[3]["delay_s"] == 0.05
    assert log[-1]["reason"] == "released"
    assert all(row["run_id"] == RUN and row["conversation_id"] == conversation for row in log)


def interrupt_when_running(area: dict[str, Path], how: str) -> threading.Thread:
    """Interrupt the launcher as a terminal Ctrl-C would (#534)."""

    def interrupt() -> None:
        pid_file = area["harness_dir"] / "pid"
        pid = int(
            wait_until_sync(
                lambda: pid_file.read_text(encoding="utf-8") if pid_file.exists() else "",
                "the fake harness hangs mid-task",
            )
        )
        if how == "sigint":
            os.kill(os.getpid(), signal.SIGINT)
        elif how == "sighup":
            # SIGHUP is POSIX-only; Windows mypy has no attribute for it.
            name = "SIGHUP"
            os.kill(os.getpid(), getattr(signal, name))
        else:
            # A pending KeyboardInterrupt, then the terminal's SIGINT to the child.
            _thread.interrupt_main()
            os.kill(pid, signal.SIGINT)

    thread = threading.Thread(target=interrupt)
    thread.start()
    return thread


@pytest.mark.parametrize("how", ["sigint", "sighup", "keyboard"])
def test_ctrl_c_keeps_the_join_and_exit_rows_before_stopping(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    """#534: Ctrl-C, SIGHUP and the fallback write exit after the join scan."""

    if how in ("sigint", "sighup") and os.name == "nt":
        pytest.skip("os.kill(self, SIGINT/SIGHUP) terminates the whole process on Windows")

    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["hang"]))
    active = {"workflow": workflow(), "agents": [agent_row()]}

    interrupt = interrupt_when_running(area, how)
    code = invoke(
        start_words(area, "bob", "implementer", "claude-code"),
        programs=programs(area),
        reader=FakeHub(after_launches(area, active)),
        workspace=workspace_of(area),
    )
    interrupt.join()

    assert code == LAUNCHER.EXIT_INTERRUPTED
    log = rows(area)
    assert [row["event"] for row in log] == ["start", "joined", "exit", "stop"]
    assert log[-1]["reason"] == "interrupted"
    conversation = log[0]["conversation_id"]
    assert log[1]["conversation_id"] == conversation
    assert log[2]["exit_code"] != 0

    # The recorded exit and conversation get past exit_unknown without the flag.
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = snapshotting(FakeHub(after_launches(area, active, active, released)))
    assert (
        invoke(
            [
                "resume",
                "bob",
                "--hub",
                str(area["checkout"]),
                "--read-retry-delay-s",
                "0",
                "--resume-session",
                conversation,
            ],
            programs=programs(area),
            reader=hub,
        )
        == 0
    )
    assert len(launches(area)) == 2
    assert any(row["event"] == "manual_resume" for row in rows(area))


def test_keyboard_fallback_records_exit_after_a_joined_row(tmp_path: Path) -> None:
    """#534 Windows CI: the interrupt can land after scan_join, before the exit row."""

    log = tmp_path / "bob.jsonl"
    base = {
        "agent": "bob",
        "harness": "claude-code",
        "role": "implementer",
        "conversation_id": IDS["claude-code"],
        "hub_id": HUB,
        "workflow_id": WORKFLOW,
        "run_id": RUN,
    }
    log.write_text(
        "".join(
            json.dumps(row) + "\n"
            for row in (
                base | {"event": "start", "timestamp": "2026-11-18T00:00:00+00:00"},
                base | {"event": "joined", "timestamp": "2026-11-18T00:00:01+00:00"},
            )
        ),
        encoding="utf-8",
    )
    launcher = LAUNCHER.Launcher.__new__(LAUNCHER.Launcher)
    launcher.args = argparse.Namespace(sessions=log)
    launcher.agent = "bob"
    launcher.harness = "claude-code"
    launcher.conversation = IDS["claude-code"]
    launcher.hub_id = HUB
    launcher.workflow_id = WORKFLOW
    launcher.child = None
    launcher.child_exit_at = "2026-11-18T00:00:02+00:00"
    launcher.last_exit_code = 1
    launcher.pending_launch = None
    launcher.resumes = 0
    launcher.stopped_tree = {}

    launcher.interrupted_fallback()

    values = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [row["event"] for row in values] == ["start", "joined", "exit"]
    assert values[-1]["exit_code"] == 1


def test_keyboard_fallback_records_a_launch_lost_to_the_interrupt(tmp_path: Path) -> None:
    """#534 Windows CI: the interrupt can land between Popen and the launch row."""

    log = tmp_path / "bob.jsonl"
    launcher = LAUNCHER.Launcher.__new__(LAUNCHER.Launcher)
    launcher.args = argparse.Namespace(sessions=log)
    launcher.agent = "bob"
    launcher.harness = "claude-code"
    launcher.conversation = IDS["claude-code"]
    launcher.hub_id = HUB
    launcher.workflow_id = WORKFLOW
    launcher.child = None
    launcher.child_exit_at = "2026-11-18T00:00:01+00:00"
    launcher.last_exit_code = 1
    launcher.pending_launch = (
        "start",
        {"resumes": 0, "pid": 4242, "launcher_pid": os.getpid(), "process": "python"},
    )
    launcher.resumes = 0
    launcher.stopped_tree = {}

    launcher.interrupted_fallback()

    values = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [row["event"] for row in values] == ["start", "exit"]
    assert values[0]["pid"] == 4242
    assert values[-1]["exit_code"] == 1


def test_automatic_resume_without_a_recorded_join_sends_the_plain_join_line(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A conversation whose bridge join was not recorded must not be told to take over (#512)."""

    monkeypatch.delenv("FAKE_BRIDGE_JOIN", raising=False)
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0"]))
    active = {"workflow": workflow(), "agents": [agent_row(context="c1")]}
    # The hub row's new instance shows the child joined, but the bridge kept no
    # join telemetry, so the continuation stays a plain join (#546).
    joined: dict[str, Any] = {"workflow": workflow(), "agents": [agent_row(context="c1")]}
    joined["agents"][0]["activity"] = {"instance": "instance-1"}
    released: dict[str, Any] = {
        "workflow": workflow(),
        "agents": [agent_row("released", context="c2")],
    }
    hub = FakeHub(after_launches(area, active, joined, released))

    code = invoke(
        start_words(area, "bob", "implementer", "claude-code"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 0
    _, resumed = launches(area)
    text = resumed["argv"][-1]
    assert text == CLI.continuation("bob", "implementer", joined=False)
    assert "Join robomate as bob, implementer." in text
    assert "takeover=true" not in text
    assert "task you still hold" not in text and "reattached_task" not in text
    assert "joined" not in [row["event"] for row in rows(area)]


def test_a_recorded_join_keeps_the_bounded_takeover_continuation(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The takeover text now names only this seat and stops on a refusal (#512)."""

    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0"]))
    active = {"workflow": workflow(), "agents": [agent_row(context="c1")]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, active, active, released))

    assert (
        invoke(
            start_words(area, "bob", "implementer", "claude-code"),
            programs=programs(area),
            reader=hub,
            workspace=workspace_of(area),
        )
        == 0
    )

    _, resumed = launches(area)
    text = resumed["argv"][-1]
    assert text == CLI.continuation("bob", "implementer", joined=True)
    assert 'join(name="bob", role="implementer", takeover=true)' in text
    assert "If the join response has a reattached_task, finish it" in text
    assert "refused takeover" in text and "report blocked" in text
    assert "never take over a seat you did not hold" in text
    assert "Its reattached_task is the task you still hold" not in text
    joined = [row for row in rows(area) if row["event"] == "joined"]
    conversation = rows(area)[0]["conversation_id"]
    assert [row["conversation_id"] for row in joined] == [conversation]


@pytest.mark.parametrize(
    ("bridge", "event"),
    [("success-then-takeover-refused", "takeover_refused"), ("success-then-no-hub", "no_hub")],
)
def test_a_refused_resume_join_stops_without_retaking_the_seat(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bridge: str,
    event: str,
) -> None:
    """A refused takeover or an unbound bridge is terminal, not another resume (#512).

    The stop keeps the child's exit row, so a later manual resume passes the
    recorded-exit guard without --confirm-stopped (r1-1 on #512).
    """

    monkeypatch.setenv("FAKE_BRIDGE_JOIN", bridge)
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0", "exit:0"]))
    active = {"workflow": workflow(), "agents": [agent_row(context="c1")]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, active, active, active, released))

    code = invoke(
        start_words(area, "bob", "implementer", "claude-code"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == LAUNCHER.EXIT_CANNOT_RESUME
    # The operator gets a remedy, not the agent's instruction (r1-2 on #512).
    stop_text = capsys.readouterr().err
    assert "Check `robomate status`" in stop_text
    assert "agent-launcher.py resume bob" in stop_text
    assert "report blocked" not in stop_text
    assert len(launches(area)) == 2  # the start and one takeover attempt
    log = rows(area)
    events = [row["event"] for row in log]
    assert events.count("joined") == 1 and event in events
    # One wait and one takeover attempt, then the stop: no further resume.
    assert events.count("wait") == 1 and events.count("resume") == 1
    assert events[-2:] == [event, "stop"]
    last_launch = max(i for i, name in enumerate(events) if name == "resume")
    exit_after = events.index("exit", last_launch)
    assert exit_after < events.index(event)

    # The recorded exit lets a manual resume proceed without --confirm-stopped.
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    conversation = log[0]["conversation_id"]
    resume = ["resume", "bob", "--hub", str(area["checkout"]), "--read-retry-delay-s", "0"]
    assert (
        invoke(
            [*resume, "--resume-session", conversation],
            programs=programs(area),
            reader=snapshotting(hub),
        )
        == 0
    )
    assert len(launches(area)) == 3
    assert any(row["event"] == "manual_resume" for row in rows(area))


def test_telemetry_scan_ignores_partial_and_malformed_rows(tmp_path: Path) -> None:
    """Only complete JSON objects after the offset count (#512, like agent_worker.released)."""

    path = tmp_path / "bob-bridge.jsonl"
    start = {"event": "tool_call", "tool": "join", "phase": "start"}
    success = {"event": "tool_call", "tool": "join", "phase": "success"}
    path.write_bytes(
        b'{"event": "session_started"}\nnot json\nnull\n'
        + json.dumps(start).encode()
        + b"\n"
        + json.dumps(success).encode()
        + b'\n{"event": "tool_call", "tool": "join",'
    )
    assert CLI.telemetry_rows(path, 0) == [{"event": "session_started"}, start, success]

    offset = path.stat().st_size
    later = {"event": "tool_call", "tool": "join", "phase": "error", "error": "x"}
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(later) + "\n")
    assert CLI.telemetry_rows(path, offset) == [later]
    assert CLI.telemetry_rows(tmp_path / "missing.jsonl", 0) == []


def test_launch_joined_reads_only_the_launchs_own_telemetry(tmp_path: Path) -> None:
    """#571: the launch row's offset bounds the join scan; an older row is never scanned."""

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    log = sessions / "bob.jsonl"
    log.write_text("", encoding="utf-8")
    bridge = sessions / "bob-bridge.jsonl"
    success = {"event": "tool_call", "tool": "join", "phase": "success"}
    bridge.write_text(json.dumps(success) + "\n", encoding="utf-8")
    after_join = bridge.stat().st_size

    assert CLI.launch_joined(log, "bob", {"event": "start", "telemetry_offset": 0})
    # A launch that started after that join cannot claim it.
    assert not CLI.launch_joined(log, "bob", {"event": "start", "telemetry_offset": after_join})
    # An older launch row without an offset is not scanned at all.
    assert not CLI.launch_joined(log, "bob", {"event": "start"})
    # Only a successful join tool call counts; a refused takeover does not.
    with bridge.open("a", encoding="utf-8") as stream:
        stream.write(
            json.dumps({"event": "tool_call", "tool": "join", "phase": "error", "error": "refused"})
            + "\n"
        )
    assert not CLI.launch_joined(log, "bob", {"event": "start", "telemetry_offset": after_join})


def test_launch_conversation_keeps_to_the_launchs_own_rows() -> None:
    """#571: a later conversation row belongs to the launch that preceded it."""

    rows: list[dict[str, Any]] = [
        {"event": "start", "conversation_id": None},
        {"event": "conversation", "conversation_id": "conversation-a"},
        {"event": "resume", "conversation_id": "conversation-b"},
        {"event": "conversation", "conversation_id": "conversation-c"},
    ]
    assert CLI.launch_conversation(rows, 0) == "conversation-a"
    assert CLI.launch_conversation(rows, 2) == "conversation-b"


def test_saved_join_matches_only_the_resumed_conversation() -> None:
    rows: list[dict[str, Any]] = [
        {"event": "start", "conversation_id": "conversation-a"},
        {"event": "joined", "conversation_id": "conversation-a"},
        {"event": "joined", "conversation_id": "conversation-b"},
    ]
    assert CLI.saved_join(rows, "conversation-a")
    assert CLI.saved_join(rows, "conversation-b")
    assert not CLI.saved_join(rows, "conversation-c")
    assert not CLI.saved_join(rows, None)
    assert not CLI.saved_join([{"event": "joined"}], "conversation-a")


def test_orchestrator_resume_matches_its_recorded_join(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0"]))
    active = {"workflow": workflow(), "agents": [], "orchestrator": {"name": "alice"}}
    done = {"workflow": workflow("done"), "agents": []}
    hub = FakeOrchestratorHub(after_launches(area, active, active, done))

    assert (
        invoke(
            start_words(area, "alice", "orchestrator", "claude-code"),
            programs=programs(area),
            reader=hub,
            workspace=workspace_of(area),
        )
        == 0
    )

    text = launches(area)[1]["argv"][-1]
    assert text == CLI.continuation("alice", "orchestrator", joined=True)
    assert 'join(name="alice", role="orchestrator", takeover=true)' in text
    assert "Then call get_state" in text and "On resume" in text


@pytest.mark.parametrize("evidence", ["current", "earlier-child", "other-run", "other-hub"])
def test_orchestrator_uses_only_its_current_launchs_workflow_done_record(
    tmp_path: Path, evidence: str
) -> None:
    def unavailable(_method: str) -> dict[str, Any]:
        raise ConnectionRefusedError("hub shut down")

    reader = FakeOrchestratorHub(unavailable)
    args = argparse.Namespace(
        agent="alice",
        role="orchestrator",
        harness="claude-code",
        command=[sys.executable],
        sessions=tmp_path / "alice.jsonl",
        read_retries=1,
    )
    launcher = CLI.JoinedOrchestrator(args, reader)
    launcher.hub_id = HUB
    launcher.workflow_id = WORKFLOW
    launcher.run_id = RUN
    telemetry = CLI.bridge_telemetry(tmp_path, "alice")
    row = {
        "event": "workflow_done",
        "agent": "alice",
        "run_id": "other-run" if evidence == "other-run" else RUN,
        "hub_id": "other-hub" if evidence == "other-hub" else HUB,
    }
    telemetry.write_text(json.dumps(row) + "\n", encoding="utf-8")
    launcher.join_offset = telemetry.stat().st_size if evidence == "earlier-child" else 0

    if evidence == "current":
        assert launcher.resumable(0, 0) == "done"
        stop = json.loads(args.sessions.read_text(encoding="utf-8"))
        assert stop["event"] == "stop" and stop["reason"] == "done" and stop["run_id"] == RUN
    else:
        with pytest.raises(LAUNCHER.Stop) as stopped:
            launcher.resumable(0, 0)
        assert stopped.value.code == LAUNCHER.EXIT_HUB_UNREADABLE


def test_orchestrator_scans_skip_the_bridge_rows_her_own_calls_leave(tmp_path: Path) -> None:
    """#786: her new tool_call rows never read as this launch's join or completion."""

    def unavailable(_method: str) -> dict[str, Any]:
        raise ConnectionRefusedError("hub shut down")

    reader = FakeOrchestratorHub(unavailable)
    args = argparse.Namespace(
        agent="alice",
        role="orchestrator",
        harness="claude-code",
        command=[sys.executable],
        sessions=tmp_path / "alice.jsonl",
        read_retries=1,
    )
    launcher = CLI.JoinedOrchestrator(args, reader)
    launcher.hub_id = HUB
    launcher.workflow_id = WORKFLOW
    launcher.run_id = RUN
    launcher.join_offset = 0
    telemetry = CLI.bridge_telemetry(tmp_path, "alice")

    def tool_row(tool: str, phase: str, **extra: Any) -> dict[str, Any]:
        return {"event": "tool_call", "agent": "alice", "tool": tool, "phase": phase} | extra

    rows = [
        {"event": "session_started", "agent": "alice"},
        tool_row("join", "start"),
        tool_row("join", "success", outcome="registered"),
        tool_row("wait_for_event", "start"),
        tool_row("wait_for_event", "success", outcome="success"),
        tool_row("submit_closeout_report", "start"),
        tool_row("submit_closeout_report", "success", outcome="success"),
        tool_row("get_statement", "start"),
        tool_row("get_statement", "success", outcome="success"),
        {"event": "workflow_done", "agent": "alice", "hub_id": HUB, "run_id": RUN},
    ]

    def write(rows: list[dict[str, Any]]) -> None:
        telemetry.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    # Without her join row the extra rows prove no join, and no completion.
    write(
        [row for row in rows if row.get("tool") != "join" and row.get("event") != "workflow_done"]
    )
    assert not CLI.launch_joined(args.sessions, "alice", {"event": "start", "telemetry_offset": 0})
    assert not launcher.bridge_completed_run()
    # With them, both scans still find their own row among the tool_call rows.
    write(rows)
    assert CLI.launch_joined(args.sessions, "alice", {"event": "start", "telemetry_offset": 0})
    launcher.scan_join(0)
    assert launcher.joined
    assert launcher.resumable(0, 0) == "done"
    stop = [json.loads(line) for line in args.sessions.read_text(encoding="utf-8").splitlines()][-1]
    assert stop["event"] == "stop" and stop["reason"] == "done" and stop["run_id"] == RUN


@pytest.mark.parametrize(
    "evidence", ["current", "earlier-child", "other-hub", "other-agent", "report-request-only"]
)
def test_worker_uses_only_its_current_launchs_release_record(tmp_path: Path, evidence: str) -> None:
    """#705: a released joined worker survives a hub stopped after done."""

    def unavailable(_method: str) -> dict[str, Any]:
        raise ConnectionRefusedError("hub shut down")

    reader = FakeHub(unavailable)
    args = argparse.Namespace(
        agent="bob",
        role="worker",
        harness="claude-code",
        command=[sys.executable],
        sessions=tmp_path / "bob.jsonl",
        read_retries=1,
        telemetry=None,
    )
    launcher = CLI.JoinedWorker(args, reader)
    launcher.hub_id = HUB
    launcher.workflow_id = WORKFLOW
    launcher.run_id = RUN
    telemetry = CLI.bridge_telemetry(tmp_path, "bob")
    row = {
        "event": "tool_call",
        "tool": "await_assignment",
        "phase": "success",
        "outcome": "release",
        "agent": "charlie" if evidence == "other-agent" else "bob",
        "hub_id": "other-hub" if evidence == "other-hub" else HUB,
    }
    report_request = row | {"outcome": "success", "agent": "bob", "hub_id": HUB}
    report_submission = report_request | {
        "tool": "submit_closeout_report",
        "outcome": "success",
    }
    records = [report_request, report_submission]
    if evidence != "report-request-only":
        records.append(row)
    telemetry.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    launcher.join_offset = telemetry.stat().st_size if evidence == "earlier-child" else 0

    if evidence == "current":
        assert launcher.resumable(0, 0) == "done"
        stop = json.loads(args.sessions.read_text(encoding="utf-8"))
        assert stop["event"] == "stop" and stop["reason"] == "released"
    else:
        with pytest.raises(LAUNCHER.Stop) as stopped:
            launcher.resumable(0, 0)
        assert stopped.value.code == LAUNCHER.EXIT_HUB_UNREADABLE


def test_orchestrator_that_never_joins_stops(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FAKE_BRIDGE_JOIN", raising=False)
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0"]))
    queued: dict[str, Any] = {"workflow": workflow("queued"), "agents": [], "orchestrator": None}
    code = invoke(
        start_words(area, "alice", "orchestrator", "claude-code"),
        programs=programs(area),
        reader=FakeOrchestratorHub(after_launches(area, queued)),
        workspace=workspace_of(area),
    )
    assert code == LAUNCHER.EXIT_NEVER_JOINED
    assert len(launches(area)) == 1
    rows = [
        json.loads(line) for line in (area["sessions"] / "alice.jsonl").read_text().splitlines()
    ]
    assert rows[-1]["reason"] == "never_joined"
    assert not any(row["event"] == "wait" for row in rows)


def test_an_earlier_release_and_finished_run_do_not_stop_a_new_start(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0"]))
    earlier = {"workflow": workflow("done"), "agents": [agent_row("released", context="old")]}
    joined = {"workflow": workflow(), "agents": [agent_row("released", context="new")]}
    hub = FakeHub(after_launches(area, earlier, joined))

    code = invoke(
        start_words(area, "bob", "implementer", "claude-code"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 0
    assert len(launches(area)) == 1
    log = rows(area)
    assert log[0]["workflow_id"] is None  # the finished run was never pinned
    assert log[-1]["reason"] == "released" and log[-1]["run_id"] == RUN


@pytest.mark.parametrize(
    ("harness_code", "output_line", "expected_reason"),
    [
        (
            # r1-3: a distinct nonzero code, so normalizing the code to a
            # boolean fails here. r1-2: the routine step_finish lifecycle
            # event after the cancellation line must not replace it.
            23,
            "Cancelled a request for input this run cannot answer: Web Search\n"
            + json.dumps({"type": "step_finish", "sessionID": "ses_7Fa9b2C"}),
            "Cancelled a request for input this run cannot answer: Web Search",
        ),
        (
            1,
            json.dumps(
                {
                    "type": "error",
                    "sessionID": "ses_released401",
                    "error": {
                        "type": "provider.auth",
                        "message": "API key expired",
                        "status": 401,
                        "response": {
                            "body": json.dumps(
                                {
                                    "error": {
                                        "type": "authentication_error",
                                        "code": "api_key_expired",
                                    }
                                }
                            )
                        },
                    },
                }
            ),
            "provider error 401 authentication_error api_key_expired",
        ),
        (
            # r1-1: an HTTP 400 code is any string; whitespace inside it is
            # cleaned to the one-line stop-row/note form like any other reason.
            1,
            json.dumps(
                {
                    "type": "error",
                    "sessionID": "ses_released400",
                    "error": {
                        "type": "provider.request",
                        "status": 400,
                        "response": {
                            "body": json.dumps(
                                {
                                    "error": {
                                        "type": "invalid_request_error",
                                        "code": "bad code\nsecond line\twith tab",
                                    }
                                }
                            )
                        },
                    },
                }
            ),
            "provider error 400 invalid_request_error bad code second line with tab",
        ),
        (
            # r2-1: a non-string (unhashable) JSON type must not end the relay;
            # the cancellation line after it is still relayed and used.
            23,
            json.dumps({"type": ["step_finish"], "sessionID": "ses_7Fa9b2C"})
            + "\nCancelled a request for input this run cannot answer: Web Search",
            "Cancelled a request for input this run cannot answer: Web Search",
        ),
        (0, "Cancelled a request for input this run cannot answer: Web Search", None),
    ],
)
def test_released_worker_distinguishes_harness_exit(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    harness_code: int,
    output_line: str,
    expected_reason: str | None,
) -> None:
    """#1069: a hub release ends the launcher 0 whatever the harness exited with.

    The harness's own exit code stays on its exit row, is repeated as
    ``harness_exit_code`` on the stop row, and a nonzero exit surfaces the
    harness's reason when one is available; it never triggers a resume.
    """

    use_harness("opencode", monkeypatch)
    monkeypatch.setenv("FAKE_OUTPUT_LINE", output_line)
    monkeypatch.setenv("FAKE_PLAN", json.dumps([f"exit:{harness_code}"]))
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released")]}
    hub = FakeHub(after_launches(area, active, released))

    code = invoke(
        start_words(area, "bob", "implementer", "opencode"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 0
    assert len(launches(area)) == 1
    log = rows(area)
    exits = [row for row in log if row["event"] == "exit"]
    assert exits[-1]["exit_code"] == harness_code
    stop = log[-1]
    assert stop["event"] == "stop" and stop["reason"] == "released"
    assert stop["harness_exit_code"] == harness_code
    captured = capsys.readouterr()
    err = captured.err
    assert "output relay ended unexpectedly" not in err
    assert "bob was released by the hub" in err
    if expected_reason is None:
        assert "harness_reason" not in stop
        assert "harness exited" not in err
    else:
        assert stop["harness_reason"] == expected_reason
        assert f"harness exited {harness_code} ({expected_reason})" in err
        if expected_reason.startswith("Cancelled"):
            assert expected_reason in captured.out


def test_provider_reason_is_cleaned_and_bounded(tmp_path: Path) -> None:
    """r1-1: the structured reason gets the same one-line bound as relayed output."""

    def unavailable(_method: str) -> dict[str, Any]:
        raise ConnectionRefusedError("hub shut down")

    args = argparse.Namespace(
        agent="bob",
        role="worker",
        harness="opencode",
        command=[sys.executable],
        sessions=tmp_path / "bob.jsonl",
        read_retries=1,
        telemetry=None,
        hub_url="http://127.0.0.1:9",
        token_file=tmp_path / "token",
    )
    launcher = CLI.JoinedWorker(args, FakeHub(unavailable))
    launcher.provider_observation = [
        (None, ("unknown", 400, "invalid_request_error", "bad\ncode " + "x" * 400, False))
    ]
    launcher.last_exit_code = 23

    raw = "provider error 400 invalid_request_error bad code " + "x" * 400
    expected = raw[:297] + "..."
    assert len(expected) == 300
    assert launcher.harness_reason() == expected
    assert launcher.terminal_harness_fields()["harness_reason"] == expected
    assert "\n" not in expected


def test_harness_lifecycle_line_rejects_non_string_types() -> None:
    """r2-1: only a string type can be a lifecycle event; other JSON shapes are output."""

    assert LAUNCHER.is_harness_lifecycle_line('{"type": "step_finish"}')
    assert not LAUNCHER.is_harness_lifecycle_line('{"type": ["step_finish"]}')
    assert not LAUNCHER.is_harness_lifecycle_line('{"type": {"name": "step_finish"}}')
    assert not LAUNCHER.is_harness_lifecycle_line('{"type": 3}')
    assert not LAUNCHER.is_harness_lifecycle_line('{"type": null}')
    assert not LAUNCHER.is_harness_lifecycle_line('{"type": "text"}')
    assert not LAUNCHER.is_harness_lifecycle_line("not json")


def test_a_done_workflow_names_the_fresh_start_and_never_resumes(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#465/#660: per-workflow supervision stops at done and says how to relaunch."""

    use_harness("claude-code", monkeypatch)
    active = {"workflow": workflow(), "agents": [agent_row()]}
    done = {"workflow": workflow("done"), "agents": [agent_row("idle", context="c1")]}
    hub = FakeHub(after_launches(area, active, done))

    code = invoke(
        start_words(area, "bob", "implementer", "claude-code"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 0
    assert len(launches(area)) == 1
    err = capsys.readouterr().err
    assert f"workflow {RUN} is done; this launcher supervised that workflow only" in err
    assert "The hub keeps the agent row joined" in err
    assert "Start a fresh launcher (agent-launcher.py start bob ...)" in err
    assert "never resumed for another workflow" in err
    log = rows(area)
    assert log[0]["workflow_id"] == WORKFLOW
    assert log[-1]["event"] == "stop" and log[-1]["reason"] == "done"


@pytest.mark.parametrize(("agent", "role"), [("bob", "implementer"), ("alice", "orchestrator")])
def test_a_released_abandoned_run_never_auto_resumes(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, agent: str, role: str
) -> None:
    use_harness("claude-code", monkeypatch)
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    active = {"workflow": workflow(), "agents": [agent_row()]}
    abandoned = {
        "workflow": workflow("abandoned"),
        "agents": [agent_row("released")],
        "latest_abandoned_run": {
            "workflow_id": WORKFLOW,
            "run_id": RUN,
            "status": "abandoned",
            "on_done": "release",
        },
    }
    answer = after_launches(area, active, abandoned)
    reader = FakeOrchestratorHub(answer) if role == "orchestrator" else FakeHub(answer)
    assert (
        invoke(
            start_words(area, agent, role, "claude-code"),
            programs=programs(area),
            reader=reader,
            workspace=workspace_of(area),
        )
        == 0
    )
    assert len(launches(area)) == 1
    expected = "abandoned" if role == "orchestrator" else "released"
    assert rows(area, agent)[-1]["reason"] == expected


@pytest.mark.parametrize(("agent", "role"), [("bob", "implementer"), ("alice", "orchestrator")])
@pytest.mark.parametrize(
    ("policy", "queued"), [("release", True), ("standby", True), ("standby", False)]
)
def test_an_abandoned_run_reconciles_before_a_successor_starts(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    role: str,
    policy: str,
    queued: bool,
) -> None:
    use_harness("claude-code", monkeypatch)
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0"]))
    previous = {"workflow_id": WORKFLOW, "run_id": RUN, "status": "abandoned", "on_done": policy}
    active = {"workflow": workflow(), "agents": [agent_row()]}
    successor = workflow("active", id="wf-2", run_id="run-2")
    terminal = {
        "workflow": successor | {"status": "queued"} if queued else workflow("abandoned"),
        "agents": [agent_row()],
        "latest_abandoned_run": previous,
    }
    moved = terminal | {"workflow": successor}
    answer = after_launches(area, active, terminal, moved)
    reader = FakeOrchestratorHub(answer) if role == "orchestrator" else FakeHub(answer)
    assert (
        invoke(
            start_words(area, agent, role, "claude-code"),
            programs=programs(area),
            reader=reader,
            workspace=workspace_of(area),
        )
        == 0
    )
    assert len(launches(area)) == 2
    log = rows(area, agent)
    resumed = [row for row in log if row["event"] == "resume"]
    assert len(resumed) == 1 and resumed[0]["workflow_id"] == WORKFLOW
    assert log[-1]["reason"] == "abandoned" and log[-1]["workflow_id"] == WORKFLOW


def test_a_successor_started_before_the_exit_ends_only_the_pinned_workflow(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#660: run A done and run B activated while A's child ran is still A's end."""

    use_harness("claude-code", monkeypatch)
    successor = {"id": "wf-2", "run_id": "run-2", "status": "active"}
    active = {"workflow": workflow(), "agents": [agent_row()]}
    moved = {"workflow": successor, "agents": [agent_row("idle", context="c1")]}
    hub = FakeHub(after_launches(area, active, moved))

    code = invoke(
        start_words(area, "bob", "implementer", "claude-code"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 0
    assert len(launches(area)) == 1
    err = capsys.readouterr().err
    assert f"workflow {RUN} is no longer the hub's live workflow" in err
    assert "moved to wf-2 run-2" in err
    assert "never resumed for another workflow" in err
    log = rows(area)
    assert log[0]["workflow_id"] == WORKFLOW and log[-1]["workflow_id"] == WORKFLOW
    assert log[-1]["reason"] == "done"


def test_a_fresh_start_after_standby_supervises_only_the_new_workflow(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#660: the next run gets a fresh conversation, not the finished run's context."""

    use_harness("claude-code", monkeypatch)
    first_active = {"workflow": workflow(), "agents": [agent_row()]}
    first_done = {"workflow": workflow("done"), "agents": [agent_row("idle")]}
    assert (
        invoke(
            start_words(area, "bob", "implementer", "claude-code"),
            programs=programs(area),
            reader=FakeHub(after_launches(area, first_active, first_done)),
            workspace=workspace_of(area),
        )
        == 0
    )
    (first,) = launches(area)
    first_start = next(row for row in rows(area) if row["event"] == "start")
    # Each start is a new conversation, so reset the fake's launch counter.
    (area["harness_dir"] / "launches.jsonl").unlink()

    successor = {"id": "wf-2", "run_id": "run-2", "status": "active"}
    second_active = {"workflow": successor, "agents": [agent_row("idle", context="c1")]}
    second_done = {
        "workflow": successor | {"status": "done"},
        "agents": [agent_row("idle", context="c1")],
    }
    assert (
        invoke(
            start_words(area, "bob", "implementer", "claude-code"),
            programs=programs(area),
            reader=FakeHub(after_launches(area, second_active, second_done)),
            workspace=workspace_of(area),
        )
        == 0
    )

    (second,) = launches(area)
    starts = [row for row in rows(area) if row["event"] == "start"]
    assert len(starts) == 2
    assert starts[1]["workflow_id"] == "wf-2" and starts[1]["run_id"] == "run-2"
    assert starts[1]["conversation_id"] != first_start["conversation_id"]
    # A fresh join line, never a continuation or replay of the earlier kickoff.
    assert second["argv"][-1] == CLI.join_line("bob", "implementer")
    assert "--resume" not in second["argv"]
    assert first["argv"][-1] == CLI.join_line("bob", "implementer")


@pytest.mark.parametrize("state", ["paused", "escalated"])
def test_paused_stops_but_escalated_keeps_supervising(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    state: str,
) -> None:
    """#660: a pause ends supervision; escalation stays with the operator's decision."""

    use_harness("claude-code", monkeypatch)
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0", "exit:0"]))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    active = {"workflow": workflow(), "agents": [agent_row()]}
    paused = {"workflow": workflow("paused"), "agents": [agent_row()]}
    escalated = {"workflow": workflow("escalated"), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}

    if state == "paused":
        hub = FakeHub(after_launches(area, active, paused))
    else:
        hub = FakeHub(after_launches(area, active, escalated, released))
    code = invoke(
        start_words(area, "bob", "implementer", "claude-code"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    if state == "paused":
        assert code == LAUNCHER.EXIT_PAUSED
        assert len(launches(area)) == 1
        assert rows(area)[-1]["reason"] == "paused"
        assert "workflow paused" in capsys.readouterr().err
    else:
        assert code == 0
        assert len(launches(area)) == 2
        resumed = launches(area)[1]
        assert resumed["argv"][-1] == CLI.continuation("bob", "implementer", joined=True)
        assert rows(area)[-1]["reason"] == "released"


@pytest.mark.parametrize("case", ["wrong-hub", "unexpected-workflow"])
def test_a_manual_resume_refuses_a_different_hub_or_workflow(
    area: dict[str, Path], case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """#660: manual resume keeps the strict identity guards; a new run needs a start."""

    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00060"
    now = datetime.now(UTC)
    if case == "wrong-hub":
        saved_log(
            area,
            conversation,
            now - timedelta(minutes=10),
            now - timedelta(minutes=1),
            hub_id="another-hub",
            workflow_id=WORKFLOW,
        )
        live = {"workflow": workflow(), "agents": []}
    else:
        saved_log(
            area,
            conversation,
            now - timedelta(minutes=10),
            now - timedelta(minutes=1),
            workflow_id=WORKFLOW,
        )
        live = {"workflow": {"id": "wf-2", "run_id": "run-2", "status": "active"}, "agents": []}
    payload = {"hub_id": HUB} | live
    hub = snapshotting(FakeHub(lambda method: payload))

    code = invoke(
        ["resume", "bob", "--hub", str(area["checkout"]), "--read-retry-delay-s", "0"],
        programs=programs(area),
        reader=hub,
    )

    assert code == LAUNCHER.EXIT_CANNOT_RESUME
    assert launches(area) == []
    assert (
        "The reachable hub/workflow differs from the saved run or has disappeared"
        in capsys.readouterr().err
    )


def test_every_harness_has_a_checked_adapter_matrix() -> None:
    """#465/#660: the documented adapter contract matches each code path."""

    assert set(CLI.ADAPTERS) == set(CLI.PROGRAMS)
    for harness, adapter in CLI.ADAPTERS.items():
        _, prompted = CLI.interactive_start(
            harness,
            ["program", "x"],
            [],
            [],
            [],
            [],
            prompt="Join robomate.",
            session_id="session-id",
        )
        assert prompted == (harness in CLI.PROMPTED_HARNESSES)
        resumed = CLI.interactive_resume(
            harness, ["program", "x"], [], [], [], [], "exact-conversation"
        )
        assert "exact-conversation" in resumed
        assert "start" in adapter["interactive"] and "resume" in adapter["interactive"]
        assert adapter["capture"]
        assert (harness in CLI.ASK_HARNESSES) == adapter["ask"].startswith("supported")
        assert "mcp" in adapter["ask"].lower()


def test_the_launcher_help_states_the_per_workflow_contract(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """r1-3 on #660: the acceptance command's help names the lifecycle, not only the docstring."""

    with pytest.raises(SystemExit) as stopped:
        CLI.parse(["--help"])
    assert stopped.value.code == 0
    out = capsys.readouterr().out
    assert "Supervision is per workflow: done and release stops name a fresh start" in out
    assert "a queued or new run needs new launchers" in out


@pytest.mark.parametrize("instance", [None, "old-instance"])
def test_a_reused_hub_row_does_not_count_as_a_worker_join(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, instance: str | None
) -> None:
    """#546: an earlier run's released row must not resume a worker that never joined."""

    use_harness("claude-code", monkeypatch)
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0"]))
    stale = agent_row("released", context="old", name="charlie")
    # A released row keeps its worker instance unless a clean detach or the next
    # run's sweep clears it; the unchanged instance must not count as a join.
    stale["activity"] = {"instance": instance}
    live = {"workflow": workflow(), "agents": [stale]}

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.info":
            return {"hub_id": HUB}
        return live

    code = invoke(
        start_words(area, "charlie", "implementer", "claude-code"),
        programs=programs(area),
        reader=FakeHub(answer, "charlie"),
        workspace=workspace_of(area),
    )

    assert code == LAUNCHER.EXIT_NEVER_JOINED
    assert len(launches(area)) == 1
    log = rows(area, "charlie")
    assert log[-1]["event"] == "stop" and log[-1]["reason"] == "never_joined"
    assert not any(row["event"] == "wait" for row in log)


def test_a_reused_hub_worker_that_joined_resumes(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#546: a new instance on the reused row is this child's join; recovery continues."""

    use_harness("claude-code", monkeypatch)
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0", "exit:0"]))
    earlier = {
        "workflow": workflow(),
        "agents": [agent_row("released", context="old", name="charlie")],
    }
    joined: dict[str, Any] = {
        "workflow": workflow(),
        "agents": [agent_row("busy", context="new", name="charlie")],
    }
    joined["agents"][0]["activity"] = {"instance": "instance-1"}
    released: dict[str, Any] = {
        "workflow": workflow(),
        "agents": [agent_row("released", context="new", name="charlie")],
    }
    released["agents"][0]["activity"] = {"instance": "instance-1"}
    hub = FakeHub(after_launches(area, earlier, joined, released), "charlie")

    code = invoke(
        start_words(area, "charlie", "implementer", "claude-code"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 0
    assert len(launches(area)) == 2
    # The bridge recorded no join, so the continuation stays the plain join.
    assert launches(area)[1]["argv"][-1] == CLI.continuation("charlie", "implementer", joined=False)
    log = rows(area, "charlie")
    assert log[-1]["event"] == "stop" and log[-1]["reason"] == "released"


def test_a_recorded_join_keeps_a_manual_worker_resume(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#546: a resumed conversation with a recorded join still takes over its seat."""

    use_harness("claude-code", monkeypatch)
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0", "exit:0"]))
    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00046"
    now = datetime.now(UTC)
    saved_log(
        area,
        conversation,
        now - timedelta(minutes=10),
        now - timedelta(minutes=1),
        agent="charlie",
    )
    with (area["sessions"] / "charlie.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                {
                    "agent": "charlie",
                    "harness": "claude-code",
                    "role": "implementer",
                    "event": "joined",
                    "timestamp": (now - timedelta(minutes=2)).isoformat(),
                    "conversation_id": conversation,
                    "hub_id": HUB,
                    "workflow_id": None,
                    "run_id": None,
                }
            )
            + "\n"
        )
    live = workflow(created=(now - timedelta(minutes=5)).isoformat())
    active = {"workflow": live, "agents": [agent_row(name="charlie")]}
    joined: dict[str, Any] = {
        "workflow": live,
        "agents": [agent_row("busy", context="new", name="charlie")],
    }
    joined["agents"][0]["activity"] = {"instance": "instance-1"}
    released: dict[str, Any] = {
        "workflow": live,
        "agents": [agent_row("released", context="new", name="charlie")],
    }
    released["agents"][0]["activity"] = {"instance": "instance-1"}
    hub = snapshotting(
        FakeHub(
            after_attempts(
                area,
                active,
                joined,
                released,
                events=("manual_resume", "resume"),
                agent="charlie",
            )
        ),
        "charlie",
    )

    code = invoke(
        [
            "resume",
            "charlie",
            "--hub",
            str(area["checkout"]),
            "--read-retry-delay-s",
            "0",
            "--resume-session",
            conversation,
        ],
        programs=programs(area),
        reader=hub,
    )

    assert code == 0
    _, resumed = launches(area)
    assert resumed["argv"][-1] == CLI.continuation("charlie", "implementer", joined=True)
    assert 'join(name="charlie", role="implementer", takeover=true)' in resumed["argv"][-1]


def test_a_hand_resume_appends_whole_lines_to_the_runs_agent_log(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#791: the recorded run log gets the first launch, then manual_resume, then resumed output."""

    use_harness("claude-code", monkeypatch)
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0"]))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_ID_LINE", json.dumps({"type": "result", "text": "resumed output"}))
    logs = area["root"] / "run" / "logs"
    logs.mkdir(parents=True)
    record_run_settings(area, logs)
    log = logs / "bob.log"
    fallback = area["root"] / "fallback.log"
    hub = snapshotting(
        FakeHub(
            after_attempts(
                area,
                {"workflow": workflow(), "agents": [agent_row()]},
                {"workflow": workflow(), "agents": [agent_row()]},
                {"workflow": workflow(), "agents": [agent_row("released", context="c2")]},
                events=("start", "manual_resume"),
            )
        )
    )

    # What start-run.py does with a launcher's stdout and stderr.
    with (
        log.open("a", encoding="utf-8") as stream,
        redirect_stdout(stream),
        redirect_stderr(stream),
    ):
        started = invoke(
            start_words(area, "bob", "implementer", "claude-code", "--max-resumes", "0"),
            programs=programs(area),
            reader=hub,
            workspace=workspace_of(area),
        )
    assert started == LAUNCHER.EXIT_RESUMES_SPENT
    assert log.read_text(encoding="utf-8").count("resumed output") == 1
    if os.name != "nt":
        log.chmod(0o640)

    code = invoke(
        [
            "resume",
            "bob",
            "--hub",
            str(area["checkout"]),
            "--read-retry-delay-s",
            "0",
            "--workflow-id",
            WORKFLOW,
            "--log-file",
            str(fallback),
        ],
        programs=programs(area),
        reader=hub,
    )

    assert code == 0
    # The terminal still shows the resumed output, and the recorded directory wins.
    captured = capsys.readouterr()
    assert "resumed output" in captured.out
    assert not fallback.exists()
    text = log.read_text(encoding="utf-8")
    assert text.count("resumed output") == 2
    manual = text.index("agent-launcher: manual_resume (claude-code)")
    assert text.index("resumed output") < manual < text.index("resumed output", manual)
    if os.name != "nt":
        assert log.stat().st_mode & 0o777 == 0o640


def record_run_settings(area: dict[str, Path], logs_dir: Path) -> None:
    """What start-run.py persists for Denise: the run's launcher log directory (#791)."""

    run_dir = area["state"] / "runs" / RUN
    (run_dir / "denise").mkdir(parents=True, exist_ok=True)
    (run_dir / "denise" / "settings.json").write_text(
        json.dumps({"schema_version": 1, "logs_dir": str(logs_dir)}), encoding="utf-8"
    )


def test_a_hand_resume_without_a_recorded_log_says_so(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#791: no recorded log directory means no copy, a message, and a working resume."""

    use_harness("claude-code", monkeypatch)
    now = datetime.now(UTC)
    saved_log(area, "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00047", now - timedelta(minutes=2), now)
    hub = snapshotting(
        FakeHub(
            after_attempts(
                area,
                {"workflow": workflow(), "agents": [agent_row(context="c1")]},
                {"workflow": workflow(), "agents": [agent_row("released", context="c2")]},
                events=("manual_resume",),
            )
        )
    )

    code = invoke(
        [
            "resume",
            "bob",
            "--hub",
            str(area["checkout"]),
            "--read-retry-delay-s",
            "0",
            "--workflow-id",
            WORKFLOW,
        ],
        programs=programs(area),
        reader=hub,
    )

    assert code == 0
    assert "this session records no run for bob" in capsys.readouterr().err
    assert not list(area["root"].rglob("bob.log"))


def test_a_hand_resume_with_an_unwritable_log_warns_and_continues(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#791: a log that cannot be opened warns, and the resume still runs."""

    use_harness("claude-code", monkeypatch)
    now = datetime.now(UTC)
    saved_log(
        area,
        "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00048",
        now - timedelta(minutes=2),
        now,
        run_id=RUN,
    )
    blocker = area["root"] / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    record_run_settings(area, blocker)
    hub = snapshotting(
        FakeHub(
            after_attempts(
                area,
                {"workflow": workflow(), "agents": [agent_row(context="c1")]},
                {"workflow": workflow(), "agents": [agent_row("released", context="c2")]},
                events=("manual_resume",),
            )
        )
    )

    code = invoke(
        [
            "resume",
            "bob",
            "--hub",
            str(area["checkout"]),
            "--read-retry-delay-s",
            "0",
            "--workflow-id",
            WORKFLOW,
        ],
        programs=programs(area),
        reader=hub,
    )

    assert code == 0
    assert "cannot append bob's output to" in capsys.readouterr().err


def test_the_log_file_fallback_is_used_when_no_log_is_recorded(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#791: --log-file is the fallback start-run prints when the run records none."""

    use_harness("claude-code", monkeypatch)
    monkeypatch.setenv("FAKE_ID_LINE", json.dumps({"type": "result", "text": "fallback output"}))
    now = datetime.now(UTC)
    saved_log(area, "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00049", now - timedelta(minutes=2), now)
    fallback = area["root"] / "fallback" / "bob.log"
    fallback.parent.mkdir()
    hub = snapshotting(
        FakeHub(
            after_attempts(
                area,
                {"workflow": workflow(), "agents": [agent_row(context="c1")]},
                {"workflow": workflow(), "agents": [agent_row("released", context="c2")]},
                events=("manual_resume",),
            )
        )
    )

    code = invoke(
        [
            "resume",
            "bob",
            "--hub",
            str(area["checkout"]),
            "--read-retry-delay-s",
            "0",
            "--workflow-id",
            WORKFLOW,
            "--log-file",
            str(fallback),
        ],
        programs=programs(area),
        reader=hub,
    )

    assert code == 0
    assert "fallback output" in fallback.read_text(encoding="utf-8")
    assert "no run log is known" not in capsys.readouterr().err


@pytest.mark.parametrize("content", [None, ""])
def test_resume_with_an_empty_log_refuses(area: dict[str, Path], content: str | None) -> None:
    if content is not None:
        area["sessions"].mkdir()
        (area["sessions"] / "bob.jsonl").write_text(content, encoding="utf-8")
    hub = FakeHub(lambda method: pytest.fail(f"read the hub: {method}"))

    code = invoke(
        ["resume", "bob", "--hub", str(area["checkout"])], programs=programs(area), reader=hub
    )

    assert code == LAUNCHER.EXIT_CANNOT_RESUME
    assert launches(area) == []
    assert hub.methods == []


def saved_log(
    area: dict[str, Path],
    conversation: str,
    started: datetime,
    exited: datetime,
    agent: str = "bob",
    **launch: object,
) -> None:
    area["sessions"].mkdir(exist_ok=True)
    common = {
        "agent": agent,
        "harness": "claude-code",
        "role": "implementer",
        "conversation_id": conversation,
        "hub_id": HUB,
        "workflow_id": None,
        "run_id": None,
    }
    lines = [
        common
        | {
            "event": "start",
            "timestamp": started.isoformat(),
            "pid": 999999,
            "model": "",
            "effort": "",
            "workdir": str(area["worktree"]),
            "interactive": False,
            **launch,
        },
        # Overrides apply to both rows, as the launcher records them on each.
        common | {"event": "exit", "timestamp": exited.isoformat(), "exit_code": 1, **launch},
    ]
    (area["sessions"] / f"{agent}.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )


def test_claude_lane_tmp_limit_is_72_and_only_checked_for_linux_claude(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#769: 72 is the byte limit, and other harnesses or platforms are out of scope."""

    monkeypatch.setattr(CLI.sys, "platform", "linux")
    assert CLI.common.CLAUDE_LANE_TMP_LIMIT == 72
    within = Path("/" + "x" * 71)
    over = Path("/" + "x" * 72)
    assert CLI.common.claude_lane_tmp_problem("claude-code", within, probe=False) is None
    problem = CLI.common.claude_lane_tmp_problem("claude-code", over, probe=False)
    assert problem is not None
    assert f"is {len(str(over))} bytes" in problem
    assert "at most 72" in problem
    assert CLI.common.claude_lane_tmp_problem("codex", over, probe=False) is None
    # The kernel limit is bytes: 61 characters can be 121 bytes.
    wide = Path("/" + "é" * 60)
    assert len(str(wide)) == 61 and len(os.fsencode(str(wide))) == 121
    wide_problem = CLI.common.claude_lane_tmp_problem("claude-code", wide, probe=False)
    assert wide_problem is not None
    assert "is 121 bytes" in wide_problem
    monkeypatch.setattr(CLI.sys, "platform", "win32")
    assert CLI.common.claude_lane_tmp_problem("claude-code", over, probe=False) is None


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Unix socket limits are checked on Linux"
)
def test_claude_lane_tmp_real_socket_binds_at_the_limit(short_lane_tmp: Path) -> None:
    """#769: a 72-character directory binds Claude's real socket name; 73 does not."""

    padding = 72 - len(str(short_lane_tmp)) - 1
    assert padding > 0
    within = short_lane_tmp / ("x" * padding)
    assert len(str(within)) == 72
    assert CLI.common.claude_lane_tmp_problem("claude-code", within) is None
    over = short_lane_tmp / ("x" * (padding + 1))
    assert len(str(over)) == 73
    problem = CLI.common.claude_lane_tmp_problem("claude-code", over)
    assert problem is not None
    assert "is 73 bytes" in problem
    assert "at most 72" in problem


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="uses /proc")
def test_claude_lane_tmp_reports_a_bind_failure_as_its_own_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#769: an OS error at an acceptable length is not blamed on the length."""

    monkeypatch.setattr(CLI.sys, "platform", "linux")
    problem = CLI.common.claude_lane_tmp_problem(
        "claude-code", Path("/proc/robomate-lane-tmp-missing")
    )

    assert problem is not None
    assert "cannot hold Claude Code's" in problem
    assert "at most 72" not in problem and "is 7" not in problem


def test_claude_start_refuses_a_lane_tmp_over_the_linux_socket_limit(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#769: name the length and limit before any harness starts or the hub is read."""

    monkeypatch.setattr(CLI.sys, "platform", "linux")
    lane_tmp = (area["root"] / ("long-" * 20)).resolve()
    released = {"workflow": workflow(), "agents": [agent_row("released")]}
    hub = FakeHub(after_launches(area, released))

    code = invoke(
        start_words(area, "bob", "implementer", "claude-code", "--lane-tmp-dir", str(lane_tmp)),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 2
    problem = capsys.readouterr().err
    assert f"lane tmp directory {lane_tmp} is {len(str(lane_tmp))} bytes" in problem
    assert "at most 72" in problem
    assert launches(area) == []
    assert hub.methods == []
    assert not (area["sessions"] / "bob.jsonl").exists()


def test_claude_start_with_an_accepted_lane_tmp_starts(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#769: a lane tmp directory the check accepts reaches the env and the launch row."""

    # This test is about the start path, not the bind; the boundary test above
    # owns the real socket, so no writable short root is needed here.
    monkeypatch.setattr(CLI.common, "claude_lane_tmp_problem", lambda *args, **kwargs: None)
    lane_tmp = (area["root"] / "lane tmp").resolve()
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0"]))
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, active, active, released))

    code = invoke(
        start_words(area, "bob", "implementer", "claude-code", "--lane-tmp-dir", str(lane_tmp)),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 0
    started = launches(area)
    assert started
    for launch in started:
        assert launch["env"]["TMPDIR"] == str(lane_tmp)
    assert rows(area)[0]["lane_tmp_dir"] == str(lane_tmp)


def test_claude_resume_refuses_a_saved_lane_tmp_over_the_linux_socket_limit(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#769: a saved over-long directory is refused before the hub is read."""

    monkeypatch.setattr(CLI.sys, "platform", "linux")
    lane_tmp = area["root"] / ("saved-" * 20)
    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00769"
    now = datetime.now(UTC)
    saved_log(
        area,
        conversation,
        now - timedelta(minutes=10),
        now - timedelta(minutes=1),
        lane_tmp_dir=str(lane_tmp),
    )
    live = workflow(created=(now - timedelta(minutes=5)).isoformat())
    status = after_launches(
        area,
        {"workflow": live, "agents": [agent_row()]},
        {"workflow": live, "agents": [agent_row("released", context="c2")]},
    )

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.snapshot":
            return {"hub_id": HUB, "workflow": live, "tasks": [], "taken_at": now.isoformat()}
        if method == "hub.questions":
            return {"questions": []}
        return status(method)

    hub = FakeHub(answer)
    code = invoke(
        ["resume", "bob", "--hub", str(area["checkout"])],
        programs=programs(area),
        reader=hub,
    )

    assert code == 2
    problem = capsys.readouterr().err
    assert f"lane tmp directory {lane_tmp} is {len(str(lane_tmp))} bytes" in problem
    assert "at most 72" in problem
    assert launches(area) == []
    assert hub.methods == []


def test_claude_resume_lane_tmp_override_is_used_and_recorded(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#769: resume can move a saved over-long directory without editing the log."""

    # The override mechanics are the subject; the real socket is the boundary
    # test's job, so a short writable root is not needed here.
    monkeypatch.setattr(CLI.common, "claude_lane_tmp_problem", lambda *args, **kwargs: None)
    long_lane = area["root"] / ("saved-" * 20)
    new_lane = (area["root"] / "new lane tmp").resolve()
    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00770"
    now = datetime.now(UTC)
    saved_log(
        area,
        conversation,
        now - timedelta(minutes=10),
        now - timedelta(minutes=1),
        lane_tmp_dir=str(long_lane),
    )
    live = workflow(created=(now - timedelta(minutes=5)).isoformat())
    status = after_launches(
        area,
        {"workflow": live, "agents": [agent_row()]},
        {"workflow": live, "agents": [agent_row("released", context="c2")]},
    )

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.snapshot":
            return {"hub_id": HUB, "workflow": live, "tasks": [], "taken_at": now.isoformat()}
        if method == "hub.questions":
            return {"questions": []}
        return status(method)

    code = invoke(
        [
            "resume", "bob", "--hub", str(area["checkout"]),
            "--read-retry-delay-s", "0",
            "--resume-session", conversation,
            "--lane-tmp-dir", str(new_lane),
        ],
        programs=programs(area),
        reader=FakeHub(answer),
    )  # fmt: skip

    assert code == 0
    (launch,) = launches(area)
    assert launch["env"]["TMPDIR"] == str(new_lane)
    manual = next(row for row in rows(area) if row["event"] == "manual_resume")
    assert manual["lane_tmp_dir"] == str(new_lane)


def test_resume_lane_tmp_dir_creates_the_new_directory_for_another_harness(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#769 r1-4: --lane-tmp-dir itself creates the replacement, not only the probe."""

    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00771"
    now = datetime.now(UTC)
    saved_log(
        area,
        conversation,
        now - timedelta(minutes=10),
        now - timedelta(minutes=1),
        harness="codex",
        lane_tmp_dir=str(area["root"] / "old lane tmp"),
    )
    lane_tmp = (area["root"] / "new lane tmp").resolve()
    assert not lane_tmp.exists()
    live = workflow(created=(now - timedelta(minutes=5)).isoformat())
    status = after_launches(
        area,
        {"workflow": live, "agents": [agent_row()]},
        {"workflow": live, "agents": [agent_row("released", context="c2")]},
    )

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.snapshot":
            return {"hub_id": HUB, "workflow": live, "tasks": [], "taken_at": now.isoformat()}
        if method == "hub.questions":
            return {"questions": []}
        return status(method)

    code = invoke(
        [
            "resume", "bob", "--hub", str(area["checkout"]),
            "--read-retry-delay-s", "0",
            "--resume-session", conversation,
            "--lane-tmp-dir", str(lane_tmp),
        ],
        programs=programs(area),
        reader=FakeHub(answer),
    )  # fmt: skip

    assert code == 0
    assert lane_tmp.is_dir()
    (launch,) = launches(area)
    assert launch["env"]["TMPDIR"] == str(lane_tmp)
    manual = next(row for row in rows(area) if row["event"] == "manual_resume")
    assert manual["lane_tmp_dir"] == str(lane_tmp)


def test_resume_reuses_the_lane_tmp_recorded_under_a_start_run_root(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#796: resume keeps the <root>/<run_id>/<agent> directory a start recorded."""

    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00772"
    lane_tmp = (area["root"] / "lanes" / "20261206_abcdef01" / "bob").resolve()
    now = datetime.now(UTC)
    saved_log(
        area,
        conversation,
        now - timedelta(minutes=10),
        now - timedelta(minutes=1),
        harness="codex",
        lane_tmp_dir=str(lane_tmp),
    )
    live = workflow(created=(now - timedelta(minutes=5)).isoformat())
    status = after_launches(
        area,
        {"workflow": live, "agents": [agent_row()]},
        {"workflow": live, "agents": [agent_row("released", context="c2")]},
    )

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.snapshot":
            return {"hub_id": HUB, "workflow": live, "tasks": [], "taken_at": now.isoformat()}
        if method == "hub.questions":
            return {"questions": []}
        return status(method)

    code = invoke(
        ["resume", "bob", "--hub", str(area["checkout"]), "--read-retry-delay-s", "0"],
        programs=programs(area),
        reader=FakeHub(answer),
    )

    assert code == 0
    (launch,) = launches(area)
    assert launch["env"]["TMPDIR"] == str(lane_tmp)
    manual = next(row for row in rows(area) if row["event"] == "manual_resume")
    assert manual["lane_tmp_dir"] == str(lane_tmp)


def test_resume_of_a_log_from_before_the_workflow_takes_the_run_from_the_hub(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00001"
    now = datetime.now(UTC)
    saved_log(area, conversation, now - timedelta(minutes=10), now - timedelta(minutes=1))
    created = (now - timedelta(minutes=5)).isoformat()
    live = workflow(created=created)
    resumed = {"workflow": live, "agents": [agent_row()]}
    released = {"workflow": live, "agents": [agent_row("released", context="c2")]}
    status = after_launches(area, resumed, released)

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.snapshot":
            return {"hub_id": HUB, "workflow": live, "tasks": [], "taken_at": now.isoformat()}
        if method == "hub.questions":
            return {"questions": []}
        return status(method)

    code = invoke(
        ["resume", "bob", "--hub", str(area["checkout"]), "--read-retry-delay-s", "0"],
        programs=programs(area),
        reader=FakeHub(answer),
    )

    assert code == 0
    (launch,) = launches(area)
    # No joined row was recorded for this conversation, so the resume asks for
    # the plain join line rather than a takeover (#512).
    text = CLI.continuation("bob", "implementer", joined=False)
    assert_streaming_claude_argv(launch["argv"], resume=conversation)
    assert launch["argv"][-1] == text
    assert "Join robomate as bob, implementer." in text
    assert "takeover=true" not in text and "task you still hold" not in text
    assert Path(launch["cwd"]).resolve() == area["worktree"].resolve()
    log = rows(area)
    recovery = next(row for row in log if row["event"] == "recovery")
    assert recovery["workflow_id"] == WORKFLOW
    manual = next(row for row in log if row["event"] == "manual_resume")
    assert manual["run_id"] == RUN and manual["workflow_id"] == WORKFLOW
    # The agent is never pointed at a file in the hub's state; the record stays there.
    assert not any("resume.md" in word for word in launch["argv"])
    assert "Before-snapshot" in (area["sessions"] / "bob-resume.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("recorded", ["the-resumed", "another", None])
def test_manual_resume_join_text_matches_the_recorded_conversation(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, recorded: str | None
) -> None:
    """Only a join recorded for this exact conversation makes a manual resume a takeover (#512)."""

    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00003"
    now = datetime.now(UTC)
    saved_log(area, conversation, now - timedelta(minutes=10), now - timedelta(minutes=1))
    if recorded is not None:
        row = {
            "agent": "bob",
            "harness": "claude-code",
            "role": "implementer",
            "event": "joined",
            "timestamp": (now - timedelta(minutes=2)).isoformat(),
            "conversation_id": conversation
            if recorded == "the-resumed"
            else "another-conversation",
            "hub_id": HUB,
            "workflow_id": None,
            "run_id": None,
        }
        with (area["sessions"] / "bob.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")
    joined = recorded == "the-resumed"
    live = workflow(created=(now - timedelta(minutes=5)).isoformat())
    status = after_launches(
        area,
        {"workflow": live, "agents": [agent_row()]},
        {"workflow": live, "agents": [agent_row("released", context="c2")]},
    )

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.snapshot":
            return {"hub_id": HUB, "workflow": live, "tasks": [], "taken_at": now.isoformat()}
        if method == "hub.questions":
            return {"questions": []}
        return status(method)

    code = invoke(
        [
            "resume",
            "bob",
            "--hub",
            str(area["checkout"]),
            "--read-retry-delay-s",
            "0",
            "--resume-session",
            conversation,
        ],
        programs=programs(area),
        reader=FakeHub(answer),
    )

    assert code == 0
    (launch,) = launches(area)
    text = CLI.continuation("bob", "implementer", joined=joined)
    assert_streaming_claude_argv(launch["argv"], resume=conversation)
    assert launch["argv"][-1] == text
    assert ('join(name="bob", role="implementer", takeover=true)' in text) == joined
    record = (area["sessions"] / "bob-resume.md").read_text(encoding="utf-8")
    assert f"Sent to the agent: {text}" in record


IDENTITY = ("HUB_HARNESS", "HUB_HARNESS_VERSION", "HUB_PROVIDER", "HUB_MODEL", "HUB_EFFORT")


@pytest.mark.parametrize(
    ("harness", "provider"), [("claude-code", "anthropic"), ("codex", "openai")]
)
def test_start_exports_identity_uv_cache_and_workers_to_every_launch(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, harness: str, provider: str
) -> None:
    """#402 and #285 carried into the joined launcher, which start-run.py uses (#268)."""

    use_harness(harness, monkeypatch)
    monkeypatch.setenv("HUB_MODEL", "an-ambient-claim")
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0"]))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("XDG_CACHE_HOME", str(area["root"] / "xdg-cache"))
    gh_cache = str(area["root"] / "xdg-cache" / "gh")
    active = {"workflow": workflow(), "agents": [agent_row(context="c1")]}
    final = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, active, active, final))
    cache = area["root"] / "run" / "tmp" / "bob" / "uv-cache"

    code = invoke(
        start_words(
            area,
            "bob",
            "implementer",
            harness,
            "--model",
            "m-1",
            "--effort",
            "high",
            "--harness-version",
            "9.9.9",
            "--uv-cache-dir",
            str(cache),
            "--pytest-workers",
            "3",
        ),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 0
    expected = {
        "HUB_HARNESS": harness,
        "HUB_HARNESS_VERSION": "9.9.9",
        "HUB_PROVIDER": provider,
        # The launcher's setting, never an ambient claim.
        "HUB_MODEL": "m-1",
        "HUB_EFFORT": "high",
    }
    telemetry = str((area["sessions"] / "bob-bridge.jsonl").resolve())
    for launch in launches(area):
        assert {key: launch["env"][key] for key in IDENTITY} == expected
        # A headless launch names its real mode, so the print profile is the one
        # Claude Code negotiates (#771).
        assert launch["env"]["HUB_HARNESS_MODE"] == (
            "print" if harness == "claude-code" else "headless"
        )
        assert launch["env"]["UV_CACHE_DIR"] == str(cache.resolve())
        assert launch["env"]["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "3"
        # Every harness's child env carries the launcher's hub-id pin (#511) and
        # its bridge telemetry log (#512).
        assert launch["env"]["ROBOMATE_HUB_ID"] == HUB
        assert launch["env"]["HUB_TELEMETRY_LOG"] == telemetry
        forwarded = [word for word in launch["argv"] if word.startswith("mcp_servers.robomate")]
        if harness == "codex":
            # Codex forwards nothing to an MCP server unless the entry names it,
            # so the pin and the telemetry log are named on argv too (#511, #512).
            assert forwarded == [
                'mcp_servers.robomate.env.HUB_HARNESS_MODE="headless"',
            ] + [
                f"mcp_servers.robomate.env.{key}={json.dumps(value)}"
                for key, value in expected.items()
            ] + [
                f"mcp_servers.robomate.env.HUB_TELEMETRY_LOG={json.dumps(telemetry)}",
                f"mcp_servers.robomate.env.ROBOMATE_HUB_ID={json.dumps(HUB)}",
            ]
            roots = next(
                word for word in launch["argv"] if word.startswith("sandbox_workspace_write.wr")
            )
            assert json.loads(roots.split("=", 1)[1])[-2:] == [str(cache.resolve()), gh_cache]
        else:
            assert forwarded == []
            settings = launch["argv"][launch["argv"].index("--settings") + 1]
            assert json.loads(settings)["sandbox"]["filesystem"]["allowWrite"] == [
                str(cache.resolve()),
                gh_cache,
            ]
    assert cache.is_dir()
    assert (area["root"] / "xdg-cache" / "gh").is_dir()
    if os.name != "nt":
        assert cache.stat().st_mode & 0o777 == 0o700
    launch_rows = [row for row in rows(area) if row["event"] in ("start", "resume")]
    assert len(launch_rows) == 2
    for row in launch_rows:
        assert row["harness_version"] == "9.9.9"
        assert row["uv_cache_dir"] == str(cache.resolve())
        assert row["pytest_workers"] == 3


def setup_command(code: str) -> str:
    words = [sys.executable, "-c", code]
    return subprocess.list2cmdline(words) if os.name == "nt" else shlex.join(words)


FAKE_UV = """\
import json, os, sys
from pathlib import Path
row = {"argv": sys.argv[1:], "cwd": os.getcwd(), "cache": os.environ.get("UV_CACHE_DIR")}
with Path(os.environ["UV_TEST_LOG"]).open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(row) + "\\n")
"""


def fake_uv(bin_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A stand-in ``uv`` first on PATH, recording each call; returns its JSONL log."""

    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "fake_uv.py"
    script.write_text(FAKE_UV, encoding="utf-8")
    if os.name == "nt":
        (bin_dir / "uv.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        (bin_dir / "uv").write_text(f"#!{sys.executable}\n{FAKE_UV}", encoding="utf-8")
        (bin_dir / "uv").chmod(0o755)
    log = bin_dir / "uv-calls.jsonl"
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("UV_TEST_LOG", str(log))
    return log


def uv_calls(log: Path) -> list[dict[str, Any]]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def start_agent(area: dict[str, Path], *options: str, agent: str = "bob") -> int:
    """Start one agent whose hub releases it after the harness has launched once."""

    active = {"workflow": workflow(), "agents": []}
    released = {"workflow": workflow(), "agents": [agent_row("released", name=agent)]}
    previous = len(launches(area))

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.info":
            return {"hub_id": HUB}
        return active if len(launches(area)) == previous else released

    return invoke(
        start_words(area, agent, "implementer", "claude-code", *options),
        programs=programs(area),
        reader=FakeHub(answer, agent),
        workspace=workspace_of(area),
    )


@pytest.mark.parametrize(
    "setting",
    [[], ["--workspace-setup", ""], ["--workspace-setup", "auto"], ["--workspace-setup", " AUTO "]],
    ids=["unset", "empty", "auto", "padded-auto"],
)
def test_workspace_setup_default_syncs_a_uv_project(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, setting: list[str]
) -> None:
    """#603/#682: blank and "auto" ask for the default, which prepares a uv worktree once."""

    (area["worktree"] / "uv.lock").write_text("", encoding="utf-8")
    log = fake_uv(area["root"] / "fake bin", monkeypatch)
    cache = area["root"] / "tmp" / "bob" / "uv-cache"

    assert start_agent(area, *setting, "--uv-cache-dir", str(cache)) == 0

    assert uv_calls(log) == [
        {
            "argv": ["sync", "--locked", "--all-packages", "--dev", "--compile-bytecode"],
            "cwd": str(area["worktree"]),
            "cache": str(cache),
        }
    ]
    assert len(launches(area)) == 1


@pytest.mark.parametrize(
    "setting",
    [[], ["--workspace-setup", ""], ["--workspace-setup", "auto"]],
    ids=["unset", "empty", "auto"],
)
def test_workspace_setup_default_leaves_a_non_uv_worktree_alone(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, setting: list[str]
) -> None:
    log = fake_uv(area["root"] / "fake bin", monkeypatch)

    assert start_agent(area, *setting) == 0

    assert uv_calls(log) == []
    assert len(launches(area)) == 1


@pytest.mark.parametrize("setting", ["none", " None "], ids=["none", "padded-none"])
def test_workspace_setup_none_disables_auto_even_with_uv_lock(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    """#682: "none" turns setup off, recorded as given so resume keeps it."""

    (area["worktree"] / "uv.lock").write_text("", encoding="utf-8")
    log = fake_uv(area["root"] / "fake bin", monkeypatch)

    assert start_agent(area, "--workspace-setup", setting) == 0

    assert uv_calls(log) == []
    assert len(launches(area)) == 1
    starts = [row for row in rows(area) if row["event"] == "start"]
    assert [row["workspace_setup"] for row in starts] == [setting]


@pytest.mark.parametrize(
    ("saved", "expected"),
    [("", 1), ("auto", 1), (None, 1), ("none", 0), (" None ", 0)],
    ids=["explicit-empty", "auto", "unrecorded", "none", "padded-none"],
)
def test_resume_keeps_the_recorded_workspace_setup(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    saved: str | None,
    expected: int,
) -> None:
    """#603/#682: "none" stays off; blank, auto or an old row resolves to the default."""

    (area["worktree"] / "uv.lock").write_text("", encoding="utf-8")
    log = fake_uv(area["root"] / "fake bin", monkeypatch)
    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00003"
    now = datetime.now(UTC)
    if saved is None:
        saved_log(area, conversation, now - timedelta(minutes=10), now - timedelta(minutes=1))
    else:
        saved_log(
            area,
            conversation,
            now - timedelta(minutes=10),
            now - timedelta(minutes=1),
            workspace_setup=saved,
        )
    live = workflow(created=(now - timedelta(minutes=5)).isoformat())
    status = after_launches(
        area,
        {"workflow": live, "agents": [agent_row()]},
        {"workflow": live, "agents": [agent_row("released", context="c2")]},
    )

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.snapshot":
            return {"hub_id": HUB, "workflow": live, "tasks": [], "taken_at": now.isoformat()}
        if method == "hub.questions":
            return {"questions": []}
        return status(method)

    code = invoke(
        ["resume", "bob", "--hub", str(area["checkout"]), "--read-retry-delay-s", "0"],
        programs=programs(area),
        reader=FakeHub(answer),
    )

    assert code == 0
    assert len(uv_calls(log)) == expected
    assert [call["argv"] for call in uv_calls(log)] == [
        ["sync", "--locked", "--all-packages", "--dev", "--compile-bytecode"]
    ] * expected


def test_workspace_setup_runs_per_start_and_failure_is_isolated(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The setup receives the assigned lane tmp as TMPDIR; the boundary test owns
    # the real socket bind, so this path does not need a writable short root.
    monkeypatch.setattr(CLI.common, "claude_lane_tmp_problem", lambda *args, **kwargs: None)
    cache = area["root"] / "tmp" / "bob" / "uv-cache"
    command = setup_command(
        "import json, os; from pathlib import Path; "
        "Path('setup.json').write_text(json.dumps([os.getcwd(), os.environ['UV_CACHE_DIR'], "
        "os.environ['TMPDIR']]))"
    )
    active = {"workflow": workflow(), "agents": []}

    def run(agent: str, *options: str) -> int:
        released = {"workflow": workflow(), "agents": [agent_row("released", name=agent)]}
        previous = len(launches(area))

        def answer(method: str) -> dict[str, Any]:
            if method == "hub.info":
                return {"hub_id": HUB}
            return active if len(launches(area)) == previous else released

        return invoke(
            start_words(area, agent, "implementer", "claude-code", *options),
            programs=programs(area),
            reader=FakeHub(answer, agent),
            workspace=workspace_of(area),
        )

    assert (
        run(
            "bob",
            "--workspace-setup",
            command,
            "--uv-cache-dir",
            str(cache),
            "--lane-tmp-dir",
            str(cache.parent),
        )
        == 0
    )
    assert json.loads((area["worktree"] / "setup.json").read_text()) == [
        str(area["worktree"]),
        str(cache),
        str(cache.parent),
    ]
    (area["worktree"] / "setup.json").unlink()
    assert run("charlie") == 0
    assert not (area["worktree"] / "setup.json").exists()
    before = len(launches(area))
    failing = setup_command("import sys; print('setup broke'); sys.exit(7)")
    assert run("denise", "--workspace-setup", failing) != 0
    assert "setup broke" in capsys.readouterr().err
    assert len(launches(area)) == before


@pytest.mark.parametrize(("option", "expected"), [([], "7"), (["--pytest-workers", "0"], None)])
def test_pytest_workers_zero_clears_an_inherited_budget(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    option: list[str],
    expected: str | None,
) -> None:
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "7")
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0"]))
    joined = {"workflow": workflow(), "agents": [agent_row("released", context="c1")]}
    hub = FakeHub(after_launches(area, {"workflow": workflow(), "agents": []}, joined))

    code = invoke(
        start_words(area, "bob", "implementer", "claude-code", *option),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 0
    (launch,) = launches(area)
    assert launch["env"]["PYTEST_XDIST_AUTO_NUM_WORKERS"] == expected
    # Without --harness-version the bridge reports the version as unknown, never a guess.
    assert launch["env"]["HUB_HARNESS_VERSION"] == ""
    assert rows(area)[0]["uv_cache_dir"] is None


def test_negative_pytest_workers_is_refused(area: dict[str, Path]) -> None:
    code = invoke(
        start_words(area, "bob", "implementer", "claude-code", "--pytest-workers", "-1"),
        programs=programs(area),
        reader=FakeHub(lambda method: pytest.fail(f"read the hub: {method}")),
        workspace=workspace_of(area),
    )

    assert code == 2
    assert launches(area) == []


@pytest.mark.parametrize(
    "option",
    [
        ("--warn-series-resets", "-1"),
        ("--max-series-resets", "-1"),
        ("--warn-series-resets", "6"),
        ("--warn-series-resets", "7", "--max-series-resets", "6"),
    ],
)
def test_invalid_series_reset_bounds_are_refused(
    area: dict[str, Path], option: tuple[str, ...]
) -> None:
    code = invoke(
        start_words(area, "bob", "implementer", "claude-code", *option),
        programs=programs(area),
        reader=FakeHub(lambda method: pytest.fail(f"read the hub: {method}")),
        workspace=workspace_of(area),
    )

    assert code == 2
    assert launches(area) == []


class _LauncherClock:
    """A fake monotonic clock whose sleep jumps immediately (launcher #1160 tests)."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def time(self) -> float:
        return self.now


def fast_exit_run(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    plan: list[str],
    phases: tuple[dict[str, Any], ...],
    agent: str = "bob",
    role: str = "implementer",
    extra: tuple[str, ...] = (),
) -> int:
    """Run a scripted fast-exit plan against hub phases keyed by launch count (#1043)."""

    monkeypatch.setenv("FAKE_PLAN", json.dumps(plan))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    hub = FakeHub(after_launches(area, *phases), agent)
    return invoke(
        start_words(area, agent, role, "claude-code", "--max-resumes", "20", *extra),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )


def fast_exit_phases(
    agent: str, role: str, *, progress: bool = False
) -> tuple[dict[str, Any], ...]:
    """Seven active phases then the terminal one, for a six-failure plan plus a clean run."""

    if progress:
        active = [
            {
                "workflow": workflow(),
                "agents": [
                    agent_row(
                        last_progress_at=f"2026-11-09T00:00:0{index}Z",
                        latest_note=f"progress {index}",
                    )
                ],
            }
            for index in range(7)
        ]
    else:
        active = [{"workflow": workflow(), "agents": [agent_row()]}] * 7
    final = (
        {"workflow": workflow("done"), "agents": []}
        if role == "orchestrator"
        else {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    )
    return (*active, final)


@pytest.mark.parametrize(
    ("agent", "role"),
    [("bob", "implementer"), ("alice", "orchestrator")],
)
def test_fast_exit_loop_stops_instead_of_backing_off_silently(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent: str,
    role: str,
) -> None:
    """#1043: four fast nonzero exits with an unchanged hub stop the launcher (#169 case)."""

    code = fast_exit_run(
        area,
        monkeypatch,
        ["exit:1"] * 6,
        fast_exit_phases(agent, role),
        agent=agent,
        role=role,
        extra=("--max-fast-exits", "4"),
    )

    assert code == LAUNCHER.EXIT_FAST_EXITS_SPENT
    assert len(launches(area)) == 4
    log = rows(area, agent)
    warnings = [row for row in log if row["event"] == "fast_exit_warning"]
    assert [(row["consecutive_fast_exits"]) for row in warnings] == [2]
    (cap,) = [row for row in log if row["event"] == "fast_exit_cap"]
    assert cap["consecutive_fast_exits"] == 4
    assert cap["exit_code"] == 1
    assert log[-1]["event"] == "stop"
    assert log[-1]["reason"] == "fast_exits_spent"
    err = capsys.readouterr().err
    assert "stuck in a fast-exit loop" in err
    assert "no hub-visible progress" in err


@pytest.mark.parametrize(
    ("agent", "role"),
    [("bob", "implementer"), ("alice", "orchestrator")],
)
def test_default_fast_exit_loop_keeps_retrying_past_a_usage_limit(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    role: str,
) -> None:
    """#1160: the default has no fast-exit cap, so a 45-minute limit loop recovers."""

    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1"] * 10 + ["exit:0"]))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_OUTPUT_LINE", "session limit reached; resets in 45 minutes")
    active = {"workflow": workflow(), "agents": [agent_row()]}
    final = (
        {"workflow": workflow("done"), "agents": []}
        if role == "orchestrator"
        else {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    )
    hub = FakeHub(after_launches(area, *([active] * 11 + [final])), agent)
    clock = _LauncherClock()
    monkeypatch.setattr(LAUNCHER, "time", clock)
    monkeypatch.setattr(WORKER, "time", clock)
    monkeypatch.setattr(CLI, "time", clock)

    code = invoke(
        start_words(
            area,
            agent,
            role,
            "claude-code",
            "--max-resumes",
            "20",
            "--resume-delay-s",
            "5",
            "--resume-total-s",
            str(12 * 60 * 60),
        ),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 0
    assert len(launches(area)) == 11
    assert clock.now - 1000.0 >= 45 * 60
    log = rows(area, agent)
    assert not [row for row in log if row["event"] == "fast_exit_cap"]
    assert hub.max_active_notices == 1
    assert [notice["attempts"] for notice in hub.notice_updates] == list(range(2, 11))
    first = hub.notice_updates[0]
    assert first["agent"] == agent and first["kind"] == "fast_exit"
    assert first["exit_code"] == 1
    assert first["last_harness_error"] == "session limit reached; resets in 45 minutes"
    assert first["next_retry_at"] and first["workflow_id"] == WORKFLOW
    assert hub.notices == {}
    assert [clear["cleared"] for clear in hub.notice_clears] == [True]


def test_fast_exit_operator_notice_is_one_and_clears_on_recovery(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1160: the warning raises one notice, and a recovered run clears it."""

    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:1", "exit:0", "exit:0"]))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_OUTPUT_LINE", "session limit reached")
    active = {"workflow": workflow(), "agents": [agent_row()]}
    final = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, *([active] * 4 + [final])))

    code = invoke(
        start_words(area, "bob", "implementer", "claude-code", "--max-resumes", "20"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 0
    assert len(launches(area)) == 4
    assert len(hub.notice_updates) == 1
    notice = hub.notice_updates[0]
    assert notice["agent"] == "bob" and notice["kind"] == "fast_exit"
    assert notice["exit_code"] == 1 and notice["attempts"] == 2
    assert notice["last_harness_error"] == "session limit reached"
    assert notice["next_retry_at"] and notice["workflow_id"] == WORKFLOW
    assert hub.max_active_notices == 1
    assert hub.notices == {}
    assert [clear["cleared"] for clear in hub.notice_clears] == [True]
    assert hub.notice_clears[-1]["reason"] == "recovered"
    log = rows(area, "bob")
    assert [row["event"] for row in log].count("fast_exit_notice") == 1
    assert [row["event"] for row in log].count("fast_exit_recovered") == 1


@pytest.mark.parametrize("mode", ["progress", "outlived"])
def test_fast_exit_notice_clears_while_a_recovered_run_is_still_up(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """#1160 r1-1/r1-3/r2-2: recovery clears the notice while the child runs."""

    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:1", "hang"]))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_OUTPUT_LINE", "session limit reached")
    monkeypatch.setattr(LAUNCHER, "NOTICE_WATCH_POLL_S", 0.05)
    monkeypatch.setattr(LAUNCHER, "NOTICE_PROGRESS_POLL_S", 0.0)
    active = {"workflow": workflow(), "agents": [agent_row()]}
    progress = {
        "workflow": workflow(),
        "agents": [
            agent_row(
                last_progress_at="2026-11-09T00:00:01Z",
                latest_note="resumed work",
            )
        ],
    }
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    third = progress if mode == "progress" else active
    hub = FakeHub(after_launches(area, active, active, active, third, released))
    clock = _LauncherClock()
    monkeypatch.setattr(LAUNCHER, "time", clock)
    monkeypatch.setattr(WORKER, "time", clock)
    monkeypatch.setattr(CLI, "time", clock)
    helper_errors: list[BaseException] = []

    def observe_and_release() -> None:
        try:
            wait_until_sync(
                lambda: len(launches(area)) == 3 and (area["harness_dir"] / "pid").exists(),
                "the third launch hangs",
            )
            wait_until_sync(
                lambda: bool(hub.notice_updates),
                "the notice is raised after the two fast exits",
            )
            # The notice is now active and the third child is still running.
            if mode == "outlived":
                assert hub.notices
                clock.now += 2 * 60 * 60
            wait_until_sync(
                lambda: not hub.notices and bool(hub.notice_clears),
                "recovery clears the notice while the child is still running",
            )
            assert len(launches(area)) == 3
            assert [row["event"] for row in rows(area)].count("exit") == 2
            assert [row["event"] for row in rows(area)].count("stop") == 0
            assert hub.notice_updates[-1]["attempts"] == 2
            assert hub.notice_clears[-1]["cleared"] is True
            assert hub.notice_clears[-1]["reason"] == "recovered"
        except BaseException as exc:
            helper_errors.append(exc)
        finally:
            pid_file = area["harness_dir"] / "pid"
            if pid_file.exists():
                with suppress(ValueError):
                    os.kill(int(pid_file.read_text(encoding="utf-8")), signal.SIGTERM)

    observer = threading.Thread(target=observe_and_release, daemon=True)
    observer.start()
    code = invoke(
        start_words(
            area,
            "bob",
            "implementer",
            "claude-code",
            "--max-resumes",
            "20",
        ),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )
    observer.join(LIVENESS_S)
    assert not observer.is_alive()
    assert not helper_errors
    assert code == 0
    log = rows(area)
    assert log[-1]["event"] == "stop" and log[-1]["reason"] == "released"
    assert [row["event"] for row in log].count("exit") == 4


@pytest.mark.parametrize(
    ("extra", "expected_code", "expected_reason"),
    [
        (
            ("--max-fast-exits", "4", "--warn-fast-exits", "2"),
            LAUNCHER.EXIT_FAST_EXITS_SPENT,
            "fast_exits_spent",
        ),
        (
            ("--max-resumes", "3"),
            LAUNCHER.EXIT_RESUMES_SPENT,
            "resumes_spent",
        ),
        (
            (
                "--max-resumes",
                "20",
                "--resume-delay-s",
                "5",
                "--resume-total-s",
                "60",
            ),
            LAUNCHER.EXIT_RESUMES_SPENT,
            "time_budget_spent",
        ),
    ],
    ids=["cap", "max-resumes", "time-budget"],
)
def test_fast_exit_notice_clears_when_the_launcher_stops(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: tuple[str, ...],
    expected_code: int,
    expected_reason: str,
) -> None:
    """#1160 r1-2/r2-1: every stop path clears the notice without reporting recovery."""

    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1"] * 6))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_OUTPUT_LINE", "session limit reached")
    clock = _LauncherClock()
    monkeypatch.setattr(LAUNCHER, "time", clock)
    monkeypatch.setattr(WORKER, "time", clock)
    monkeypatch.setattr(CLI, "time", clock)
    hub = FakeHub(after_launches(area, *fast_exit_phases("bob", "implementer")))

    code = invoke(
        start_words(area, "bob", "implementer", "claude-code", *extra),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == expected_code
    log = rows(area)
    assert log[-1]["event"] == "stop" and log[-1]["reason"] == expected_reason
    assert hub.notice_updates, "the warning threshold should have raised a notice"
    assert hub.notices == {}
    assert hub.notice_clears and hub.notice_clears[-1]["cleared"] is True
    assert hub.notice_clears[-1]["reason"] == "launcher_stopped"
    events = [row["event"] for row in log]
    assert "fast_exit_recovered" not in events
    assert events.index("fast_exit_stopped") == len(events) - 2
    err = capsys.readouterr().err
    assert "the fast-exit loop recovered" not in err
    assert "launcher stopped; cleared the fast-exit operator notice" in err


def test_fast_exit_notice_from_a_predecessor_clears_on_recovery(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1160 r1-4: a restarted launcher clears a notice named by the hub status."""

    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0", "exit:0"]))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    base = after_launches(area, active, active, released)
    hub: Any = None

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.info":
            return {"hub_id": HUB}
        phase = base(method)
        if method == "hub.status" and hub.notices:
            return phase | {"operator_notices": list(hub.notices.values())}
        return phase

    hub = FakeHub(answer)
    hub.notices[(WORKFLOW, "bob", "fast_exit")] = {
        "id": 7,
        "workflow_id": WORKFLOW,
        "agent": "bob",
        "kind": "fast_exit",
        "exit_code": 1,
        "last_harness_error": "session limit reached",
        "attempts": 2,
        "next_retry_at": "2026-11-09T00:00:00Z",
        "raised_at": "2026-11-09T00:00:00Z",
        "updated_at": "2026-11-09T00:00:00Z",
        "cleared": None,
        "cleared_reason": None,
    }

    code = invoke(
        start_words(area, "bob", "implementer", "claude-code", "--max-resumes", "20"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 0
    assert hub.notice_updates == []
    assert [clear["cleared"] for clear in hub.notice_clears] == [True]
    assert hub.notice_clears[-1]["reason"] == "recovered"
    assert hub.notices == {}
    assert [row["event"] for row in rows(area)].count("fast_exit_recovered") == 1


def test_fast_exit_notice_clears_when_the_workflow_ends_during_backoff(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1160 r1-4: the post-sleep done check clears an active notice."""

    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:1", "exit:0"]))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_OUTPUT_LINE", "session limit reached")
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.info":
            return {"hub_id": HUB}
        try:
            log = rows(area)
        except FileNotFoundError:
            log = []
        waits = sum(1 for row in log if row["event"] == "wait")
        return released if waits >= 2 else active

    hub = FakeHub(answer)
    code = invoke(
        start_words(area, "bob", "implementer", "claude-code", "--max-resumes", "20"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 0
    assert len(launches(area)) == 2
    assert hub.notice_updates and [n["attempts"] for n in hub.notice_updates] == [2]
    assert [clear["cleared"] for clear in hub.notice_clears] == [True]
    assert hub.notice_clears[-1]["reason"] == "launcher_stopped"
    assert hub.notices == {}
    log = rows(area)
    assert "fast_exit_recovered" not in [row["event"] for row in log]
    assert "fast_exit_stopped" in [row["event"] for row in log]
    assert log[-1]["event"] == "stop" and log[-1]["reason"] == "released"


def test_fast_exit_clear_failure_is_rate_limited_after_the_threshold(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#1160 r2-3: a failing clear retries at the retry interval, not every poll."""

    clock = _LauncherClock()
    monkeypatch.setattr(LAUNCHER, "time", clock)
    logged: list[tuple[str, dict[str, Any]]] = []

    class FailingHub(LAUNCHER.HubReader):  # type: ignore[misc,name-defined]
        last_notices = [
            {
                "workflow_id": WORKFLOW,
                "agent": "bob",
                "kind": "fast_exit",
            }
        ]

        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:9", Path("unused"))
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def call(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
            self.calls.append((method, dict(params or {})))
            raise ConnectionRefusedError("hub down")

    reader = FailingHub()
    launcher = LAUNCHER.Launcher.__new__(LAUNCHER.Launcher)
    launcher.args = argparse.Namespace(fast_exit_max_s=30.0)
    launcher.agent = "bob"
    launcher.hub_id = HUB
    launcher.workflow_id = WORKFLOW
    launcher.reader = reader
    launcher.fast_exit_notice_active = True
    launcher._notice_progress_check_at = None
    launcher._notice_clear_attempt_at = None
    launcher.log = lambda event, **fields: logged.append((event, fields))
    clock.now = 1031.0
    for _ in range(6):
        assert launcher.watch_running_recovery(1000.0, "before") is True
    assert len(reader.calls) == 1
    assert [event for event, _ in logged] == ["fast_exit_notice_clear_failed"]
    clock.now += float(LAUNCHER.NOTICE_CLEAR_RETRY_S)
    assert launcher.watch_running_recovery(1000.0, "before") is True
    assert len(reader.calls) == 2
    assert [event for event, _ in logged] == ["fast_exit_notice_clear_failed"] * 2
    capsys.readouterr()


def test_fast_exit_cap_is_configurable_and_warn_can_be_disabled(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1043: --max-fast-exits sets the stop count; --warn-fast-exits 0 silences the warning."""

    code = fast_exit_run(
        area,
        monkeypatch,
        ["exit:1"] * 6,
        fast_exit_phases("bob", "implementer"),
        extra=("--max-fast-exits", "2", "--warn-fast-exits", "0"),
    )

    assert code == LAUNCHER.EXIT_FAST_EXITS_SPENT
    assert len(launches(area)) == 2
    log = rows(area)
    assert not [row for row in log if row["event"] == "fast_exit_warning"]
    assert log[-1]["reason"] == "fast_exits_spent"


def test_fast_nonzero_exits_with_hub_progress_do_not_stop(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1043: progress between fast exits clears the count, so the run continues."""

    code = fast_exit_run(
        area,
        monkeypatch,
        ["exit:1"] * 6,
        fast_exit_phases("bob", "implementer", progress=True),
    )

    assert code == 0
    assert len(launches(area)) == 7
    assert not [row for row in rows(area) if row["event"] in ("fast_exit_cap", "fast_exit_warning")]


def test_fast_exit_loop_counts_a_fresh_idle_join_as_no_progress(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1043 r1-1: joining with no task or progress note does not reset the count."""

    absent = {"workflow": workflow(), "agents": []}
    idle = {"workflow": workflow(), "agents": [agent_row("idle")]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    code = fast_exit_run(
        area,
        monkeypatch,
        ["exit:1"] * 6,
        (absent, *([idle] * 6), released),
        extra=("--max-fast-exits", "4"),
    )

    assert code == LAUNCHER.EXIT_FAST_EXITS_SPENT
    assert len(launches(area)) == 4
    log = rows(area)
    assert [
        row["consecutive_fast_exits"] for row in log if row["event"] == "fast_exit_warning"
    ] == [2]
    assert log[-1]["reason"] == "fast_exits_spent"


def test_fast_exit_streak_resets_on_a_clean_run(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1043 r1-2: a clean run between fast failures clears a partial streak."""

    code = fast_exit_run(
        area,
        monkeypatch,
        ["exit:1", "exit:1", "exit:1", "exit:0", "exit:1", "exit:1"],
        fast_exit_phases("bob", "implementer"),
    )

    assert code == 0
    assert len(launches(area)) == 7
    log = rows(area)
    assert not [row for row in log if row["event"] == "fast_exit_cap"]
    # Two separate streaks of two: the warning fires once in each.
    assert [
        row["consecutive_fast_exits"] for row in log if row["event"] == "fast_exit_warning"
    ] == [
        2,
        2,
    ]


@pytest.mark.parametrize(
    "extra",
    [
        (),
        ("--fast-exit-max-s", "0.001"),
        ("--max-fast-exits", "0"),
    ],
    ids=["clean-exits", "slower-than-threshold", "cap-disabled"],
)
def test_fast_exit_non_triggering_cases_do_not_stop(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, extra: tuple[str, ...]
) -> None:
    """#1043: clean exits, runs over the fast threshold, and a disabled cap never stop."""

    plan = ["exit:0"] * 6 if not extra else ["exit:1"] * 6
    code = fast_exit_run(
        area,
        monkeypatch,
        plan,
        fast_exit_phases("bob", "implementer"),
        extra=extra,
    )

    assert code == 0
    assert len(launches(area)) == 7
    assert not [row for row in rows(area) if row["event"] == "fast_exit_cap"]
    if extra != ("--max-fast-exits", "0"):
        # Disabling only the cap still warns, as for the #169 series counts.
        assert not [row for row in rows(area) if row["event"] == "fast_exit_warning"]


@pytest.mark.parametrize(
    "option",
    [
        ("--max-fast-exits", "-1"),
        ("--warn-fast-exits", "-1"),
        ("--fast-exit-max-s", "-1"),
        ("--warn-fast-exits", "4", "--max-fast-exits", "4"),
        ("--warn-fast-exits", "5", "--max-fast-exits", "4"),
        ("--warn-fast-exits", "2", "--max-fast-exits", "2"),
    ],
)
def test_invalid_fast_exit_bounds_are_refused(
    area: dict[str, Path], option: tuple[str, ...]
) -> None:
    code = invoke(
        start_words(area, "bob", "implementer", "claude-code", *option),
        programs=programs(area),
        reader=FakeHub(lambda method: pytest.fail(f"read the hub: {method}")),
        workspace=workspace_of(area),
    )

    assert code == 2
    assert launches(area) == []


@pytest.mark.parametrize("environment_exists", [True, False])
@pytest.mark.parametrize("interactive", [True, False])
def test_resume_exports_the_saved_identity_uv_cache_and_workers_again(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    environment_exists: bool,
    interactive: bool,
) -> None:
    """A guarded resume of a start-run agent keeps #402's identity and #285's cache (#268)."""

    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00002"
    now = datetime.now(UTC)
    cache = area["root"] / "run" / "tmp" / "bob" / "uv-cache"
    if environment_exists:
        (area["worktree"] / ".venv").mkdir()
    setup = setup_command("from pathlib import Path; Path('setup-ran').touch()")
    saved_log(
        area,
        conversation,
        now - timedelta(minutes=10),
        now - timedelta(minutes=1),
        model="claude-sonnet-5-5",
        effort="max",
        harness_version="2.1.999",
        uv_cache_dir=str(cache),
        pytest_workers=2,
        workspace_setup=setup,
    )
    bridge = area["sessions"] / "bob-bridge.jsonl"
    previous_bridge = '{"event":"session_started","session_id":"previous"}\n'
    bridge.write_text(previous_bridge, encoding="utf-8")
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    live = workflow(created=(now - timedelta(minutes=5)).isoformat())
    status = after_launches(
        area,
        {"workflow": live, "agents": [agent_row()]},
        {"workflow": live, "agents": [agent_row("released", context="c2")]},
    )

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.snapshot":
            return {"hub_id": HUB, "workflow": live, "tasks": [], "taken_at": now.isoformat()}
        if method == "hub.questions":
            return {"questions": []}
        return status(method)

    code = invoke(
        ["resume", "bob", "--hub", str(area["checkout"]), "--read-retry-delay-s", "0"]
        + (["--interactive"] if interactive else []),
        programs=programs(area),
        reader=FakeHub(answer),
    )

    assert code == 0
    assert (area["worktree"] / "setup-ran").exists() is (not environment_exists)
    (launch,) = launches(area)
    assert {key: launch["env"][key] for key in IDENTITY} == {
        "HUB_HARNESS": "claude-code",
        "HUB_HARNESS_VERSION": "2.1.999",
        "HUB_PROVIDER": "anthropic",
        "HUB_MODEL": "claude-sonnet-5-5",
        "HUB_EFFORT": "max",
    }
    assert launch["env"]["UV_CACHE_DIR"] == str(cache)
    assert launch["env"]["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "2"
    assert launch["env"]["HUB_TELEMETRY_LOG"] == str(bridge)
    telemetry = bridge.read_text(encoding="utf-8")
    assert telemetry.startswith(previous_bridge)
    assert json.loads(telemetry.splitlines()[-1]) == {
        "event": "tool_call",
        "tool": "join",
        "phase": "success",
    }
    # resume --interactive keeps the interactive label; a headless resume of the
    # saved Claude Code launch keeps print (#771).
    assert launch["env"]["HUB_HARNESS_MODE"] == ("interactive" if interactive else "print")
    assert cache.is_dir()
    if os.name != "nt":
        assert cache.stat().st_mode & 0o777 == 0o700
    manual = next(row for row in rows(area) if row["event"] == "manual_resume")
    assert manual["uv_cache_dir"] == str(cache) and manual["pytest_workers"] == 2


@pytest.mark.parametrize("safe", [False, True])
def test_interactive_start_does_not_resume_but_records_the_session(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    safe: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:3"]))
    hub = FakeHub(after_launches(area, {"workflow": workflow(), "agents": []}))
    setup = setup_command("from pathlib import Path; Path('interactive-setup').touch()")
    words = start_words(
        area, "bob", "implementer", "codex", "--interactive", "--workspace-setup", setup
    )
    words += ["--safe-mode"] if safe else []

    code = invoke(
        [*words, "--harness-args", "--extra", "x y"],
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 3
    assert (area["worktree"] / "interactive-setup").exists()
    (launch,) = launches(area)
    assert launch["argv"][-3:] == ["--extra", "x y", CLI.join_line("bob", "implementer")]
    # An interactive launch keeps the interactive profile even though its child
    # inherits the entry's 1900 s budget (#771), and Codex forwards that mode to
    # its MCP server on argv because its env allowlist drops everything else.
    assert launch["env"]["HUB_HARNESS_MODE"] == "interactive"
    assert [
        word
        for word in launch["argv"]
        if word.startswith("mcp_servers.robomate.env.HUB_HARNESS_MODE")
    ] == ['mcp_servers.robomate.env.HUB_HARNESS_MODE="interactive"']
    assert ("--approve-for-me" in launch["argv"]) is not safe
    assert (launch["argv"][2:4] == ["-a", "on-request"]) is safe
    assert ("safe-mode" in capsys.readouterr().out) is safe
    log = rows(area)
    assert [row["event"] for row in log] == ["start", "exit"]
    assert all(row["interactive"] and row["run_id"] == RUN for row in log)
    assert log[1]["exit_code"] == 3


def test_interactive_launch_diagnostics_and_session_evidence(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FAKE_PLAN", '["exit:3"]')
    monkeypatch.setenv("FAKE_ID_LINE", "interactive harness output")
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("HUB_TELEMETRY_LOG", str(area["root"] / "ambient.jsonl"))
    log = area["root"] / "bob.log"
    log.write_text("earlier diagnostics\n", encoding="utf-8")
    hub = FakeHub(after_launches(area, {"workflow": workflow(), "agents": []}))

    code = invoke(
        start_words(
            area, "bob", "implementer", "codex", "--interactive", "--launcher-log", str(log)
        ),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )

    assert code == 3
    captured = capfd.readouterr()
    assert "interactive harness output" in captured.out
    diagnostics = log.read_text(encoding="utf-8")
    assert diagnostics.startswith("earlier diagnostics\n")
    assert "bob start (codex) pid " in diagnostics
    assert "bob interactive codex exited with code 3" in diagnostics
    assert "interactive harness output" not in diagnostics
    assert "bob interactive codex exited with code 3" in captured.err
    assert [row["event"] for row in rows(area)] == ["start", "exit"]
    bridge = area["sessions"] / "bob-bridge.jsonl"
    (launch,) = launches(area)
    assert launch["env"]["HUB_TELEMETRY_LOG"] == str(bridge)
    assert f"mcp_servers.robomate.env.HUB_TELEMETRY_LOG={json.dumps(str(bridge))}" in launch["argv"]
    bridge_rows = [json.loads(line) for line in bridge.read_text(encoding="utf-8").splitlines()]
    assert bridge_rows[0]["event"] == "session_started"
    assert bridge_rows[-1] == {"event": "tool_call", "tool": "join", "phase": "success"}


def test_interactive_launcher_log_records_refusal_before_harness_start(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise ValueError("MCP entry refused")

    monkeypatch.setattr(CLI, "check_mcp_entry", refuse)
    log = area["root"] / "bob.log"
    code = invoke(
        start_words(
            area, "bob", "implementer", "codex", "--interactive", "--launcher-log", str(log)
        ),
        programs=programs(area),
    )

    assert code == 2
    assert log.is_file()
    assert log.read_text(encoding="utf-8") == "agent-launcher: MCP entry refused\n"
    assert launches(area) == []
    assert not (area["sessions"] / "bob.jsonl").exists()
    assert not (area["sessions"] / "bob-bridge.jsonl").exists()


@pytest.mark.parametrize("harness", HARNESSES)
def test_interactive_orchestrator_receives_first_prompt(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    use_harness(harness, monkeypatch)
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0"]))
    hub = FakeHub(after_launches(area, {"workflow": workflow(), "agents": []}))
    assert (
        invoke(
            start_words(area, "alice", "orchestrator", harness, "--interactive"),
            programs=programs(area),
            reader=hub,
            workspace=workspace_of(area),
        )
        == 0
    )
    line = CLI.join_line("alice", "orchestrator")
    if harness in ("antigravity", "devin"):
        output = capsys.readouterr().out
        assert f"Type this line once the harness is ready: {line}" in output
    else:
        output = launches(area)[0]["argv"][-1]
        assert line == output
    assert "get_state" in output and "start_workflow()" in output
    assert "operator abandonment procedure" in output


@pytest.mark.parametrize("harness", HARNESSES)
def test_interactive_worker_receives_first_prompt(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    use_harness(harness, monkeypatch)
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0"]))
    hub = FakeHub(after_launches(area, {"workflow": workflow(), "agents": []}))
    assert (
        invoke(
            start_words(area, "bob", "implementer", harness, "--interactive"),
            programs=programs(area),
            reader=hub,
            workspace=workspace_of(area),
        )
        == 0
    )
    line = CLI.join_line("bob", "implementer")
    if harness in ("antigravity", "devin"):
        assert f"Type this line once the harness is ready: {line}" in capsys.readouterr().out
    else:
        assert launches(area)[0]["argv"][-1] == line
    assert CLI.common.WORKER_TURN_RULE in line


def save_ask_session(area: dict[str, Path], harness: str, **fields: Any) -> tuple[Path, str]:
    conversation = IDS[harness] or "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00001"
    area["sessions"].mkdir(parents=True)
    row = {
        "agent": "bob",
        "harness": harness,
        "role": "reviewer",
        "event": "start",
        "timestamp": datetime.now(UTC).isoformat(),
        "conversation_id": conversation,
        "workdir": str(area["worktree"]),
        **fields,
    }
    log = area["sessions"] / "bob.jsonl"
    log.write_text(json.dumps(row) + "\n", encoding="utf-8")
    return log, conversation


@pytest.mark.parametrize("harness", ["claude-code", "codex", "opencode"])
def test_ask_opens_the_saved_conversation_without_hub_tools(
    area: dict[str, Path],
    harness: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cache = area["root"] / "uv cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(area["root"] / "xdg-cache"))
    gh_cache = str(area["root"] / "xdg-cache" / "gh")
    log, conversation = save_ask_session(area, harness, uv_cache_dir=str(cache))
    before = log.read_bytes()
    for name in ("ROBOMATE_HUB_URL", "ROBOMATE_HUB_ID", "ROBOMATE_TOKEN", "ROBOMATE_TOKEN_FILE"):
        monkeypatch.setenv(name, "ambient hub selection")
    monkeypatch.chdir(area["checkout"])

    code = invoke(["ask", "bob"], programs=programs(area), reader=no_hub())

    assert code == 0
    (launch,) = launches(area)
    argv = launch["argv"]
    env = launch["env"]
    warning = capsys.readouterr().err
    assert conversation in argv
    if harness == "claude-code":
        assert "--strict-mcp-config" in argv and "--mcp-config" not in argv
        settings = json.loads(argv[argv.index("--settings") + 1])
        sandbox = settings["sandbox"]
        assert sandbox["enabled"] and sandbox["allowUnsandboxedCommands"] is False
        assert sandbox.get("failIfUnavailable", False) is sys.platform.startswith("linux")
        assert sandbox["filesystem"] == {
            "denyRead": [str((area["state"] / "token").resolve())],
            "allowWrite": [str(cache), gh_cache],
        }
    elif harness == "codex":
        assert argv == [
            "resume",
            "-c",
            "sandbox_mode=workspace-write",
            "-c",
            "sandbox_workspace_write.network_access=true",
            "-c",
            "sandbox_workspace_write.writable_roots=" + json.dumps([str(cache), gh_cache]),
            "-c",
            "mcp_servers.robomate.enabled=false",
            "--approve-for-me",
            conversation,
        ]
        assert "does not deny reads of the hub token" in warning
    else:
        assert argv == ["--auto", "--session", conversation]
        assert json.loads(env["OPENCODE_CONFIG_CONTENT"]) == {
            "mcp": {"robomate": {"enabled": False}}
        }
        assert "without a launcher sandbox or hub token read deny" in warning
    if harness in ("claude-code", "codex"):
        # #953: ask creates a fresh host's cache directories before the sandbox starts.
        assert cache.is_dir()
        assert Path(gh_cache).is_dir()
    for name in ("ROBOMATE_HUB_URL", "ROBOMATE_HUB_ID", "ROBOMATE_TOKEN", "ROBOMATE_TOKEN_FILE"):
        assert env[name] is None
    assert log.read_bytes() == before
    assert env["PWD"] == str(area["worktree"].resolve())
    assert env["VIRTUAL_ENV"] is None


def test_ask_claude_grants_keep_the_token_deny_and_add_cache_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#883: cache writes must not weaken the ask path's token read-deny."""

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    token = tmp_path / "run" / "token" / "token"
    cache = tmp_path / "uv-cache"

    _, raw = CLI.ask_claude_grants(tmp_path, token, (), cache, preflight_overridden=False)

    settings = json.loads(raw)
    sandbox = settings["sandbox"]
    assert cache.is_dir()
    assert (tmp_path / "xdg-cache" / "gh").is_dir()
    assert sandbox["filesystem"]["denyRead"] == [str(token.resolve().parent)]
    assert sandbox["filesystem"]["allowWrite"] == [
        str(cache),
        str(tmp_path / "xdg-cache" / "gh"),
    ]
    assert sandbox["allowUnsandboxedCommands"] is False
    (rule,) = settings["permissions"]["deny"]
    assert rule.startswith("Read(//") and rule.endswith("/token/**)")


@pytest.mark.parametrize("selection", ["hub", "sessions"])
def test_ask_claude_fork_uses_recorded_token_directory_with_hub_stopped(
    area: dict[str, Path],
    selection: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    namespace = area["root"] / "hub namespace"
    state = namespace / "state"
    token = namespace / "token" / "token"
    area["sessions"] = state / "sessions"
    save_ask_session(area, "claude-code", hub_id=HUB)
    discovery.write_binding(
        area["checkout"] / ".git",
        discovery.Binding("owner", HUB, "hub", area["checkout"], state, token),
    )
    discovery.write_hub_json(state, {"hub_id": HUB, "url": "http://127.0.0.1:9"})
    git(area["worktree"], "init", "-q")
    git(area["worktree"], "remote", "add", "origin", "https://github.com/example/target.git")

    def unexpected_health_check(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("ask tried to probe a live hub")

    monkeypatch.setattr(registry, "check_healthz", unexpected_health_check)
    exact = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00002"
    location = (
        ["--hub", str(area["checkout"])]
        if selection == "hub"
        else [
            "--sessions-dir",
            str(area["sessions"]),
        ]
    )
    words = ["ask", "bob", exact, "--fork", *location]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 0
    (launch,) = launches(area)
    argv = launch["argv"]
    assert "--strict-mcp-config" in argv and "--mcp-config" not in argv
    assert argv[-3:] == ["--fork-session", "--resume", exact]
    settings = json.loads(argv[argv.index("--settings") + 1])
    sandbox = settings["sandbox"]
    assert sandbox["enabled"] is True
    assert sandbox["network"]["allowedDomains"] == ["github.com", "api.github.com"]
    (denied,) = map(Path, sandbox["filesystem"]["denyRead"])
    assert denied == token.parent.resolve()
    for evidence in (
        state / "runs/closeout",
        state / "runs/manifest.json",
        state / "logs/hub.log",
        area["sessions"] / "bob.jsonl",
    ):
        assert not evidence.resolve().is_relative_to(denied)
    (rule,) = settings["permissions"]["deny"]
    assert rule.startswith("Read(//") and rule.endswith("/token/**)")


def test_ask_claude_requires_token_path_with_detached_sessions(
    area: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    area["sessions"] = area["root"] / "copied logs"
    save_ask_session(area, "claude-code")
    words = ["ask", "bob", "--sessions-dir", str(area["sessions"])]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 2
    warning = capsys.readouterr().err
    assert "cannot resolve the hub token path" in warning and "--token-file" in warning
    assert launches(area) == []

    token = area["state"] / "token"
    assert (
        invoke([*words, "--token-file", str(token)], programs=programs(area), reader=no_hub()) == 0
    )
    (launch,) = launches(area)
    assert launch["env"]["ROBOMATE_TOKEN_FILE"] is None


@pytest.mark.parametrize("harness,mode", [("claude-code", "--claude"), ("codex", "--codex")])
def test_ask_sandbox_preflight_override_warns_without_recording(
    area: dict[str, Path],
    harness: str,
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    save_ask_session(area, harness)
    before = files(area["state"], area["harness_dir"])
    monkeypatch.setattr(CLI, "sandbox_preflight", REAL_SANDBOX_PREFLIGHT)
    monkeypatch.setattr(CLI.sys, "platform", "linux")
    calls = []
    real_run = subprocess.run

    def fail_preflight(argv: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if isinstance(argv, list) and argv and str(argv[0]).endswith("verify-sandboxes.sh"):
            calls.append(argv[-1])
            return subprocess.CompletedProcess(argv, 1, "", "nested user namespace unavailable")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(CLI.subprocess, "run", fail_preflight)
    words = ["ask", "bob", "--hub", str(area["checkout"])]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 2
    assert "sandbox preflight failed" in capsys.readouterr().err
    assert launches(area) == []
    assert invoke([*words, "--allow-unsandboxed"], programs=programs(area), reader=no_hub()) == 0
    warning = capsys.readouterr().err
    assert "nested user namespace unavailable" in warning
    assert "bob" in warning and "will not run with proper sandboxing" in warning
    assert calls == [mode, mode]
    (launch,) = launches(area)
    argv = launch["argv"]
    if harness == "claude-code":
        settings = json.loads(argv[argv.index("--settings") + 1])
        assert settings["sandbox"]["failIfUnavailable"] is False
        assert "--strict-mcp-config" in argv
    else:
        assert "mcp_servers.robomate.enabled=false" in argv
    assert files(area["state"], area["harness_dir"]) == before


@pytest.mark.parametrize("harness", ["antigravity", "devin"])
def test_ask_refuses_a_harness_whose_hub_tools_cannot_be_switched_off(
    area: dict[str, Path], harness: str, capsys: pytest.CaptureFixture[str]
) -> None:
    area["sessions"].mkdir()
    row = {
        "agent": "bob",
        "harness": harness,
        "role": "reviewer",
        "event": "start",
        "timestamp": datetime.now(UTC).isoformat(),
        "conversation_id": IDS[harness],
        "workdir": str(area["worktree"]),
    }
    (area["sessions"] / "bob.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    assert invoke(["ask", "bob", "--hub", str(area["checkout"])], programs=programs(area)) == 2
    assert launches(area) == []
    err = capsys.readouterr().err
    assert "would leave the hub tools live" in err
    assert "separate profile" in err
    assert "docs/development/agent-recovery.md#asking-an-agent" in err


def write_post_run_record(
    area: dict[str, Path], record: dict[str, Any], run_id: str = RUN
) -> tuple[Path, Path]:
    run_dir = _write_run_manifest(area, run_id)
    output = run_dir / "post-run"
    output.mkdir()
    path = output / "record.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return run_dir, path


@pytest.mark.parametrize(
    ("harness", "conversation"),
    [
        ("claude-code", "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00011"),
        ("codex", "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00012"),
        ("opencode", "ses_postrun1"),
    ],
)
def test_ask_post_run_matches_ask_with_the_recorded_conversation(
    area: dict[str, Path],
    harness: str,
    conversation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir, record_path = write_post_run_record(
        area,
        {
            "agent": "charlie",
            "harness": harness,
            "model": "recorded-model",
            "effort": "high",
            "workdir": str(area["worktree"]),
            "conversation_id": conversation,
            "conversation_source": "harness",
            "isolation": "strict" if harness == "claude-code" else "read-only",
            "unsandboxed_override": False,
            "outcome": "completed",
        },
    )
    record_bytes = record_path.read_bytes()
    area["sessions"].mkdir()
    row = {
        "agent": "charlie",
        "harness": harness,
        "role": "reviewer",
        "event": "start",
        "timestamp": datetime.now(UTC).isoformat(),
        "conversation_id": conversation,
        "workdir": str(area["worktree"]),
        "model": "recorded-model",
        "effort": "high",
    }
    (area["sessions"] / "charlie.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    monkeypatch.chdir(area["checkout"])

    words = ["ask", "post-run", "--hub", str(area["checkout"]), "--run", RUN]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 0
    assert (
        invoke(
            ["ask", "charlie", conversation, "--hub", str(area["checkout"])],
            programs=programs(area),
            reader=no_hub(),
        )
        == 0
    )
    follow_up, saved_ask = launches(area)
    assert follow_up["argv"] == saved_ask["argv"]
    assert follow_up["env"] == saved_ask["env"]
    assert follow_up["cwd"] == saved_ask["cwd"] == str(area["worktree"].resolve())
    argv = follow_up["argv"]
    assert conversation in argv
    if harness == "claude-code":
        assert "--strict-mcp-config" in argv and "--mcp-config" not in argv
        sandbox = json.loads(argv[argv.index("--settings") + 1])["sandbox"]
        assert sandbox["filesystem"]["denyRead"] == [str((area["state"] / "token").resolve())]
    elif harness == "codex":
        assert "mcp_servers.robomate.enabled=false" in argv
    else:
        overlay = json.loads(follow_up["env"]["OPENCODE_CONFIG_CONTENT"])
        assert overlay["mcp"] == {"robomate": {"enabled": False}}
    assert record_bytes == record_path.read_bytes()
    assert not (run_dir / "post-run" / "report.md").exists()


def test_ask_post_run_refuses_with_the_next_step(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    monkeypatch.chdir(area["checkout"])
    words = ["ask", "post-run", "--hub", str(area["checkout"]), "--run", RUN]

    assert invoke(words, programs=programs(area), reader=no_hub()) == 2
    err = capsys.readouterr().err
    assert "No post-run record" in err
    assert "post-run" in err and "--hub" in err and "--run" in err and RUN in err
    assert str(area["checkout"]) in err
    assert launches(area) == []

    output = run_dir / "post-run"
    output.mkdir()
    record = output / "record.json"
    record.write_text(
        json.dumps(
            {
                "agent": "charlie",
                "harness": "codex",
                "conversation_id": None,
                "conversation_source": None,
                "conversation_note": "Codex did not report its conversation ID.",
            }
        ),
        encoding="utf-8",
    )
    assert invoke(words, programs=programs(area), reader=no_hub()) == 2
    err = capsys.readouterr().err
    assert "Codex did not report its conversation ID." in err
    assert "rerun" in err.lower() and "ask charlie <ID>" in err

    record.write_text(
        json.dumps({"agent": "charlie", "harness": "antigravity", "conversation_id": "conv-1"}),
        encoding="utf-8",
    )
    assert invoke(words, programs=programs(area), reader=no_hub()) == 2
    err = capsys.readouterr().err
    assert "no tested launch with its hub tools off" in err
    assert "agent-recovery.md#asking-an-agent" in err

    record.write_text(
        json.dumps({"agent": "charlie", "harness": "claude-code", "conversation_id": "not-a-uuid"}),
        encoding="utf-8",
    )
    assert invoke(words, programs=programs(area), reader=no_hub()) == 2
    err = capsys.readouterr().err
    assert "not an exact claude-code ID" in err
    assert launches(area) == []

    assert (
        invoke(
            [
                "ask",
                "post-run",
                "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00013",
                "--hub",
                str(area["checkout"]),
                "--run",
                RUN,
            ],
            programs=programs(area),
        )
        == 2
    )
    assert "takes no conversation ID" in capsys.readouterr().err


def test_ask_post_run_honours_the_recorded_unsandboxed_override(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    write_post_run_record(
        area,
        {
            "agent": "charlie",
            "harness": "claude-code",
            "conversation_id": "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00014",
            "workdir": str(area["worktree"]),
            "unsandboxed_override": True,
            "isolation": "unsandboxed",
        },
    )
    monkeypatch.chdir(area["checkout"])
    calls: list[tuple[str, str, bool]] = []

    def preflight(harness: str, *, agent: str = "", allow_unsandboxed: bool = False) -> Any:
        calls.append((harness, agent, allow_unsandboxed))
        return CLI.SandboxCheck(status="overridden", failure="recorded override")

    monkeypatch.setattr(CLI, "sandbox_preflight", preflight)
    words = ["ask", "post-run", "--hub", str(area["checkout"]), "--run", RUN]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 0
    assert calls == [("claude-code", "charlie", True)]
    granted = launches(area)[0]["argv"]
    settings = json.loads(granted[granted.index("--settings") + 1])
    assert settings["sandbox"]["failIfUnavailable"] is False

    calls.clear()
    assert invoke([*words, "--allow-unsandboxed"], programs=programs(area), reader=no_hub()) == 0
    assert calls == [("claude-code", "charlie", True)]


@pytest.mark.parametrize("interactive", [False, True])
def test_a_remote_host_hands_its_hub_selection_to_the_joining_harness(
    area: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interactive: bool
) -> None:
    """A clone has no hub binding: the bridge finds the hub only from the forwarded selection."""

    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0"]))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("ROBOMATE_HUB_URL", "http://another-hub:1")
    monkeypatch.setenv("ROBOMATE_TOKEN", "ambient-token")
    monkeypatch.setenv("ROBOMATE_TOKEN_FILE", str(tmp_path / "ambient token"))
    sessions = tmp_path / "remote sessions"
    token = area["state"] / "token"
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, active, active, released))

    def no_workspace(agent: str, selector: str | None) -> Path:
        raise AssertionError("a remote host has no local robomate workspace")

    remote = ["--hub-url", "http://hub.example:8420/", "--token-file", str(token)]
    remote += ["--sessions-dir", str(sessions), "--read-retry-delay-s", "0"]
    words = ["start", "bob", "--role", "implementer", "--harness", "claude-code", *remote]
    words += ["--workdir", str(area["worktree"]), "--predecessor-poll-s", "0.01"]
    words += ["--resume-delay-s", "0"]
    code = invoke(
        words + (["--interactive"] if interactive else []),
        programs=programs(area),
        reader=hub,
        workspace=no_workspace,
    )

    assert code == (1 if interactive else 0)
    if interactive:
        # The guarded resume on that host hands on the same selection.
        assert (
            invoke(["resume", "bob", *remote], programs=programs(area), reader=snapshotting(hub))
            == 0
        )
    assert len(launches(area)) == 2
    for run in launches(area):
        assert run["env"]["ROBOMATE_HUB_URL"] == "http://hub.example:8420"
        assert run["env"]["ROBOMATE_TOKEN_FILE"] == str(token.resolve())
        # An ambient token would take precedence over the file in the bridge.
        assert run["env"]["ROBOMATE_TOKEN"] is None
        assert all("closeout/" not in word and "closeout\\" not in word for word in run["argv"])
    assert (sessions / "bob.jsonl").is_file()
    assert not area["sessions"].exists()


def test_remote_codex_argv_carries_the_pin_and_selection_without_a_token_value(
    area: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A remote Codex bridge needs the pin, URL and token-file path on argv (#511)."""

    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0"]))
    monkeypatch.setenv("ROBOMATE_HUB_URL", "http://ambient:1")
    sessions = tmp_path / "remote sessions"
    token = area["state"] / "token"
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, {"workflow": workflow(), "agents": []}, released))

    def no_workspace(agent: str, selector: str | None) -> Path:
        raise AssertionError("a remote host has no local robomate workspace")

    remote = ["--hub-url", "http://hub.example:8420/", "--token-file", str(token)]
    remote += ["--sessions-dir", str(sessions), "--read-retry-delay-s", "0"]
    words = ["start", "bob", "--role", "implementer", "--harness", "codex", *remote]
    words += ["--workdir", str(area["worktree"]), "--predecessor-poll-s", "0.01"]
    words += ["--resume-delay-s", "0"]
    assert invoke(words, programs=programs(area), reader=hub, workspace=no_workspace) == 0

    (launch,) = launches(area)
    argv = launch["argv"]
    forwarded = [word for word in argv if word.startswith("mcp_servers.robomate.env.")]
    assert f"mcp_servers.robomate.env.ROBOMATE_HUB_ID={json.dumps(HUB)}" in forwarded
    assert (
        f"mcp_servers.robomate.env.ROBOMATE_HUB_URL={json.dumps('http://hub.example:8420')}"
        in forwarded
    )
    assert (
        f"mcp_servers.robomate.env.ROBOMATE_TOKEN_FILE={json.dumps(str(token.resolve()))}"
        in forwarded
    )
    # No argv element ever contains the token value, only the token-file path.
    assert all("secret-token-value" not in word for word in argv)
    prompt = launch["stdin"]
    assert "closeout/" not in prompt and "closeout\\" not in prompt
    assert launch["env"]["ROBOMATE_HUB_ID"] == HUB
    assert launch["env"]["ROBOMATE_HUB_URL"] == "http://hub.example:8420"


def test_interactive_codex_start_captures_its_conversation_for_resume_and_ask(
    area: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversation = "019a2b3c-4d5e-6f70-8192-a3b4c5d6e7f9"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex home"))
    monkeypatch.setenv("FAKE_CODEX_ROLLOUT", conversation)
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1"]))
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, active, active, released))
    words = start_words(area, "bob", "implementer", "codex", "--interactive")

    assert invoke(words, programs=programs(area), reader=hub, workspace=workspace_of(area)) == 1

    log = rows(area)
    assert [row["event"] for row in log] == ["start", "conversation", "exit"]
    assert log[1]["conversation_id"] == conversation
    assert log[1]["conversation_source"] == "codex session store"
    monkeypatch.delenv("FAKE_CODEX_ROLLOUT")
    resume = ["resume", "bob", "--hub", str(area["checkout"]), "--read-retry-delay-s", "0"]
    assert invoke(resume, programs=programs(area), reader=snapshotting(hub)) == 0
    assert launches(area)[1]["argv"][-4:] == ["resume", "--json", conversation, "-"]
    assert invoke(["ask", "bob", "--hub", str(area["checkout"])], programs=programs(area)) == 0
    assert launches(area)[2]["argv"][-1] == conversation


@pytest.mark.parametrize("interactive", [True, False])
def test_devin_records_its_session_when_the_turn_never_wrote_an_export(
    area: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interactive: bool
) -> None:
    """Devin exports only at turn end, so a crashed turn is found in its list (#663)."""

    store = tmp_path / "devin sessions.json"
    earlier = {"id": "older-crab", "working_directory": str(area["worktree"].resolve())}
    store.write_text(json.dumps([earlier]), encoding="utf-8")
    monkeypatch.setenv("FAKE_DEVIN_STORE", str(store))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_DEVIN_CREATES", json.dumps([{"id": "flowery-crab"}]))
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1", "exit:0"]))
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, active, active, released))
    words = start_words(area, "bob", "implementer", "devin", *(["--interactive"] * interactive))

    code = invoke(words, programs=programs(area), reader=hub, workspace=workspace_of(area))

    recorded = [row for row in rows(area) if row["event"] == "conversation"]
    assert [row["conversation_id"] for row in recorded] == ["flowery-crab"]
    if interactive:
        assert code == 1
        assert recorded[0]["conversation_source"] == "devin session list"
        resume = ["resume", "bob", "--hub", str(area["checkout"]), "--read-retry-delay-s", "0"]
        assert invoke(resume, programs=programs(area), reader=snapshotting(hub)) == 0
    else:
        # The supervisor resumed the crashed turn by itself.
        assert code == 0
    argv = launches(area)[1]["argv"]
    assert argv[argv.index("--resume") + 1] == "flowery-crab"


@pytest.mark.parametrize("case", ["earlier", "foreign", "two", "unreadable"])
def test_devin_never_takes_a_session_it_cannot_attribute(
    area: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    store = tmp_path / "devin sessions.json"
    monkeypatch.setenv("FAKE_DEVIN_STORE", str(store))
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:1"]))
    created: list[dict[str, str]] = {
        "earlier": [],
        "foreign": [{"id": "other-crab", "cwd": str(tmp_path)}],
        "two": [{"id": "first-crab"}, {"id": "second-crab"}],
        "unreadable": [{"id": "flowery-crab"}],
    }[case]
    if case == "earlier":
        row = {"id": "older-crab", "working_directory": str(area["worktree"].resolve())}
        store.write_text(json.dumps([row]), encoding="utf-8")
    if case == "unreadable":
        monkeypatch.setenv("FAKE_DEVIN_LIST_EXIT", "1")
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_DEVIN_CREATES", json.dumps(created))
    hub = FakeHub(after_launches(area, {"workflow": workflow(), "agents": [agent_row()]}))
    words = start_words(area, "bob", "implementer", "devin")

    assert invoke(words, programs=programs(area), reader=hub, workspace=workspace_of(area)) == 4

    assert len(launches(area)) == 1
    assert all(row.get("conversation_id") is None for row in rows(area))


def test_devin_session_is_recorded_while_its_first_turn_still_runs(
    area: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ID must be on disk before the turn ends: a killed launcher records nothing later."""

    monkeypatch.setattr(LAUNCHER, "DEVIN_CAPTURE_POLL_S", 0.01)
    monkeypatch.setenv("FAKE_DEVIN_STORE", str(tmp_path / "devin sessions.json"))
    monkeypatch.setenv("FAKE_DEVIN_CREATES", json.dumps([{"id": "flowery-crab"}]))
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["hang"]))
    seen: list[str] = []
    record = LAUNCHER.Launcher.record_conversation

    def recorded_mid_turn(self: Any, found: str) -> None:
        record(self, found)
        seen.append("exited" if self.child.poll() is not None else "running")
        self.child.kill()

    monkeypatch.setattr(LAUNCHER.Launcher, "record_conversation", recorded_mid_turn)
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, {"workflow": workflow(), "agents": [agent_row()]}, released))
    words = start_words(area, "bob", "implementer", "devin")

    assert invoke(words, programs=programs(area), reader=hub, workspace=workspace_of(area)) == 0
    assert seen == ["running"]


@pytest.mark.parametrize("case", ["earlier", "appended", "none", "foreign"])
def test_interactive_codex_never_takes_a_session_it_did_not_create(
    area: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    """Only a rollout this launch created, naming its ID and worktree, is captured (r2-1)."""

    home = tmp_path / "codex home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0"]))
    store = home / "sessions" / "2026" / "11" / "08"
    store.mkdir(parents=True)
    earlier_id = "019a2b3c-4d5e-6f70-8192-a3b4c5d6e7f0"
    earlier = store / f"rollout-2026-11-08T23-59-59-{earlier_id}.jsonl"
    if case in ("earlier", "appended"):
        # A recent conversation in the same worktree, just modified.
        meta = {"id": earlier_id, "cwd": str(area["worktree"].resolve())}
        earlier.write_text(
            json.dumps({"type": "session_meta", "payload": meta}) + "\n", encoding="utf-8"
        )
    if case == "appended":
        monkeypatch.setenv("FAKE_CODEX_APPEND", str(earlier))
    if case == "foreign":
        # A new rollout whose metadata names another session.
        monkeypatch.setenv("FAKE_CODEX_ROLLOUT", "019a2b3c-4d5e-6f70-8192-a3b4c5d6e7f1")
        monkeypatch.setenv("FAKE_CODEX_META_ID", earlier_id)
    hub = FakeHub(after_launches(area, {"workflow": workflow(), "agents": [agent_row()]}))
    words = start_words(area, "bob", "implementer", "codex", "--interactive")

    assert invoke(words, programs=programs(area), reader=hub, workspace=workspace_of(area)) == 0

    assert [row["event"] for row in rows(area)] == ["start", "exit"]
    assert all(row["conversation_id"] is None for row in rows(area))
    assert "no conversation ID was captured" in capsys.readouterr().err
    resume = ["resume", "bob", "--hub", str(area["checkout"]), "--read-retry-delay-s", "0"]
    assert invoke(resume, programs=programs(area), reader=snapshotting(hub)) == 4
    assert len(launches(area)) == 1


def snapshotting(hub: Any, agent: str = "bob") -> Any:
    """The same scripted hub, also answering the recovery reads."""

    status: Callable[[str], dict[str, Any]] = hub.answer

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.snapshot":
            live = status("hub.status")["workflow"]
            return {
                "hub_id": HUB,
                "workflow": live,
                "tasks": [],
                "taken_at": "2026-11-09T00:00:00Z",
            }
        if method == "hub.questions":
            return {"questions": []}
        return status(method)

    return FakeHub(answer, agent)


@pytest.mark.parametrize("harness", ["opencode", "antigravity", "devin"])
def test_interactive_start_without_capture_warns_and_takes_the_operators_exact_id(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    harness: str,
) -> None:
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0", "exit:0"]))
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = FakeHub(after_launches(area, active, active, released))
    words = start_words(area, "bob", "reviewer", harness, "--interactive")

    assert invoke(words, programs=programs(area), reader=hub, workspace=workspace_of(area)) == 0

    out = capsys.readouterr()
    assert "does not tell an interactive launcher its conversation ID" in out.out
    assert "--resume-session ID" in out.out and "no conversation ID was captured" in out.err
    resume = ["resume", "bob", "--hub", str(area["checkout"]), "--read-retry-delay-s", "0"]
    # Without an ID, recovery refuses rather than guess one.
    assert invoke(resume, programs=programs(area), reader=snapshotting(hub)) == 4
    assert len(launches(area)) == 1
    exact = str(IDS[harness])
    assert invoke([*resume, "--resume-session", "not an id"], programs=programs(area)) == 2
    assert (
        invoke(
            [*resume, "--resume-session", exact], programs=programs(area), reader=snapshotting(hub)
        )
        == 0
    )
    assert exact in launches(area)[1]["argv"]
    recorded = [row for row in rows(area) if row["event"] == "conversation"]
    assert [(row["conversation_id"], row["conversation_source"]) for row in recorded] == [
        (exact, "operator")
    ]


# -- Denise's doctor entry -------------------------------------------------------------


@pytest.fixture
def run(area: dict[str, Path]) -> dict[str, Path]:
    target = area["root"] / "target repo"
    target.mkdir()
    git(target, "init", "-q")
    git(target, "remote", "add", "origin", "https://user:secret@github.com/example/custom.git")
    run_dir = area["state"] / "runs" / RUN
    run_dir.mkdir(parents=True)
    manifest = {
        "run_id": RUN,
        "workflow_id": WORKFLOW,
        "status": "active",
        "hub": {
            "hub_id": HUB,
            "name": "hub",
            "checkout": str(area["checkout"]),
            "origin": "https://user:secret@github.com/example/target.git",
            "forge": "github",
            "url": "http://127.0.0.1:9",
        },
        "agents": [{"name": "bob", "standing_role": "implementer", "harness": "codex"}],
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    area["sessions"].mkdir()
    (area["sessions"] / "bob.jsonl").write_text('{"agent": "bob"}\n', encoding="utf-8")
    return {"target": target, "run_dir": run_dir, "denise": run_dir / "denise"}


def doctor_briefing(run: dict[str, Path]) -> Path:
    (briefing,) = (run["denise"] / "consultations").iterdir()
    return briefing


@pytest.mark.parametrize("native_windows", [False, True])
def test_doctor_codex_probe_receives_sandbox_and_feature_flags(
    area: dict[str, Path],
    run: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    native_windows: bool,
) -> None:
    monkeypatch.setattr(CLI.common, "NATIVE_WINDOWS", native_windows)
    calls: list[list[str]] = []
    original = CLI.doctor_codex_mcp_flags

    def capture(argv: list[str], *, environment: dict[str, str], cwd: str) -> list[str]:
        calls.append(argv.copy())
        result: list[str] = original(argv, environment=environment, cwd=cwd)
        return result

    monkeypatch.setattr(CLI, "doctor_codex_mcp_flags", capture)
    assert (
        invoke(
            ["doctor", "--hub", str(area["checkout"]), "--run", RUN, "--harness", "codex"],
            programs=programs(area),
            reader=no_hub(),
        )
        == 0
    )
    (probe,) = calls
    (launch,) = launches(area)
    assert launch["argv"][: len(probe) - 2] == probe[2:]
    for feature in ("apps", "hooks", "plugins"):
        assert f"features.{feature}=false" in probe
    assert ("windows.sandbox=unelevated" in probe) == native_windows


def no_hub() -> Any:
    return FakeHub(lambda method: pytest.fail(f"the doctor read the hub: {method}"))


@pytest.mark.parametrize("harness", ["claude", "codex", "opencode", "antigravity"])
def test_doctor_starts_with_the_hub_down_and_no_join_mcp_or_supervision(
    area: dict[str, Path], run: dict[str, Path], harness: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("doctor tried to discover a live hub or acquire a worker workspace")

    monkeypatch.setattr(registry, "check_healthz", unexpected)
    (area["state"] / "token").unlink()
    team_log = (area["sessions"] / "bob.jsonl").read_bytes()
    before = files(area["root"], area["harness_dir"])

    code = invoke(
        [
            "doctor",
            "--hub",
            str(area["checkout"]),
            "--run",
            RUN,
            "--harness",
            harness,
            "--target",
            str(run["target"]),
        ],
        programs=programs(area),
        reader=no_hub(),
        workspace=unexpected,
    )

    assert code == 0
    (launch,) = launches(area)
    prompt = f"Read {doctor_briefing(run) / 'startup.md'} and follow the instructions in it"
    assert Path(launch["cwd"]).resolve() == (run["denise"] / "workspace").resolve()
    assert launch["argv"][-1] == prompt
    assert not any(
        "Join robomate" in word or "takeover=true" in word or "--mcp-config" in word
        for word in launch["argv"]
    )
    assert not {
        "-p",
        "exec",
        "--approve-for-me",
        "--dangerously-skip-permissions",
        "--resume",
    }.intersection(launch["argv"])
    if harness == "codex":
        assert "approval_policy=on-request" in launch["argv"]
    elif harness == "claude":
        assert "--strict-mcp-config" in launch["argv"]
    expected = {
        str(path.resolve())
        for path in (
            run["target"],
            run["target"] / ".git",
            run["run_dir"],
            area["state"],
            area["checkout"],
            area["checkout"] / ".git",
        )
    }
    if harness == "opencode":
        overlay = json.loads(launch["env"]["OPENCODE_CONFIG_CONTENT"])
        external = {"*": "ask"}
        for root in expected:
            pattern = Path(root).as_posix()
            external[pattern] = external[f"{pattern}/*"] = "allow"
        assert overlay["permission"] == {"*": "ask", "external_directory": external}
        assert launch["argv"][-2] == "--prompt"
    elif harness == "codex":
        prefix = "sandbox_workspace_write.writable_roots="
        (roots,) = [word for word in launch["argv"] if word.startswith(prefix)]
        assert set(json.loads(roots[len(prefix) :])) == expected
        assert "--add-dir" not in launch["argv"]
        for feature in ("apps", "hooks", "plugins"):
            assert f"features.{feature}=false" in launch["argv"]
        assert ("windows.sandbox=unelevated" in launch["argv"]) == CLI.common.NATIVE_WINDOWS
    else:
        granted = [
            launch["argv"][i + 1] for i, word in enumerate(launch["argv"]) if word == "--add-dir"
        ]
        assert set(granted) == expected
        assert prompt not in granted and "--" not in granted
    if harness == "antigravity":
        assert launch["argv"][-2] == "--prompt-interactive"
    # Every grant stays a directory and the prompt stays positional: Claude
    # Code's variadic --add-dir otherwise consumes a trailing prompt (#513).
    if harness == "claude":
        assert launch["argv"][-2] == "--"
    # Everything the doctor wrote is under the selected run's denise/; team logs are untouched.
    after = files(area["root"], area["harness_dir"])
    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    assert changed and all(
        run["denise"].resolve() in Path(path).resolve().parents for path in changed
    )
    assert (area["sessions"] / "bob.jsonl").read_bytes() == team_log
    assert launch["env"]["TMPDIR"] == str(run["denise"] / "tmp")


def test_doctor_context_keeps_robomate_and_target_apart(
    area: dict[str, Path], run: dict[str, Path]
) -> None:
    assert (
        invoke(
            [
                "doctor",
                "--hub",
                str(area["checkout"]),
                "--run",
                RUN,
                "--harness",
                "codex",
                "--target",
                str(run["target"]),
            ],
            programs=programs(area),
            reader=no_hub(),
        )
        == 0
    )

    context_text = (doctor_briefing(run) / "context.json").read_text(encoding="utf-8")
    context = json.loads(context_text)
    assert context["tooling"]["root"]["path"] == str(ROOT.resolve())
    assert context["target"]["checkout"]["path"] == str(run["target"].resolve())
    assert context["target"]["origin"] == "https://github.com/example/custom.git"
    assert context["hub"]["checkout"]["path"] == str(area["checkout"].resolve())
    assert context["hub"]["origin"] == "https://github.com/example/target.git"
    assert context["run"]["run_id"] == RUN and context["run"]["hub_id"] == HUB
    modes = {root["path"]: root["mode"] for root in context["access_inventory"]["roots"]}
    assert modes[str(ROOT.resolve())] == "read"
    assert modes[str(run["target"].resolve())] == "write"
    assert "secret" not in context_text


@pytest.mark.parametrize("harness", ["codex", "opencode", "antigravity"])
def test_doctor_keeps_earlier_reports(
    area: dict[str, Path], run: dict[str, Path], harness: str
) -> None:
    words = ["doctor", "--hub", str(area["checkout"]), "--run", RUN, "--harness", harness]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 0
    (first,) = (run["denise"] / "reports").iterdir()
    briefing = doctor_briefing(run)
    startup = (briefing / "startup.md").read_text(encoding="utf-8")
    context = (briefing / "context.json").read_bytes()
    assert str(first) in startup
    first.write_text("# Earlier findings\n", encoding="utf-8")

    assert (
        invoke([*words, "--model", "second-model"], programs=programs(area), reader=no_hub()) == 0
    )

    (second,) = set((run["denise"] / "reports").iterdir()) - {first}
    assert first.read_text(encoding="utf-8") == "# Earlier findings\n"
    assert (briefing / "startup.md").read_text(encoding="utf-8") == startup
    assert (briefing / "context.json").read_bytes() == context
    second_briefing = briefing.parent / second.stem
    assert str(second) in (second_briefing / "startup.md").read_text(encoding="utf-8")
    assert json.loads((second_briefing / "context.json").read_bytes())["settings"]["model"] == (
        "second-model"
    )
    assert str(second_briefing / "startup.md") in launches(area)[1]["argv"][-1]


@pytest.mark.parametrize("selected", ["20990101_00000000", "../runs"])
def test_doctor_refuses_an_unknown_run_without_creating_one(
    area: dict[str, Path],
    run: dict[str, Path],
    selected: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    words = ["doctor", "--hub", str(area["checkout"]), "--harness", "codex", "--run", selected]

    assert invoke(words, programs=programs(area), reader=no_hub()) == 2

    assert launches(area) == []
    assert RUN in capsys.readouterr().err
    assert sorted(p.name for p in (area["state"] / "runs").iterdir()) == [RUN]
    assert not run["denise"].exists()


def _write_run_manifest(
    area: dict[str, Path], run_id: str, *, status: str = "done", hub_id: str = HUB
) -> Path:
    run_dir = area["state"] / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "run_id": run_id,
        "workflow_id": f"wf-{run_id}",
        "status": status,
        "hub": {
            "hub_id": hub_id,
            "name": "hub",
            "checkout": str(area["checkout"]),
            "origin": "https://github.com/example/target.git",
            "forge": "github",
            "url": "http://127.0.0.1:9",
        },
        "agents": [{"name": "bob", "standing_role": "implementer", "harness": "codex"}],
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return run_dir


# -- Offline post-run review ------------------------------------------------------------

POST_RUN_CONVERSATION = "e5bd5176-a2cc-4e81-9c07-22416b049594"


@pytest.fixture
def strict_post_run_claude(monkeypatch: pytest.MonkeyPatch) -> None:
    # Exercise the strict settings on every host. Native Windows opt-in has its
    # own test and the subprocess always runs on the actual host.
    monkeypatch.setattr(CLI.common, "NATIVE_WINDOWS", False)


def post_run_transcript(area: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    profile = area["root"] / "Claude profile"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    project = profile / "projects" / "fake-project"
    project.mkdir(parents=True)
    (project / f"{POST_RUN_CONVERSATION}.jsonl").touch()


@pytest.mark.usefixtures("strict_post_run_claude")
def test_post_run_resumes_run_scoped_charlie_with_sandbox_and_no_hub(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    post_run_transcript(area, monkeypatch)
    now = datetime.now(UTC)
    saved_log(area, POST_RUN_CONVERSATION, now, now, "charlie", run_id=RUN, model="sonnet")
    log = area["sessions"] / "charlie.jsonl"
    original_log = log.read_text(encoding="utf-8")
    later = json.loads(original_log.splitlines()[0])
    later.update(run_id="later", conversation_id="3d9847a6-cc5a-425d-ae64-26f47905face")
    log.write_text(original_log + json.dumps(later) + "\n", encoding="utf-8")
    preflights: list[tuple[str, str]] = []
    monkeypatch.setattr(
        CLI, "sandbox_preflight", lambda harness, *, agent: preflights.append((harness, agent))
    )
    monkeypatch.setenv("FAKE_POST_RUN_REPORT", "Review with café.")
    for variable in (
        "ROBOMATE_HUB_URL",
        "ROBOMATE_TOKEN",
        "ROBOMATE_TOKEN_FILE",
        "ROBOMATE_HUB_ID",
        "ROBOMATE_OPERATOR_TOKEN_FILE",
        "HUB_DB_PATH",
        "HUB_TELEMETRY_LOG",
        "AGENT_NAME",
    ):
        monkeypatch.setenv(variable, "disallowed")
    monkeypatch.chdir(area["checkout"])

    assert invoke(["post-run"], programs=programs(area), reader=no_hub()) == 0
    assert preflights == [("claude-code", "charlie")]
    (launch,) = launches(area)
    args = launch["argv"]
    assert args[:5] == ["--model", "sonnet", "--resume", POST_RUN_CONVERSATION, "--fork-session"]
    settings_index = args.index("--settings")
    directory_start = args.index("--add-dir")
    assert args[5:directory_start] == [
        "--restricted",
        "--tools",
        "Bash",
        "--strict-mcp-config",
        "--disallowedTools",
        "mcp__*",
        "--permission-mode",
        "dontAsk",
    ]
    assert args[settings_index + 2 :] == [
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "-p",
    ]
    sandbox = json.loads(args[settings_index + 1])["sandbox"]
    assert (
        sandbox["enabled"] and sandbox["failIfUnavailable"] and sandbox["autoAllowBashIfSandboxed"]
    )
    assert not sandbox["allowUnsandboxedCommands"]
    assert sandbox["network"]["allowedDomains"] == ["github.com", "api.github.com"]
    assert str(area["state"] / "token") in sandbox["filesystem"]["denyRead"]
    assert str(area["state"] / "hub.db") in sandbox["filesystem"]["denyRead"]
    assert str(area["state"] / "sessions") not in sandbox["filesystem"]["denyRead"]
    assert str(area["worktree"]) in sandbox["filesystem"]["denyWrite"]
    assert launch["cwd"] == str(area["worktree"])
    for variable in (
        "ROBOMATE_HUB_URL",
        "ROBOMATE_TOKEN",
        "ROBOMATE_TOKEN_FILE",
        "ROBOMATE_HUB_ID",
        "ROBOMATE_OPERATOR_TOKEN_FILE",
        "HUB_DB_PATH",
        "HUB_TELEMETRY_LOG",
        "AGENT_NAME",
    ):
        assert launch["env"][variable] is None
    output = run_dir / "post-run"
    assert launch["stdin"] == (output / "prompt.md").read_text(encoding="utf-8")
    assert "hub.db" not in launch["stdin"] and str(area["state"] / "token") not in launch["stdin"]
    assert (output / "report.md").read_text(encoding="utf-8") == "Review with café.\n"
    record = json.loads((output / "record.json").read_text(encoding="utf-8"))
    assert record["agent"] == "charlie" and record["harness"] == "claude-code"
    assert record["model"] == "sonnet" and record["outcome"] == "completed"
    assert record["conversation_id"] == POST_RUN_CONVERSATION
    assert record["conversation_source"] == "saved"
    assert "conversation_note" not in record
    assert record["workdir"] == str(area["worktree"].resolve())
    assert record["effort"] is None
    assert record["denied_tool_calls"] == 0 and record["denied_commands"] == []
    assert record["isolation"] == "strict" and record["unsandboxed_override"] is False
    assert datetime.fromisoformat(record["end"]) >= datetime.fromisoformat(record["start"])
    assert log.read_text(encoding="utf-8") == original_log + json.dumps(later) + "\n"
    if os.name != "nt":
        assert output.stat().st_mode & 0o777 == 0o700
        assert all(path.stat().st_mode & 0o777 == 0o600 for path in output.iterdir())
    assert str(output / "report.md") in capsys.readouterr().err


@pytest.mark.usefixtures("strict_post_run_claude")
@pytest.mark.parametrize("exit_code", [0, 1])
def test_post_run_reports_permission_denials(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exit_code: int,
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    monkeypatch.chdir(run_dir)
    monkeypatch.setenv("FAKE_POST_RUN_REPORT", "Review with missing evidence.")
    monkeypatch.setenv("FAKE_POST_RUN_EXIT", str(exit_code))
    commands = ["cat closeout/report-alice.md", "gh issue view 800"]
    denials = [{"tool_name": "Bash", "tool_input": {"command": command}} for command in commands]
    denials.append({"tool_name": "Bash", "tool_input": {}})
    monkeypatch.setenv("FAKE_POST_RUN_DENIALS", json.dumps(denials))

    assert (
        invoke(
            ["post-run", "--agent", "fresh", "--harness", "claude"],
            programs=programs(area),
            reader=no_hub(),
        )
        == exit_code
    )
    record = json.loads((run_dir / "post-run" / "record.json").read_text(encoding="utf-8"))
    assert record["outcome"] == ("completed_with_denials" if exit_code == 0 else "failed")
    assert record["denied_tool_calls"] == 3
    assert record["denied_commands"] == commands
    assert "WARNING: post-run review had 3 permission denials" in capsys.readouterr().out


@pytest.mark.usefixtures("strict_post_run_claude")
def test_post_run_fresh_renders_optional_sections_and_keeps_first_report(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    original = _write_run_manifest(area, RUN)
    modern_state = area["root"] / "installed hub" / "state"
    run_dir = modern_state / "runs" / RUN
    run_dir.mkdir(parents=True)
    manifest = json.loads((original / "manifest.json").read_text(encoding="utf-8"))
    manifest.update(
        goal="Address example/target#42",
        pr_url="https://github.com/example/target/pull/6",
        merged_sha="a" * 40,
        agents=[{"name": "charlie", "harness": "claude-code", "model": "haiku", "effort": "low"}],
    )
    (modern_state / "hub.json").write_text(json.dumps(manifest["hub"]), encoding="utf-8")
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    closeout = run_dir / "closeout"
    closeout.mkdir()
    (closeout / "report-0001.md").write_text("untrusted data", encoding="utf-8")
    (closeout / "index.json").write_text("{}", encoding="utf-8")
    (closeout / "unrelated.md").touch()
    custom_logs = area["root"] / "run logs"
    custom_logs.mkdir()
    (custom_logs / "hub.log").touch()
    (modern_state / "logs").mkdir()
    (modern_state / "logs" / "hub.log").touch()
    CLI.denise.write_joined_settings(run_dir, {}, logs_dir=custom_logs)
    monkeypatch.chdir(closeout)
    monkeypatch.setenv("FAKE_POST_RUN_REPORT", "First report")
    options = [
        "post-run",
        "--agent",
        "fresh",
        "--harness",
        "claude",
        "--model",
        "opus",
        "--effort",
        "high",
        "--lessons-issue",
        "#3",
        "--nits-issue",
        "#4",
        "--live-validation-issue",
        "#800",
    ]
    assert invoke(options, programs=programs(area), reader=no_hub()) == 0
    (first,) = launches(area)
    argv = first["argv"]
    assert argv[:4] == ["--model", "opus", "--effort", "high"]
    assert "--resume" not in argv
    session = argv[argv.index("--session-id") + 1]
    assert re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", session)
    settings = json.loads(argv[argv.index("--settings") + 1])
    policy = settings["sandbox"]["filesystem"]
    allowed = settings["permissions"]["allow"]
    evidence_commands = [
        f"cat -- '{(run_dir / 'manifest.json').as_posix()}'",
        f"cat -- '{(closeout / 'report-0001.md').as_posix()}'",
        f"cat -- '{(closeout / 'index.json').as_posix()}'",
        "git --no-pager show --no-ext-diff --no-textconv origin/main:docs/development/lessons.md",
    ]
    assert set(allowed) == {
        *(f"Bash({command})" for command in evidence_commands),
        "Bash(gh api repos/example/target/git/matching-refs/heads/* --method GET)",
        "Bash(gh issue view *)",
        "Bash(gh issue list *)",
        "Bash(gh pr view *)",
        "Bash(gh pr checks *)",
        "Bash(gh pr diff *)",
        "Bash(gh run view *)",
        "Bash(gh search issues *)",
    }
    assert "Bash(gh api *)" not in allowed
    assert not any("git ls-remote" in rule for rule in allowed)
    for command in evidence_commands:
        assert command in first["stdin"]
    assert str(modern_state.parent / "token") in policy["denyRead"]
    assert str(modern_state.parent / "token") not in first["stdin"]
    assert first["cwd"] == str(area["checkout"])
    for part in (
        "## Lessons",
        "## Minor nits",
        "## Live-run validation",
        "check every visible entry",
        "isMinimized",
        "## Unread evidence",
        "Prefer plain, single commands",
        "`gh pr diff`",
        "`gh run view`",
        "`gh issue list --search` or `gh search issues`",
        "GitHub Actions step-log\ndownloads are outside the post-run review scope",
        "The listed run evidence directories are available to the review, "
        "except that a\nlegacy top-level state hub log may stay outside the "
        "working directories. Where\nthe harness uses a shell sandbox, its read "
        "and write denials still apply inside\nthem",
        "Evidence line for the batch review",
        "verify whether that exact",
        "gh api repos/example/target/git/matching-refs/heads/<branch> --method GET",
        "Any other lookup failure is unverified, not deleted.",
        "example/target#42",
        "https://github.com/example/target/pull/6",
        "a" * 40,
        str(closeout),
        str(custom_logs),
        str(modern_state / "logs" / "hub.log"),
    ):
        assert part in first["stdin"]

    template = area["root"] / "override.txt"
    template.write_bytes(b"Review ${run_id}\r\n${optional_sections}Result only.\r\n")
    monkeypatch.setenv("FAKE_POST_RUN_REPORT", "Second report")
    assert (
        invoke(
            ["post-run", "--agent", "fresh", "--prompt-file", str(template)],
            programs=programs(area),
            reader=no_hub(),
        )
        == 0
    )
    _, second = launches(area)
    assert second["argv"][:4] == ["--model", "haiku", "--effort", "low"]
    assert second["stdin"] == f"Review {RUN}\r\nResult only.\r\n"
    output = run_dir / "post-run"
    (rerun,) = output.glob("rerun-*")
    assert (output / "report.md").read_text(encoding="utf-8") == "First report\n"
    assert (rerun / "report.md").read_text(encoding="utf-8") == "Second report\n"
    assert (rerun / "prompt.md").read_bytes() == second["stdin"].encode("utf-8")
    first_record = json.loads((output / "record.json").read_text(encoding="utf-8"))
    assert first_record["conversation_id"] == session
    assert first_record["conversation_source"] == "launcher"


def test_post_run_and_sessions_dirs_use_agent_dir_mode_and_preserve_windows_acls(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1064: post-run/, rerun-*/, and sessions/ preserve Windows ACLs while token/ stays 0o700."""

    from agent_hub_common import load_or_create_token
    from agent_hub_common.discovery import HubPlacement, create_hub_dirs
    from windows_acl import assert_windows_dacl_inherits, assert_windows_dacl_owner_only

    namespace = area["root"] / "acl-hub"
    placement = HubPlacement(
        state_dir=namespace / "state",
        token_file=namespace / "token" / "token",
        new=False,
        name=None,
        worktree_root=None,
        git_common_dir=None,
    )
    create_hub_dirs(placement)
    load_or_create_token(None, placement.token_file)

    calls: list[tuple[Path, int]] = []
    original_mkdir = Path.mkdir

    def record_mkdir(
        path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False
    ) -> None:
        calls.append((path, mode))
        original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    probed_post_run = placement.state_dir / "runs" / "probe" / "post-run"
    probed_post_run.mkdir(parents=True)
    with monkeypatch.context() as patch:
        patch.setattr(CLI, "agent_dir_mode", lambda: 0o755)
        patch.setattr(Path, "mkdir", record_mkdir)
        probed_rerun = CLI._create_post_run_rerun_dir(probed_post_run)
    assert (probed_rerun, 0o755) in calls

    # Real launcher run creates sessions/ using agent_dir_mode().
    custom_sessions = placement.state_dir / "sessions"
    bob_active = {"workflow": workflow(), "agents": [agent_row("idle", context="c1")]}
    bob_done = {"workflow": workflow(), "agents": [agent_row("released", context="c1")]}
    done_hub = FakeHub(after_launches(area, bob_active, bob_done), "bob")
    with monkeypatch.context() as patch:
        patch.setattr(CLI, "agent_dir_mode", lambda: 0o755)
        patch.setattr(Path, "mkdir", record_mkdir)
        assert (
            invoke(
                start_words(
                    area,
                    "bob",
                    "implementer",
                    "codex",
                    "--workdir",
                    str(area["worktree"]),
                    "--sessions-dir",
                    str(custom_sessions),
                ),
                programs=programs(area),
                reader=done_hub,
                workspace=workspace_of(area),
            )
            == 0
        )
    assert (custom_sessions, 0o755) in calls

    # Real post-run + rerun under create_hub_dirs() state/.
    original = _write_run_manifest(area, RUN)
    manifest = json.loads((original / "manifest.json").read_text(encoding="utf-8"))
    (placement.state_dir / "hub.json").write_text(json.dumps(manifest["hub"]), encoding="utf-8")
    run_dir = placement.state_dir / "runs" / RUN
    run_dir.mkdir(parents=True, mode=CLI.agent_dir_mode())
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    # Probe post-run/ directory creation with sentinel agent_dir_mode().
    probe_run_id = "20260417_probeacl"
    probe_run_dir = placement.state_dir / "runs" / probe_run_id
    probe_run_dir.mkdir(parents=True)
    probe_manifest = {**manifest, "run_id": probe_run_id}
    (probe_run_dir / "manifest.json").write_text(json.dumps(probe_manifest), encoding="utf-8")

    monkeypatch.setenv("FAKE_POST_RUN_REPORT", "Codex ACL check.")
    monkeypatch.setenv("FAKE_CODEX_MCP_LIST", "[]")
    monkeypatch.setenv(
        "FAKE_CODEX_STARTUP_CONFIG", json.dumps({"configRequirements": {"requirements": None}})
    )
    monkeypatch.chdir(probe_run_dir)
    with monkeypatch.context() as patch:
        patch.setattr(CLI, "agent_dir_mode", lambda: 0o755)
        patch.setattr(Path, "mkdir", record_mkdir)
        assert (
            invoke(
                ["post-run", "--agent", "fresh", "--harness", "codex"],
                programs=programs(area),
                reader=no_hub(),
            )
            == 0
        )
    assert (probe_run_dir / "post-run", 0o755) in calls

    # Real un-monkeypatched post-run + rerun + sessions check.
    real_sessions = placement.state_dir / "real-sessions"
    real_bob_hub = FakeHub(
        after_launches(area, *([bob_active] * (len(launches(area)) + 1)), bob_done),
        "bob",
    )
    assert (
        invoke(
            start_words(
                area,
                "bob",
                "implementer",
                "codex",
                "--workdir",
                str(area["worktree"]),
                "--sessions-dir",
                str(real_sessions),
            ),
            programs=programs(area),
            reader=real_bob_hub,
            workspace=workspace_of(area),
        )
        == 0
    )
    session_file = real_sessions / "bob.jsonl"
    assert session_file.is_file()

    monkeypatch.chdir(run_dir)
    assert (
        invoke(
            ["post-run", "--agent", "fresh", "--harness", "codex"],
            programs=programs(area),
            reader=no_hub(),
        )
        == 0
    )
    assert (
        invoke(
            ["post-run", "--agent", "fresh", "--harness", "codex"],
            programs=programs(area),
            reader=no_hub(),
        )
        == 0
    )
    output = run_dir / "post-run"
    (rerun,) = output.glob("rerun-*")
    if sys.platform == "win32":
        assert_windows_dacl_owner_only(placement.token_file.parent)
        assert_windows_dacl_owner_only(placement.token_file)
        for path in (
            real_sessions,
            session_file,
            output,
            output / "prompt.md",
            output / "report.md",
            output / "record.json",
            rerun,
            rerun / "prompt.md",
            rerun / "report.md",
            rerun / "record.json",
        ):
            assert_windows_dacl_inherits(path)
    else:
        assert placement.token_file.parent.stat().st_mode & 0o777 == 0o700
        assert real_sessions.stat().st_mode & 0o777 == 0o700
        assert output.stat().st_mode & 0o777 == 0o700
        assert rerun.stat().st_mode & 0o777 == 0o700
        assert all(p.stat().st_mode & 0o777 == 0o600 for p in rerun.iterdir())


@pytest.mark.parametrize(
    ("given", "rendered"),
    [
        ("3", "#3"),
        ("4", "#4"),
        ("800", "#800"),
        ("#3", "#3"),
        ("RoboNater/robomate#800", "RoboNater/robomate#800"),
        (
            "https://github.com/RoboNater/robomate/issues/800",
            "https://github.com/RoboNater/robomate/issues/800",
        ),
    ],
)
def test_post_run_issue_reference_keeps_existing_forms(given: str, rendered: str) -> None:
    assert CLI.issue_reference(given) == rendered


def test_post_run_prompt_renders_run_first_checks_and_session_telemetry(
    area: dict[str, Path],
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    area["sessions"].mkdir(exist_ok=True)
    for agent in CLI.POST_RUN_AGENTS:
        (area["sessions"] / f"{agent}.jsonl").touch()
        (area["sessions"] / f"{agent}-bridge.jsonl").touch()
    args = argparse.Namespace(
        sessions_dir=None,
        prompt_file=None,
        lessons_issue="3",
        nits_issue="4",
        live_validation_issue="800",
    )
    prompt, logs_dir = CLI.post_run_prompt(args, manifest, run_dir)
    assert logs_dir == (run_dir / "logs").resolve()
    live_validation = prompt.split("## Live-run validation\n", 1)[1].split("\n## ", 1)[0]
    assert "Make no changes to the issue or its comments." in live_validation
    for part in (
        "Re-fetch #800 and check every visible entry",
        "the served `git_revision` and this run's evidence",
        "one result (pass, fail or not exercised)",
        "Evidence line for the batch review",
        "observed fact (times, counts or links)",
        "including when that commit is blank",
        "`post-run/record.json`",
        "report what you did without assigning a result",
        "Leave that result to the batch review",
        "Propose a new entry, using the issue's template",
        "durable post-run artifacts",
        "whose failure would be silent",
        "ordinary runs can hit",
    ):
        assert part in live_validation
    for part in (
        "`git_revision` is the robomate code's revision",
        "not the target repository's",
        "guide text the agents received is what counts",
        "`robomate.guides.digests`",
        "do not judge from a guides checkout read after the run",
    ):
        assert part in live_validation
    for judgment in ("ready to complete", "expired", "count still open"):
        assert judgment not in live_validation
    for part in (
        "## Lessons",
        "Propose an addition or update to #3 only when this run's",
        "closeout reports, review, or logs surface a candidate lesson",
        "`None warranted.`",
        "do not fetch the issue",
        "low-cost search for the same term",
        "separate triage for #3 owns full deduplication",
        "## Minor nits",
        "Propose an addition or update to #4 only when this run's",
        "closeout reports, review, or logs surface a candidate minor nit",
        "separate triage for #4 owns full deduplication",
        "prefer these for exact UTC",
        "targeted queries against the raw launcher logs",
        "an earlier harness's log is kept here beside the current",
        "`<agent>.<n>.jsonl`",
        "## Robomate source and served guides",
        "`robomate.revision` in the manifest) is the revision of",
        "not the target repository's",
        "whether that tree",
        "had uncommitted tracked changes in `robomate.dirty`",
        "`robomate.guides.path` and `robomate.guides.source`",
        "`bundled`, `editable` or `state`",
        "`robomate.guides.digests` maps each role",
        "`get_role_guide` bridge telemetry",
        "`bridges` object maps every agent",
        "served text is what counts",
        f": {area['sessions']}\n",
        str(area["sessions"] / "alice.jsonl"),
        str(area["sessions"] / "alice-bridge.jsonl"),
        str(area["sessions"] / "bob.jsonl"),
        str(area["sessions"] / "bob-bridge.jsonl"),
        str(area["sessions"] / "charlie.jsonl"),
        str(area["sessions"] / "charlie-bridge.jsonl"),
    ):
        assert part in prompt
    assert "Check 3 for existing lessons" not in prompt
    assert "Check 4 for existing nits" not in prompt
    assert "Re-fetch 800" not in prompt

    args.lessons_issue = "#3"
    args.nits_issue = "RoboNater/robomate#800"
    args.live_validation_issue = "https://github.com/RoboNater/robomate/issues/800"
    prompt, _ = CLI.post_run_prompt(args, manifest, run_dir)
    assert "Propose an addition or update to #3 only when" in prompt
    assert "Propose an addition or update to RoboNater/robomate#800 only when" in prompt
    assert "Re-fetch https://github.com/RoboNater/robomate/issues/800 and check" in prompt
    assert "##3" not in prompt
    assert "Re-fetch #https" not in prompt


def test_post_run_prompt_lists_existing_agent_artifacts_and_marks_gaps(
    area: dict[str, Path],
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    logs = area["root"] / "launcher logs"
    logs.mkdir()
    sessions = area["root"] / "operator sessions"
    sessions.mkdir()
    CLI.denise.write_joined_settings(run_dir, {}, logs_dir=logs)
    for name in ("alice.log", "alice.err.log", "charlie.out.log", "charlie.err.log"):
        (logs / name).touch()
    for name in ("alice.jsonl", "bob.1.jsonl", "charlie-bridge.jsonl", "bob.2-other.jsonl"):
        (sessions / name).touch()
    # The active file path may be unusable even though a directory has its name.
    (logs / "bob.log").mkdir()
    args = argparse.Namespace(
        sessions_dir=str(sessions),
        prompt_file=None,
        lessons_issue=None,
        nits_issue=None,
        live_validation_issue=None,
    )

    prompt, rendered_logs = CLI.post_run_prompt(args, manifest, run_dir)

    assert rendered_logs == logs
    lines = prompt.splitlines()
    assert "- Hub log: Unavailable." in lines
    assert "- Hub launcher log: Unavailable." in lines
    assert f"- alice: {logs / 'alice.log'}, {logs / 'alice.err.log'}" in lines
    assert "- bob: Unavailable." in lines
    assert f"- charlie: {logs / 'charlie.out.log'}, {logs / 'charlie.err.log'}" in lines
    assert f"- alice launcher session: {sessions / 'alice.jsonl'}" in lines
    assert f"- bob launcher session: {sessions / 'bob.1.jsonl'}" in lines
    assert "- bob bridge telemetry: Unavailable." in lines
    assert "- charlie launcher session: Unavailable." in lines
    assert f"- charlie bridge telemetry: {sessions / 'charlie-bridge.jsonl'}" in lines


@pytest.mark.parametrize(
    ("hub", "expected"),
    [
        (
            {"forge": "github", "origin": "https://github.com/example/target.git"},
            "gh api repos/example/target/git/matching-refs/heads/<branch> --method GET",
        ),
        (
            {"forge": "github", "origin": "git@github.com:example/target.git"},
            "gh api repos/example/target/git/matching-refs/heads/<branch> --method GET",
        ),
        (
            {
                "forge": "github",
                "origin": "https://user:secret@github.com/example/target.git/",
            },
            "gh api repos/example/target/git/matching-refs/heads/<branch> --method GET",
        ),
        (
            {"forge": "github", "origin": "https://ghe.example.com/Owner/Repo.git"},
            "gh api --hostname=ghe.example.com "
            "repos/Owner/Repo/git/matching-refs/heads/<branch> --method GET",
        ),
        (
            {"origin": "https://github.com/example/target.git"},
            "gh api repos/example/target/git/matching-refs/heads/<branch> --method GET",
        ),
        (
            {"forge": "gitlab", "origin": "https://gitlab.com/group/sub/project.git"},
            "glab api --hostname gitlab.com "
            "projects/group%2Fsub%2Fproject/repository/branches/<branch> --method GET",
        ),
        (
            {
                "forge": "gitlab",
                "origin": "git@gitlab-box.local:RoboNater/robomate-glab-sandbox.git",
            },
            "glab api --hostname gitlab-box.local "
            "projects/RoboNater%2Frobomate-glab-sandbox/repository/branches/<branch> --method GET",
        ),
        ({"forge": "github", "origin": "/srv/git/target.git"}, None),
        ({"forge": "unknown", "origin": "https://gitlab-box.local/group/project.git"}, None),
        ({"forge": "github", "origin": "file:///srv/git/target.git"}, None),
        ({"forge": "github", "origin": "https://github.com/owner/only/extra.git"}, None),
    ],
)
def test_post_run_remote_heads_command_uses_forge_api(
    hub: dict[str, str], expected: str | None
) -> None:
    command = CLI.post_run_remote_heads_command({"hub": hub})
    assert command == expected
    rule = CLI.post_run_remote_heads_allow_rule(command)
    if expected is None:
        assert rule is None
    else:
        assert command is not None
        assert "git ls-remote" not in command
        assert "secret" not in command
        assert rule == f"Bash({command.replace('<branch>', '*')})"


@pytest.mark.parametrize(
    ("forge", "origin", "command_fragment"),
    [
        (
            "github",
            "https://github.com/example/target.git",
            "gh api repos/example/target/git/matching-refs/heads/<branch> --method GET",
        ),
        (
            "gitlab",
            "git@gitlab-box.local:RoboNater/robomate-glab-sandbox.git",
            "glab api --hostname gitlab-box.local "
            "projects/RoboNater%2Frobomate-glab-sandbox/repository/branches/<branch> --method GET",
        ),
    ],
)
def test_post_run_prompt_renders_forge_api_branch_check(
    area: dict[str, Path],
    forge: str,
    origin: str,
    command_fragment: str,
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["hub"].update(forge=forge, origin=origin)
    args = argparse.Namespace(
        sessions_dir=None,
        prompt_file=None,
        lessons_issue=None,
        nits_issue=None,
        live_validation_issue=None,
    )
    prompt, _ = CLI.post_run_prompt(args, manifest, run_dir)
    assert command_fragment in prompt
    assert "Any other lookup failure is unverified, not deleted." in prompt
    assert "git ls-remote" not in prompt


def test_post_run_prompt_reports_unavailable_forge_branch_check(
    area: dict[str, Path],
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["hub"].update(forge="unknown", origin="/srv/git/target.git")
    args = argparse.Namespace(
        sessions_dir=None,
        prompt_file=None,
        lessons_issue=None,
        nits_issue=None,
        live_validation_issue=None,
    )
    prompt, _ = CLI.post_run_prompt(args, manifest, run_dir)
    assert "No forge API check is available for this origin" in prompt
    assert "gh api repos/" not in prompt
    assert "glab api" not in prompt
    assert "git ls-remote" not in prompt


@pytest.mark.parametrize(
    ("hub", "expected_rule"),
    [
        (
            {"forge": "github", "origin": "https://github.com/example/target.git"},
            "Bash(gh api repos/example/target/git/matching-refs/heads/* --method GET)",
        ),
        (
            {
                "forge": "gitlab",
                "origin": "git@gitlab-box.local:RoboNater/robomate-glab-sandbox.git",
            },
            "Bash(glab api --hostname gitlab-box.local "
            "projects/RoboNater%2Frobomate-glab-sandbox/repository/branches/* --method GET)",
        ),
        ({"forge": "unknown", "origin": "/srv/git/target.git"}, None),
    ],
)
def test_post_run_claude_allow_rules_use_forge_api_branch_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hub: dict[str, str],
    expected_rule: str | None,
) -> None:
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    checkout = (tmp_path / "checkout").resolve()
    checkout.mkdir()
    git(checkout, "init", "-q")
    origin = str(tmp_path / "local.git") if hub["origin"].startswith("/") else hub["origin"]
    git(checkout, "remote", "add", "origin", origin)
    state = (tmp_path / "hub" / "state").resolve()
    token_file = (tmp_path / "hub" / "token" / "token").resolve()
    token_file.parent.mkdir(parents=True)
    token_file.write_text("secret-token-value\n", encoding="utf-8")
    logs_dir = (tmp_path / "logs").resolve()
    logs_dir.mkdir()
    manifest = {"hub": {"hub_id": HUB, "checkout": str(checkout), **hub, "origin": origin}}
    argv = CLI.post_run_claude_argv(
        ["claude"],
        checkout,
        checkout,
        state,
        token_file,
        logs_dir,
        state / "sessions",
        "sonnet",
        "",
        None,
        session_id="launcher-session",
        unsandboxed=False,
        artifact_commands=[],
        remote_heads_command=CLI.post_run_remote_heads_command(manifest),
    )
    settings = json.loads(argv[argv.index("--settings") + 1])
    allowed = set(settings["permissions"]["allow"])
    assert not any("git ls-remote" in rule for rule in allowed)
    assert "Bash(gh api *)" not in allowed
    if expected_rule is None:
        assert not any("matching-refs" in rule or "repository/branches" in rule for rule in allowed)
    else:
        assert expected_rule in allowed
        if hub["forge"] == "github":
            assert not any("glab api" in rule for rule in allowed)
        else:
            assert not any("matching-refs" in rule for rule in allowed)


def _prompt_evidence_paths(prompt: str, root: Path) -> set[Path]:
    paths: set[Path] = set()
    root_forms = sorted({str(root), root.as_posix()}, key=len, reverse=True)
    for line in prompt.splitlines():
        stripped = line.strip()
        if stripped.startswith("cat -- "):
            command = shlex.split(stripped)
            assert command[:2] == ["cat", "--"]
            paths.add(Path(command[2]))
            continue
        for form in root_forms:
            for match in re.finditer(re.escape(form) + r"[^\n,()]*", line):
                raw = match.group(0).rstrip()
                if raw:
                    paths.add(Path(raw))
    return paths


def _covered(path: Path, roots: list[Path]) -> bool:
    path = path.resolve()
    return any(path == root or path.is_relative_to(root) for root in roots)


@pytest.mark.parametrize("layout", ["modern", "legacy"])
@pytest.mark.parametrize("external_sessions", [False, True])
@pytest.mark.parametrize("top_level_hub_log", [False, True])
def test_post_run_claude_argv_adds_evidence_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    layout: str,
    external_sessions: bool,
    top_level_hub_log: bool,
) -> None:
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    root = tmp_path / "evidence"
    checkout = (root / "checkout").resolve()
    checkout.mkdir(parents=True)
    git(checkout, "init", "-q")
    git(checkout, "remote", "add", "origin", "https://github.com/example/target.git")
    workdir = checkout
    if layout == "modern":
        state = (root / "hub" / "state").resolve()
        token_file = (root / "hub" / "token" / "token").resolve()
    else:
        state = (root / "legacy" / ".robomate").resolve()
        token_file = (state / "token").resolve()
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text("secret-token-value\n", encoding="utf-8")
    run_dir = state / "runs" / RUN
    closeout = run_dir / "closeout"
    closeout.mkdir(parents=True)
    for path in (
        run_dir / "manifest.json",
        run_dir / "report.md",
        closeout / "index.json",
        closeout / "report-0001.md",
    ):
        path.write_text("{}\n", encoding="utf-8")
    logs_dir = (root / "launcher-logs").resolve()
    logs_dir.mkdir()
    for name in ("hub.log", "alice.log", "bob.log", "charlie.log"):
        (logs_dir / name).write_text("log line\n", encoding="utf-8")
    if top_level_hub_log:
        (state / "hub.log").write_text("legacy hub log\n", encoding="utf-8")
    else:
        (state / "logs").mkdir(parents=True, exist_ok=True)
        (state / "logs" / "hub.log").write_text("hub log\n", encoding="utf-8")
    sessions = (root / "external-sessions" if external_sessions else state / "sessions").resolve()
    sessions.mkdir(parents=True)
    for agent in ("alice", "bob", "charlie"):
        (sessions / f"{agent}.jsonl").write_text("{}\n", encoding="utf-8")
        (sessions / f"{agent}-bridge.jsonl").write_text("{}\n", encoding="utf-8")
    CLI.denise.write_joined_settings(run_dir, {}, logs_dir=logs_dir)
    manifest = {
        "run_id": RUN,
        "workflow_id": f"wf-{RUN}",
        "status": "done",
        "hub": {
            "hub_id": HUB,
            "name": "hub",
            "checkout": str(checkout),
            "origin": "https://github.com/example/target.git",
            "forge": "github",
            "url": "http://127.0.0.1:9",
        },
        "agents": [
            {"name": "alice", "harness": "codex"},
            {"name": "bob", "harness": "codex"},
            {"name": "charlie", "harness": "claude-code"},
        ],
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    artifact_commands = CLI.post_run_artifact_commands(run_dir)
    args = argparse.Namespace(
        sessions_dir=str(sessions) if external_sessions else None,
        prompt_file=None,
        lessons_issue=None,
        nits_issue=None,
        live_validation_issue=None,
    )
    prompt, prompt_logs_dir = CLI.post_run_prompt(args, manifest, run_dir, artifact_commands)
    assert prompt_logs_dir == logs_dir
    argv = CLI.post_run_claude_argv(
        ["claude"],
        workdir,
        checkout,
        state,
        token_file,
        prompt_logs_dir,
        sessions,
        "sonnet",
        "",
        None,
        session_id="launcher-session",
        unsandboxed=False,
        artifact_commands=artifact_commands,
        remote_heads_command=CLI.post_run_remote_heads_command(manifest),
    )
    add_dirs = [Path(argv[index + 1]) for index, word in enumerate(argv) if word == "--add-dir"]
    assert len(add_dirs) == len(set(add_dirs))
    add_roots = [path.resolve() for path in add_dirs]
    assert logs_dir in add_roots
    token_dir = token_file.parent
    assert token_dir not in add_roots
    assert not _covered(token_file, add_roots)
    if layout == "modern":
        assert state in add_roots
    else:
        # Legacy state holds the token, so add its evidence subdirectories only.
        assert state not in add_roots
        assert (state / "runs").resolve() in add_roots
        if top_level_hub_log:
            assert not _covered(state / "hub.log", add_roots)
        else:
            assert (state / "logs").resolve() in add_roots
    if external_sessions:
        assert sessions in add_roots
    else:
        assert _covered(sessions, add_roots)

    prompt_paths = _prompt_evidence_paths(prompt, root)
    assert prompt_paths
    assert all(token_file != path.resolve() for path in prompt_paths)
    evidence_dirs = {
        path.resolve() if path.is_dir() else path.resolve().parent for path in prompt_paths
    }
    if layout == "legacy" and top_level_hub_log:
        # The legacy top-level hub log's directory is the token directory.
        assert state in evidence_dirs
        assert not _covered(state / "hub.log", add_roots)
        evidence_dirs.remove(state)
    for directory in evidence_dirs:
        assert _covered(directory, add_roots), directory
    cat_commands = [
        line.strip() for line in prompt.splitlines() if line.strip().startswith("cat -- ")
    ]
    assert cat_commands
    settings = json.loads(argv[argv.index("--settings") + 1])
    allowed = set(settings["permissions"]["allow"])
    assert "Bash(gh api repos/example/target/git/matching-refs/heads/* --method GET)" in allowed
    assert "Bash(git ls-remote --heads origin)" not in allowed
    for command in cat_commands:
        path = Path(shlex.split(command)[2])
        assert _covered(path, add_roots)
        assert f"Bash({command})" in allowed
    # Structured jq queries target the launcher logs and session bridge logs.
    query_paths = {
        path.resolve()
        for path in prompt_paths
        if path.suffix == ".log" or path.name.endswith(".jsonl")
    }
    if layout == "legacy" and top_level_hub_log:
        query_paths.discard((state / "hub.log").resolve())
    assert query_paths
    for path in query_paths:
        assert _covered(path, add_roots), path

    filesystem = settings["sandbox"]["filesystem"]
    token_deny = token_file if token_file.parent == state else token_file.parent
    assert filesystem["denyRead"] == [
        str(token_deny),
        *(str(state / f"hub.db{suffix}") for suffix in ("", "-wal", "-shm", "-journal")),
    ]
    git_common = CLI.git_text(workdir, "rev-parse", "--path-format=absolute", "--git-common-dir")
    expected_deny_write = list(
        dict.fromkeys(
            [
                str(workdir),
                str(checkout),
                str(state),
                str(logs_dir),
                *([git_common] if git_common else []),
            ]
        )
    )
    if external_sessions:
        expected_deny_write.append(str(sessions))
    assert filesystem["denyWrite"] == expected_deny_write
    for add_root in add_roots:
        assert any(
            add_root == Path(rule).resolve() or add_root.is_relative_to(Path(rule).resolve())
            for rule in filesystem["denyWrite"]
        ), add_root


def test_post_run_evidence_dirs_skips_token_directory_and_ancestors(tmp_path: Path) -> None:
    hub = tmp_path / "hub"
    state = hub / "state"
    state.mkdir(parents=True)
    token_file = hub / "token" / "token"
    token_file.parent.mkdir(parents=True)
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    direct = CLI.post_run_evidence_dirs(state, token_file, logs_dir, token_file.parent)
    assert token_file.parent.resolve() not in direct
    inside = (token_file.parent / "sub").resolve()
    inside_dirs = CLI.post_run_evidence_dirs(state, token_file, logs_dir, inside)
    assert inside not in inside_dirs
    assert token_file.parent.resolve() not in inside_dirs
    assert not _covered(inside, inside_dirs)
    ancestor = CLI.post_run_evidence_dirs(state, token_file, logs_dir, hub)
    assert hub.resolve() not in ancestor
    assert token_file.parent.resolve() not in ancestor
    assert not _covered(token_file, ancestor)
    assert state.resolve() in ancestor
    assert logs_dir.resolve() in ancestor


@pytest.mark.parametrize("reported", [False, True])
@pytest.mark.parametrize("fresh", [False, True])
def test_post_run_codex_with_network_and_all_mcp_disabled(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fresh: bool,
    reported: bool,
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    manifest_path = run_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["agents"].append(
        {"name": "charlie", "harness": "codex", "model": "saved-model", "effort": "high"}
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    now = datetime.now(UTC)
    saved_log(
        area,
        POST_RUN_CONVERSATION,
        now,
        now,
        "charlie",
        run_id=RUN,
        harness="codex",
        model="saved-model",
        effort="high",
    )
    log = area["sessions"] / "charlie.jsonl"
    later = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    later.update(run_id="later", conversation_id="3d9847a6-cc5a-425d-ae64-26f47905face")
    with log.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(later) + "\n")
    preflights: list[tuple[str, str]] = []

    def sandbox_checked(harness: str, *, agent: str) -> Any:
        preflights.append((harness, agent))
        return CLI.SandboxCheck(status="passed")

    monkeypatch.setattr(CLI, "sandbox_preflight", sandbox_checked)
    variables = ("ROBOMATE_HUB_URL", "ROBOMATE_TOKEN_FILE", "HUB_DB_PATH", "AGENT_NAME")
    for variable in variables:
        monkeypatch.setenv(variable, "must be stripped")
    monkeypatch.setenv(
        "FAKE_MCP_SERVERS",
        json.dumps([{"name": name, "enabled": True} for name in ("robomate", "external")]),
    )
    monkeypatch.setenv("FAKE_POST_RUN_REPORT", "Codex review with café.")
    if reported:
        monkeypatch.setenv("FAKE_ID_LINE", ID_LINES["codex"])
    monkeypatch.chdir(run_dir)
    words = ["post-run", "--agent", "fresh", "--harness", "codex"] if fresh else ["post-run"]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 0
    assert preflights == [("codex", "fresh" if fresh else "charlie")]
    (launch,) = launches(area)
    argv = launch["argv"]
    assert "sandbox_mode=read-only" in argv
    assert "approval_policy=never" in argv
    assert ("windows.sandbox=unelevated" in argv) is (sys.platform == "win32")
    assert "features.plugins=false" in argv
    profile = next(arg.split("=")[1] for arg in argv if arg.startswith("default_permissions="))
    assert f"permissions.{profile}.filesystem.:root=read" in argv
    assert f"permissions.{profile}.network.enabled=true" in argv
    assert all(f"mcp_servers.{name}.enabled=false" in argv for name in ("robomate", "external"))
    assert argv[argv.index("exec") : argv.index("exec") + 6] == [
        "exec",
        "--json",
        "--model",
        "saved-model",
        "-c",
        "model_reasoning_effort=high",
    ]
    assert "--ephemeral" not in argv
    assert argv[-1] == "-"
    assert (
        ("resume" in argv and POST_RUN_CONVERSATION in argv) if not fresh else "resume" not in argv
    )
    assert launch["cwd"] == str(area["checkout" if fresh else "worktree"])
    assert all(launch["env"][name] is None for name in variables)
    output = run_dir / "post-run"
    assert launch["stdin"] == (output / "prompt.md").read_text(encoding="utf-8")
    assert (output / "report.md").read_text(encoding="utf-8") == "Codex review with café.\n"
    record = json.loads((output / "record.json").read_text(encoding="utf-8"))
    assert record["harness"] == "codex" and record["model"] == "saved-model"
    assert record["isolation"] == "read-only" and record["unsandboxed_override"] is False
    assert record["sandbox_check"] == "passed"
    if reported:
        assert record["conversation_id"] == IDS["codex"]
        assert record["conversation_source"] == "harness"
    elif fresh:
        assert record["conversation_id"] is None
        assert record["conversation_source"] is None
        assert "Codex did not report" in record["conversation_note"]
    else:
        assert record["conversation_id"] == POST_RUN_CONVERSATION
        assert record["conversation_source"] == "saved"
    warning = capsys.readouterr().err
    assert "WARNING:" in warning and "denyRead" in warning and "hub.db" in warning


@pytest.mark.parametrize("v2", [False, True])
def test_post_run_opencode_requires_opt_in_and_disables_all_mcp(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    v2: bool,
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    now = datetime.now(UTC)
    saved_log(
        area,
        "ses_recorded",
        now,
        now,
        "charlie",
        run_id=RUN,
        harness="opencode",
        model="provider/model",
        effort="high",
    )
    monkeypatch.chdir(run_dir)
    words = ["post-run"] if v2 else ["post-run", "--agent", "fresh", "--harness", "opencode"]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 2
    assert "pass --allow-unsandboxed" in capsys.readouterr().err
    assert not (run_dir / "post-run").exists()
    assert launches(area) == []

    names = ("robomate", "external")
    servers = {name: {"type": "local", "command": ["not-launched"]} for name in names}
    config = [{"info": {"mcp": {"servers": servers}}}] if v2 else {"mcp": servers}
    monkeypatch.setenv("FAKE_OPENCODE_CONFIG", json.dumps(config))
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "2.4.2" if v2 else "1.19.5")
    monkeypatch.setenv("FAKE_POST_RUN_REPORT", "OpenCode review with café.")
    monkeypatch.setenv("AGENT_NAME", "not-a-worker")
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", "must not be inherited")
    assert invoke([*words, "--allow-unsandboxed"], programs=programs(area), reader=no_hub()) == 0
    (launch,) = launches(area)
    argv = launch["argv"]
    assert argv[0] == "run" and "--format" in argv and "json" in argv
    assert ("--standalone" in argv) is v2
    assert launch["env"]["AGENT_NAME"] is None
    mcp = json.loads(launch["env"]["OPENCODE_CONFIG_CONTENT"])["mcp"]
    if v2:
        assert argv[-3:] == ["--session", "ses_recorded", "--fork"]
        assert set(mcp["servers"]) == set(names)
        assert all(server["disabled"] is True for server in mcp["servers"].values())
    else:
        assert "--session" not in argv
        assert mcp == {name: {"enabled": False} for name in names}
    output = run_dir / "post-run"
    assert launch["stdin"] == (output / "prompt.md").read_text(encoding="utf-8")
    assert (output / "report.md").read_text(encoding="utf-8") == "OpenCode review with café.\n"
    record = json.loads((output / "record.json").read_text(encoding="utf-8"))
    assert record["harness"] == "opencode" and record["isolation"] == "unsandboxed"
    assert record["unsandboxed_override"] is True
    if v2:
        assert record["conversation_id"] == "ses_recorded"
        assert record["conversation_source"] == "saved"
    else:
        assert record["conversation_id"] is None
        assert "OpenCode did not report" in record["conversation_note"]
    assert "WARNING:" in (warning := capsys.readouterr().err) and "shell read/write" in warning


@pytest.mark.parametrize("harness", ["codex", "opencode"])
def test_post_run_refuses_if_mcp_remains_enabled(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    harness: str,
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    monkeypatch.chdir(run_dir)
    monkeypatch.setenv("FAKE_MCP_SERVERS", '[{"name":"robomate","enabled":true}]')
    monkeypatch.setenv("FAKE_OPENCODE_CONFIG", '{"mcp":{"robomate":{"enabled":true}}}')
    monkeypatch.setenv("FAKE_IGNORE_MCP_OFF", "1")
    monkeypatch.setenv("FAKE_POST_RUN_REPORT", "Must not launch")
    assert (
        invoke(
            ["post-run", "--agent", "fresh", "--harness", harness, "--allow-unsandboxed"],
            programs=programs(area),
            reader=no_hub(),
        )
        == 2
    )
    assert "MCP" in capsys.readouterr().err
    assert launches(area) == []
    assert not (run_dir / "post-run").exists()


def test_post_run_refuses_managed_codex_profile_fallback(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    monkeypatch.chdir(run_dir)
    monkeypatch.setenv(
        "FAKE_CODEX_REQUIREMENTS",
        '{"allowedPermissionProfiles":{":workspace":true},"defaultPermissions":":workspace"}',
    )
    monkeypatch.setenv("FAKE_POST_RUN_REPORT", "Must not launch")
    assert (
        invoke(
            ["post-run", "--agent", "fresh", "--harness", "codex"],
            programs=programs(area),
            reader=no_hub(),
        )
        == 2
    )
    assert (
        "Managed Codex policy disallows the read-only post-run profile" in capsys.readouterr().err
    )
    assert launches(area) == []
    assert not (run_dir / "post-run").exists()


def test_post_run_native_windows_claude_requires_opt_in(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    post_run_transcript(area, monkeypatch)
    now = datetime.now(UTC)
    saved_log(area, POST_RUN_CONVERSATION, now, now, "charlie", run_id=RUN)
    monkeypatch.chdir(run_dir)
    monkeypatch.setattr(CLI.common, "NATIVE_WINDOWS", True)
    assert invoke(["post-run"], programs=programs(area), reader=no_hub()) == 2
    refusal = capsys.readouterr().err
    assert "--agent fresh --harness codex" in refusal and "--allow-unsandboxed" in refusal
    assert launches(area) == []
    assert not (run_dir / "post-run").exists()

    monkeypatch.setenv("FAKE_POST_RUN_REPORT", "Windows review")
    assert (
        invoke(["post-run", "--allow-unsandboxed"], programs=programs(area), reader=no_hub()) == 0
    )
    (launch,) = launches(area)
    argv = launch["argv"]
    sandbox = json.loads(argv[argv.index("--settings") + 1])["sandbox"]
    assert sandbox["failIfUnavailable"] is False
    assert "--strict-mcp-config" in argv
    record = json.loads((run_dir / "post-run" / "record.json").read_text(encoding="utf-8"))
    assert record["isolation"] == "unsandboxed" and record["unsandboxed_override"] is True
    assert "WARNING:" in (warning := capsys.readouterr().err) and "shell read/write" in warning


@pytest.mark.parametrize(
    ("guard", "remedy"),
    [
        ("active", "Wait for the workflow to end"),
        ("escalated", "Wait for the workflow to end"),
        ("locked", "Wait for it to exit and retry"),
        ("missing", "Use --agent fresh"),
        ("missing-transcript", "No local Claude Code transcript"),
        ("other-run", "Use --agent fresh"),
        ("opencode", "Or pass --allow-unsandboxed"),
        ("antigravity", "Use --agent fresh"),
        ("devin", "Use --agent fresh"),
        ("preflight", "sandbox preflight failed"),
    ],
)
@pytest.mark.usefixtures("strict_post_run_claude")
def test_post_run_guards_leave_no_review(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    guard: str,
    remedy: str,
) -> None:
    status = guard if guard in ("active", "escalated") else "done"
    run_dir = _write_run_manifest(area, RUN, status=status)
    monkeypatch.chdir(run_dir)
    if guard != "missing-transcript":
        post_run_transcript(area, monkeypatch)
    else:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(area["root"] / "missing profile"))
    now = datetime.now(UTC)
    if guard != "missing":
        harness = guard if guard in HARNESSES else "claude-code"
        conversation = POST_RUN_CONVERSATION if harness == "claude-code" else IDS[harness]
        assert conversation is not None
        saved_log(
            area,
            conversation,
            now,
            now,
            "charlie",
            run_id="different-run" if guard == "other-run" else RUN,
            harness=harness,
        )
    if guard == "preflight":

        def refuse_preflight(harness: str, *, agent: str) -> None:
            raise CLI.Usage("sandbox preflight failed")

        monkeypatch.setattr(CLI, "sandbox_preflight", refuse_preflight)
    if guard == "locked":
        with CLI.agent_lock(area["sessions"] / "charlie.jsonl"):
            assert invoke(["post-run"], programs=programs(area), reader=no_hub()) == 2
    else:
        words = ["post-run"]
        if guard in ("antigravity", "devin"):
            words.append("--allow-unsandboxed")
        assert invoke(words, programs=programs(area), reader=no_hub()) == 2
    assert not (run_dir / "post-run").exists()
    assert launches(area) == []
    assert remedy in capsys.readouterr().err


class _FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []
        self.on_sleep: Callable[[float], None] | None = None

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep is not None:
            self.on_sleep(seconds)


@pytest.mark.usefixtures("strict_post_run_claude")
def test_post_run_waits_for_a_launcher_lock_and_proceeds(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    post_run_transcript(area, monkeypatch)
    now = datetime.now(UTC)
    saved_log(area, POST_RUN_CONVERSATION, now, now, "charlie", run_id=RUN)
    monkeypatch.chdir(run_dir)
    monkeypatch.setenv("FAKE_POST_RUN_REPORT", "Waited then reviewed.")
    held = threading.Event()
    release = threading.Event()
    released = threading.Event()
    lock = area["sessions"] / "charlie.jsonl"

    def fake_launcher() -> None:
        with CLI.agent_lock(lock):
            held.set()
            release.wait(LIVENESS_S)
        released.set()

    thread = threading.Thread(target=fake_launcher, daemon=True)
    thread.start()
    clock = _FakeClock()
    try:
        assert held.wait(LIVENESS_S)

        def release_after_a_second(_: float) -> None:
            if clock.now - 100.0 >= 1.0 and not release.is_set():
                release.set()
                assert released.wait(LIVENESS_S)

        clock.on_sleep = release_after_a_second
        monkeypatch.setattr(CLI, "time", clock)
        code = invoke(
            ["post-run", "--launcher-wait-s", "30"],
            programs=programs(area),
            reader=no_hub(),
        )
    finally:
        release.set()
        thread.join(timeout=LIVENESS_S)

    assert code == 0
    assert released.is_set()
    assert clock.sleeps == [CLI.POST_RUN_LAUNCHER_POLL_S]
    captured = capsys.readouterr()
    assert "post-run: waiting for charlie to exit (0 s of 30 s)" in captured.out
    assert "launcher holds its lock" not in captured.err
    assert (run_dir / "post-run" / "report.md").read_text(encoding="utf-8") == (
        "Waited then reviewed.\n"
    )
    assert len(launches(area)) == 1


def _fake_launcher_clock(monkeypatch: pytest.MonkeyPatch, held: set[str]) -> _FakeClock:
    clock = _FakeClock()
    monkeypatch.setattr(CLI, "launcher_attached", lambda log: log.stem in held)
    monkeypatch.setattr(CLI, "time", clock)
    return clock


def test_post_run_launcher_wait_prints_progress_and_refuses_at_deadline(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = _fake_launcher_clock(monkeypatch, {"charlie", "alice"})
    logs = [Path("/sessions") / f"{agent}.jsonl" for agent in CLI.POST_RUN_AGENTS]

    with pytest.raises(CLI.Usage, match="The charlie launcher holds its lock"):
        CLI.wait_for_launcher_locks(logs, 30.0)

    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "post-run: waiting for charlie, alice to exit (0 s of 30 s)",
        "post-run: waiting for charlie, alice to exit (16 s of 30 s)",
    ]
    assert clock.sleeps == [CLI.POST_RUN_LAUNCHER_POLL_S] * 15


def test_post_run_launcher_wait_never_releases_and_stops_at_a_short_deadline(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = _fake_launcher_clock(monkeypatch, {"charlie"})
    logs = [Path("/sessions") / f"{agent}.jsonl" for agent in CLI.POST_RUN_AGENTS]

    with pytest.raises(CLI.Usage, match="The charlie launcher holds its lock"):
        CLI.wait_for_launcher_locks(logs, 3.0)

    assert capsys.readouterr().out.splitlines() == [
        "post-run: waiting for charlie to exit (0 s of 3 s)"
    ]
    assert clock.sleeps == [2.0, 1.0]


@pytest.mark.usefixtures("strict_post_run_claude")
def test_post_run_launcher_wait_zero_refuses_immediately(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    monkeypatch.chdir(run_dir)
    area["sessions"].mkdir(exist_ok=True)
    clock = _FakeClock()
    clock.on_sleep = lambda _: pytest.fail("zero launcher wait slept")
    monkeypatch.setattr(CLI, "time", clock)

    with CLI.agent_lock(area["sessions"] / "charlie.jsonl"):
        code = invoke(
            ["post-run", "--launcher-wait-s", "0"],
            programs=programs(area),
            reader=no_hub(),
        )

    assert code == 2
    captured = capsys.readouterr()
    assert "The charlie launcher holds its lock. Wait for it to exit and retry." in captured.err
    assert "waiting for" not in captured.out
    assert launches(area) == []
    assert not (run_dir / "post-run").exists()


@pytest.mark.usefixtures("strict_post_run_claude")
def test_post_run_omitted_launcher_wait_refuses_immediately(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    monkeypatch.chdir(run_dir)
    area["sessions"].mkdir(exist_ok=True)
    clock = _FakeClock()
    monkeypatch.setattr(CLI, "time", clock)

    with CLI.agent_lock(area["sessions"] / "charlie.jsonl"):
        code = invoke(["post-run"], programs=programs(area), reader=no_hub())

    assert code == 2
    captured = capsys.readouterr()
    assert "The charlie launcher holds its lock. Wait for it to exit and retry." in captured.err
    assert "waiting for" not in captured.out
    assert clock.sleeps == []
    assert launches(area) == []
    assert not (run_dir / "post-run").exists()


@pytest.mark.usefixtures("strict_post_run_claude")
def test_post_run_launcher_wait_ctrl_c_exits_cleanly_with_the_refusal_guidance(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    monkeypatch.chdir(run_dir)
    area["sessions"].mkdir(exist_ok=True)
    clock = _FakeClock()

    def interrupt(_: float) -> None:
        raise KeyboardInterrupt

    clock.on_sleep = interrupt
    monkeypatch.setattr(CLI, "time", clock)
    with CLI.agent_lock(area["sessions"] / "charlie.jsonl"):
        code = invoke(
            ["post-run", "--launcher-wait-s", "30"],
            programs=programs(area),
            reader=no_hub(),
        )

    assert code == CLI.common.EXIT_INTERRUPTED
    captured = capsys.readouterr()
    assert "post-run: waiting for charlie to exit (0 s of 30 s)" in captured.out
    assert "The charlie launcher holds its lock. Wait for it to exit and retry." in captured.err
    assert launches(area) == []
    assert not (run_dir / "post-run").exists()


@pytest.mark.parametrize("value", ["-1", "nan", "inf"])
def test_post_run_refuses_invalid_launcher_wait(
    area: dict[str, Path], capsys: pytest.CaptureFixture[str], value: str
) -> None:
    assert CLI.main(["post-run", "--launcher-wait-s", value], programs=programs(area)) == 2
    assert "--launcher-wait-s must be a finite, non-negative number of seconds." in (
        capsys.readouterr().err
    )


@pytest.mark.usefixtures("strict_post_run_claude")
def test_post_run_abandoned_without_reports(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = _write_run_manifest(area, RUN, status="abandoned")
    monkeypatch.chdir(run_dir)
    monkeypatch.setenv("FAKE_POST_RUN_REPORT", "Available evidence only")
    assert invoke(["post-run", "--agent", "fresh"], programs=programs(area), reader=no_hub()) == 0
    (launch,) = launches(area)
    prompt = launch["stdin"]
    assert "abandoned" in prompt
    assert "No closeout reports saved." in prompt
    assert "No PR/MR recorded." in prompt and "No merge SHA recorded." in prompt
    assert all(
        section not in prompt
        for section in ("## Lessons", "## Minor nits", "## Live-run validation")
    )


@pytest.mark.usefixtures("strict_post_run_claude")
@pytest.mark.parametrize("harness", ["claude-code", "codex"])
def test_post_run_deadline_stops_harness_and_saves_partial_text(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    run_dir = _write_run_manifest(area, RUN)
    monkeypatch.chdir(run_dir)
    monkeypatch.setenv("FAKE_POST_RUN_REPORT", "Partial café")
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["hang"]))
    real_wait = subprocess.Popen.wait
    pid_file = area["harness_dir"] / "pid"
    pids = area["harness_dir"] / "pids"
    descendant = area["harness_dir"] / "descendant.py"
    descendant.write_text(
        fake_harness.CHILD_PID_RECORD + "\nimport time\ntime.sleep(600)\n", encoding="utf-8"
    )
    monkeypatch.setenv("FAKE_POST_RUN_DESCENDANT", str(descendant))
    monkeypatch.setenv("FAKE_PIDS", str(pids))
    prompt_flag = "-p" if harness == "claude-code" else "-"

    def expire_after_partial(child: subprocess.Popen[Any], timeout: float | None = None) -> int:
        if timeout == LIVENESS_S and isinstance(child.args, list) and child.args[-1] == prompt_flag:
            wait_until_sync(
                lambda: (
                    pid_file.is_file()
                    and pid_file.stat().st_size
                    and len(fake_harness.live_own_pids(pids)) == 2
                ),
                "partial text is flushed and both processes are running",
            )
            raise subprocess.TimeoutExpired(child.args, timeout)
        return real_wait(child, timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", expire_after_partial)
    direct_python = getattr(sys, "_base_executable", sys.executable)
    try:
        assert (
            invoke(
                [
                    "post-run",
                    "--agent",
                    "fresh",
                    "--harness",
                    harness,
                    "--timeout-s",
                    str(LIVENESS_S),
                ],
                programs={harness: [direct_python, str(area["fake"])]},
                reader=no_hub(),
            )
            == 124
        )
        wait_until_sync(lambda: not fake_harness.live_own_pids(pids), "process tree stopped")
    finally:
        for pid in fake_harness.live_own_pids(pids):
            fake_harness.terminate_own(pid)
    (launch,) = launches(area)
    assert launch["argv"][-1] == prompt_flag
    assert not fake_harness.process_alive(int(pid_file.read_text(encoding="utf-8")))
    output = run_dir / "post-run"
    report = (output / "report.md").read_text(encoding="utf-8")
    assert report.startswith("# Incomplete post-run review")
    assert "Partial café" in report
    assert "Tool output" not in report
    assert (
        json.loads((output / "record.json").read_text(encoding="utf-8"))["outcome"] == "timed_out"
    )


def test_doctor_defaults_to_single_run_and_records_selection(
    area: dict[str, Path],
    run: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = invoke(
        ["doctor", "--hub", str(area["checkout"]), "--harness", "codex"],
        programs=programs(area),
        reader=no_hub(),
    )
    assert code == 0
    out = capsys.readouterr().out
    assert f"doctor: using run {RUN}" in out and "the only run" in out
    assert len(launches(area)) == 1
    context = json.loads((doctor_briefing(run) / "context.json").read_bytes())
    assert context["run"]["run_id"] == RUN
    assert context["run"]["selection"]["source"] == "only_run"


def test_doctor_defaults_to_single_unfinished_run_and_refuses_when_both_done(
    area: dict[str, Path],
    run: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    earlier = "20261120_11111111"
    _write_run_manifest(area, earlier, status="done")

    # RUN is active and earlier is done -> selects RUN.
    code = invoke(
        ["doctor", "--hub", str(area["checkout"]), "--harness", "codex"],
        programs=programs(area),
        reader=no_hub(),
    )
    assert code == 0
    out = capsys.readouterr().out
    assert f"doctor: using run {RUN}" in out and "unfinished" in out
    context = json.loads((doctor_briefing(run) / "context.json").read_bytes())
    assert context["run"]["selection"]["source"] == "only_unfinished"

    # Mark RUN done too -> refuses and lists both runs.
    manifest_path = run["run_dir"] / "manifest.json"
    saved = json.loads(manifest_path.read_bytes())
    saved["status"] = "done"
    manifest_path.write_text(json.dumps(saved), encoding="utf-8")

    code = invoke(
        ["doctor", "--hub", str(area["checkout"]), "--harness", "codex"],
        programs=programs(area),
        reader=no_hub(),
    )
    assert code == 2
    err = capsys.readouterr().err
    assert earlier in err and RUN in err


def test_doctor_infers_hub_and_run_from_run_directory_and_refuses_conflicts(
    area: dict[str, Path],
    run: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    other = "20261120_22222222"
    _write_run_manifest(area, other, status="active")
    workspace = run["denise"] / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.chdir(workspace)

    # No --hub or --run needed from <state>/runs/<id>/denise/workspace.
    code = invoke(["doctor", "--harness", "codex"], programs=programs(area), reader=no_hub())
    assert code == 0
    out = capsys.readouterr().out
    assert "doctor: using hub" in out and f"doctor: using run {RUN}" in out
    context = json.loads((doctor_briefing(run) / "context.json").read_bytes())
    assert context["run"]["run_id"] == RUN
    assert context["run"]["selection"]["source"] == "cwd_run_dir"
    assert context["hub"]["selection"]["source"] == "cwd_run_dir"

    # Conflicting --run is refused naming both run IDs.
    code = invoke(
        ["doctor", "--run", other, "--harness", "codex"],
        programs=programs(area),
        reader=no_hub(),
    )
    assert code == 2
    err = capsys.readouterr().err
    assert other in err and RUN in err

    # Conflicting --hub is refused naming both hubs.
    other_checkout = area["root"] / "other checkout"
    other_checkout.mkdir()
    git(other_checkout, "init", "-q")
    other_state = other_checkout / ".robomate"
    other_state.mkdir()
    (other_state / "hub.json").write_text(
        json.dumps({"hub_id": "other-hub", "name": "other", "checkout": str(other_checkout)}),
        encoding="utf-8",
    )
    code = invoke(
        ["doctor", "--hub", str(other_checkout), "--harness", "codex"],
        programs=programs(area),
        reader=no_hub(),
    )
    assert code == 2
    err = capsys.readouterr().err
    assert "other" in err and str(area["state"]) in err

    # Relocated hub state outside any git checkout resolves hub from hub.json and run from path.
    relocated_state = area["root"] / "relocated.robomate" / "relocated" / "state"
    relocated_run = relocated_state / "runs" / RUN
    relocated_ws = relocated_run / "denise" / "workspace"
    relocated_ws.mkdir(parents=True)
    relocated_hub = {
        "hub_id": "relocated-hub",
        "name": "relocated",
        "checkout": str(area["checkout"]),
        "origin": "https://github.com/example/target.git",
        "forge": "github",
        "url": "http://127.0.0.1:9",
    }
    (relocated_state / "hub.json").write_text(json.dumps(relocated_hub), encoding="utf-8")
    (relocated_run / "manifest.json").write_text(
        json.dumps({"run_id": RUN, "status": "active", "hub": relocated_hub, "agents": []}),
        encoding="utf-8",
    )
    monkeypatch.chdir(relocated_ws)
    code = invoke(["doctor", "--harness", "codex"], programs=programs(area), reader=no_hub())
    assert code == 0
    out = capsys.readouterr().out
    assert "doctor: using hub relocated" in out and f"doctor: using run {RUN}" in out


def test_doctor_settings_order_and_persisted_defaults(
    area: dict[str, Path],
    run: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    # No persisted settings and no --harness refuses naming --harness.
    assert (
        invoke(
            ["doctor", "--hub", str(area["checkout"]), "--run", RUN],
            programs=programs(area),
            reader=no_hub(),
        )
        == 2
    )
    assert "--harness" in capsys.readouterr().err
    assert launches(area) == []

    # Persist Charlie's settings (claude-code / claude-opus-5-5 / medium).
    CLI.denise.write_joined_settings(
        run["run_dir"],
        {
            "settings_from": "charlie",
            "harness": "claude-code",
            "model": "claude-opus-5-5",
            "effort": "medium",
            "status": "ready",
            "skip_reason": "",
        },
        clean_login=True,
    )

    # No flags uses persisted harness, model, effort and clean_login.
    assert (
        invoke(
            ["doctor", "--hub", str(area["checkout"])],
            programs=programs(area),
            reader=no_hub(),
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "using saved Denise settings (from charlie)" in out
    assert "harness=claude-code" in out and "model=claude-opus-5-5" in out
    first = launches(area)[-1]
    assert first["argv"][first["argv"].index("--model") + 1] == "claude-opus-5-5"
    assert first["argv"][first["argv"].index("--effort") + 1] == "medium"
    assert first["env"]["CLAUDE_CONFIG_DIR"] == str(run["denise"] / "configs" / "claude")

    # --harness codex overrides the harness and drops inherited model and effort;
    # --no-clean-login overrides persisted clean_login=true.
    assert (
        invoke(
            ["doctor", "--hub", str(area["checkout"]), "--harness", "codex", "--no-clean-login"],
            programs=programs(area),
            reader=no_hub(),
        )
        == 0
    )
    second = launches(area)[-1]
    assert "--model" not in second["argv"]
    assert not any("model_reasoning_effort=" in word for word in second["argv"])
    assert second["env"].get("CODEX_HOME") != str(run["denise"] / "configs" / "codex")

    # Persisted skip reports skip reason + remedy unless --harness overrides.
    CLI.denise.write_joined_settings(
        run["run_dir"],
        {
            "settings_from": "bob",
            "harness": "devin",
            "model": "",
            "effort": "",
            "status": "skipped",
            "skip_reason": "inherited harness devin is not yet supported for Denise",
        },
        clean_login=False,
    )
    assert (
        invoke(
            ["doctor", "--hub", str(area["checkout"])],
            programs=programs(area),
            reader=no_hub(),
        )
        == 2
    )
    err = capsys.readouterr().err
    assert "devin" in err and "--harness" in err

    # Corrupt settings.json refuses when --harness is omitted, but warns and continues
    # when --harness is given explicitly (explicit > persisted).
    (run["denise"] / "settings.json").write_text("{corrupt", encoding="utf-8")
    assert (
        invoke(
            ["doctor", "--hub", str(area["checkout"])],
            programs=programs(area),
            reader=no_hub(),
        )
        == 2
    )
    err = capsys.readouterr().err
    assert "settings.json" in err and "--harness" in err

    assert (
        invoke(
            [
                "doctor",
                "--hub",
                str(area["checkout"]),
                "--harness",
                "codex",
                "--model",
                "explicit-model",
            ],
            programs=programs(area),
            reader=no_hub(),
        )
        == 0
    )
    err = capsys.readouterr().err
    assert "warning: ignoring unreadable saved Denise settings" in err
    recovered = launches(area)[-1]
    assert recovered["argv"][recovered["argv"].index("--model") + 1] == "explicit-model"


def test_doctor_supports_only_its_ready_harnesses(
    area: dict[str, Path], run: dict[str, Path]
) -> None:
    with pytest.raises(SystemExit) as refused:
        invoke(["doctor", "--hub", str(area["checkout"]), "--run", RUN, "--harness", "devin"])
    assert refused.value.code == 2
    assert launches(area) == []


@pytest.mark.parametrize("named_host", [True, False])
def test_doctor_remote_worker_does_not_use_same_named_hub_session(
    area: dict[str, Path],
    run: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    named_host: bool,
) -> None:
    manifest_path = run["run_dir"] / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    remote_path = r"D:\worker checkout\bob"
    manifest["agents"][0].update(workspace_kind="clone", workspace_path=remote_path)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success-then-takeover-refused")
    team_log = area["sessions"] / "bob.jsonl"
    original_log = team_log.read_bytes()
    words = [
        "doctor",
        "--hub",
        str(area["checkout"]),
        "--run",
        RUN,
        "--harness",
        "codex",
    ]
    if named_host:
        words += ["--remote-worker", "bob=worker.example"]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 0
    context = json.loads((doctor_briefing(run) / "context.json").read_bytes())
    (worker,) = context["agents"]
    host = "worker.example" if named_host else "unknown worker host"
    assert worker["location"] == ("remote" if named_host else "unverified clone host")
    assert worker["workspace"] == {
        "host": host,
        "path": remote_path,
        "access": "unavailable",
    }
    assert worker["sessions"] == {
        "host": host,
        "path": None,
        "access": "unavailable",
    }
    assert "agent-launcher.py resume bob" in worker["resume_advice"]
    for flag in ("--hub-url", "--token-file", "--sessions-dir"):
        assert flag in worker["resume_advice"]
    assert remote_path not in {root["path"] for root in context["access_inventory"]["roots"]}
    assert team_log.read_bytes() == original_log


@pytest.mark.parametrize("harness", ["opencode", "antigravity"])
def test_doctor_isolates_mcp_and_identity_from_the_calling_environment(
    area: dict[str, Path], run: dict[str, Path], harness: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ambient = area["root"] / "ambient"
    ambient.mkdir()
    team_config = ambient / "opencode.json"
    team_config.write_text('{"mcp":{"robomate":{"enabled":true}}}', encoding="utf-8")
    for name, value in {
        "AGY_HOME": str(ambient),
        "OPENCODE_CONFIG": str(team_config),
        "OPENCODE_PERMISSION": '{"*":"allow"}',
        "XDG_CONFIG_HOME": str(ambient),
        "XDG_DATA_HOME": str(ambient),
        "XDG_STATE_HOME": str(ambient),
        "XDG_CACHE_HOME": str(ambient),
        "OPENCODE_CONFIG_CONTENT": team_config.read_text(encoding="utf-8"),
        "ROBOMATE_TOKEN": "ambient-token",
        "HUB_TELEMETRY_LOG": str(ambient / "telemetry.jsonl"),
        "AGENT_NAME": "bob",
        "FAKE_BRIDGE_JOIN": "success-then-takeover-refused",
    }.items():
        monkeypatch.setenv(name, value)
    words = ["doctor", "--hub", str(area["checkout"]), "--run", RUN, "--harness", harness]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 0
    (launch,) = launches(area)
    env = launch["env"]
    assert env["ROBOMATE_TOKEN"] is None and env["HUB_TELEMETRY_LOG"] is None
    assert env["AGENT_NAME"] is None and sorted(ambient.iterdir()) == [team_config]
    profile = run["denise"] / "configs" / harness
    if harness == "opencode":
        assert env["OPENCODE_CONFIG"] is None and env["OPENCODE_PERMISSION"] is None
        assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == env["OPENCODE_DISABLE_CLAUDE_CODE"] == "1"
        assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["mcp"] == {}
        for name in ("CONFIG", "DATA", "STATE", "CACHE"):
            assert env[f"XDG_{name}_HOME"] == str(profile / name.lower())
    else:
        assert env["HOME"] == env["USERPROFILE"] == env["AGY_HOME"] == str(profile)
        assert launch["agy_files"][".gemini/config/mcp_config.json"] == {"mcpServers": {}}
        preferences = launch["agy_files"][".gemini/antigravity-cli/settings.json"]
        assert preferences["permissions"] == {"deny": ["mcp(*)"]}
        assert preferences["toolPermission"] == "request-review"
        assert preferences["allowNonWorkspaceAccess"] is False
        assert preferences["enableTerminalSandbox"] is True


def test_doctor_refuses_effective_opencode_mcp(
    area: dict[str, Path],
    run: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FAKE_OPENCODE_CONFIG", '{"mcp":{"ambient":{"command":["secret-value"]}}}')
    words = ["doctor", "--hub", str(area["checkout"]), "--run", RUN, "--harness", "opencode"]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 2
    assert not launches(area)
    error = capsys.readouterr().err
    assert "effective config has enabled or unknown MCP entries" in error
    assert "secret-value" not in error


@pytest.mark.parametrize(
    ("case", "remedy"),
    [
        ("wrong-hub", "select the owning checkout with --hub or restore the matching manifest"),
        ("missing-target", "pass the actual checkout root"),
        ("missing-harness", "install claude-code or put it on PATH"),
        ("unattended", "doctor does not accept --harness-args"),
        ("unknown-selector", "Select a local hub with --hub <checkout>"),
    ],
)
def test_doctor_refuses_invalid_startup_with_an_offline_remedy(
    area: dict[str, Path],
    run: dict[str, Path],
    case: str,
    remedy: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def no_live_listing(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("doctor consulted the live hub registry")

    monkeypatch.setattr(registry, "live_entries", no_live_listing)
    monkeypatch.setattr(registry, "hub_entries", lambda *_: [])
    commands = programs(area)
    selector = str(area["checkout"]) if case != "unknown-selector" else "unknown-hub"
    words = ["doctor", "--hub", selector, "--run", RUN, "--harness", "claude"]
    if case == "wrong-hub":
        manifest = run["run_dir"] / "manifest.json"
        saved = json.loads(manifest.read_bytes())
        saved["hub"]["hub_id"] = "a-different-hub"
        manifest.write_text(json.dumps(saved), encoding="utf-8")
    elif case == "missing-target":
        words += ["--target", str(area["root"] / "missing")]
    elif case == "missing-harness":
        commands["claude-code"] = [str(area["root"] / "missing-binary")]
    elif case == "unattended":
        words += ["--harness-args", "--dangerously-skip-permissions"]
    assert invoke(words, programs=commands, reader=no_hub()) == 2
    assert remedy in capsys.readouterr().err
    assert launches(area) == []
    assert not run["denise"].exists()


@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize("clean_login", [False, True])
@pytest.mark.parametrize("ambient", [False, True])
def test_doctor_login_and_no_inherited_hub_selection(
    area: dict[str, Path],
    run: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    clean_login: bool,
    ambient: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name, value in {
        "ROBOMATE_HUB_URL": "http://another-hub:1",
        "ROBOMATE_TOKEN": "ambient-token",
        "ROBOMATE_TOKEN_FILE": str(area["root"] / "ambient token"),
        "ROBOMATE_HUB_ID": "ambient-hub",
        "AGENT_NAME": "bob",
        "AGENT_RUNTIME": "codex",
        "HUB_HARNESS": "codex",
        "HUB_TELEMETRY_LOG": str(area["root"] / "team telemetry.jsonl"),
        "CODEX_HOME": str(area["root"] / "team codex home"),
        "CLAUDE_CONFIG_DIR": str(area["root"] / "team claude config"),
    }.items():
        monkeypatch.setenv(name, value)

    if not ambient:
        for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("FAKE_MCP_SERVERS", json.dumps([{"name": "robomate", "enabled": True}]))
    words = ["doctor", "--hub", str(area["checkout"]), "--run", RUN, "--harness", harness]
    if clean_login:
        words += ["--clean-login"]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 0

    (launch,) = launches(area)
    env = launch["env"]
    assert env["PWD"] == str(Path(launch["cwd"]).resolve())
    assert env["VIRTUAL_ENV"] is None
    assert env["ROBOMATE_HUB_URL"] is None and env["ROBOMATE_TOKEN"] is None
    for name in (
        "ROBOMATE_TOKEN_FILE",
        "ROBOMATE_HUB_ID",
        "AGENT_NAME",
        "AGENT_RUNTIME",
        "HUB_HARNESS",
        "HUB_TELEMETRY_LOG",
    ):
        assert env[name] is None
    profile = run["denise"] / "configs" / ("codex" if harness == "codex" else "claude")
    variable = "CODEX_HOME" if harness == "codex" else "CLAUDE_CONFIG_DIR"
    context = json.loads((doctor_briefing(run) / "context.json").read_text(encoding="utf-8"))
    if clean_login:
        assert env[variable] == str(profile) and profile.is_dir()
        assert context["doctor"]["profile"] == str(profile)
        if harness == "codex":
            config = (profile / "config.toml").read_text(encoding="utf-8")
            assert "[mcp_servers" not in config and "approval" not in config.split("#")[0]
        else:
            assert "/login" in capsys.readouterr().out
    else:
        assert "profile" not in context["doctor"]
        assert not profile.exists()
    for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        if clean_login and key == variable:
            continue
        expected = (
            str(area["root"] / ("team codex home" if key == "CODEX_HOME" else "team claude config"))
            if ambient
            else None
        )
        assert env[key] == expected
    argv = launch["argv"]
    if harness == "codex":
        assert "mcp_servers.robomate.enabled=false" in argv
        assert "approval_policy=on-request" in argv and "sandbox_mode=workspace-write" in argv
    else:
        assert "--strict-mcp-config" in argv and "--mcp-config" not in argv
        assert argv[argv.index("--permission-mode") + 1] == "default"


@pytest.mark.parametrize(
    "failure", ["enabled", "bad-json", "bad-shape", "exit", "timeout", "type", "index", "decode"]
)
def test_doctor_refuses_unverified_codex_mcp(
    area: dict[str, Path],
    run: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls = []
    real_run = subprocess.run

    def listing(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "mcp" not in argv:
            return real_run(argv, **kwargs)
        calls.append(argv)
        if failure == "exit":
            raise subprocess.CalledProcessError(1, argv, stderr="x" * 300 + "\nsecret transport")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 30)
        if failure == "type":
            raise TypeError("invalid output")
        if failure == "index":
            raise IndexError("invalid output")
        if failure == "decode":
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")
        body = json.dumps([{"name": "robomate", "enabled": True}])
        if len(calls) > 1:
            body = {"bad-json": "secret transport", "bad-shape": "{}"}.get(failure, body)
        return subprocess.CompletedProcess(argv, 0, stdout=body)

    monkeypatch.setattr(CLI.subprocess, "run", listing)
    words = ["doctor", "--hub", str(area["checkout"]), "--run", RUN, "--harness", "codex"]
    assert (
        invoke(
            words,
            programs=programs(area),
            reader=no_hub(),
        )
        == 2
    )
    assert launches(area) == []
    error = capsys.readouterr().err
    assert "--clean-login" in error
    if failure == "exit":
        assert "exit 1" in error and r"\nsecret transport" in error
        assert "x" * 200 not in error
    else:
        assert "secret transport" not in error
    failure_types = {
        "timeout": "TimeoutExpired",
        "type": "TypeError",
        "index": "IndexError",
        "decode": "UnicodeDecodeError",
        "bad-json": "JSONDecodeError",
        "bad-shape": "ValueError",
    }
    if failure in failure_types:
        assert failure_types[failure] in error
    if failure != "enabled":
        assert "configuration probe failed" in error and "configuration and version" in error


def test_doctor_codex_reads_utf8_from_real_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = tmp_path / "fake_codex.py"
    child.write_text(
        "import sys\n"
        'sys.stdout.buffer.write(b\'[{"name":"quote\\xe2\\x80\\x9d","enabled":false}]\')\n',
        encoding="utf-8",
    )
    # Model a Windows cp1252 parent even when this test runs on a UTF-8 host.
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: "cp1252")
    flags = CLI.doctor_codex_mcp_flags(
        [sys.executable, str(child)], environment=dict(os.environ), cwd=str(tmp_path)
    )
    assert flags == ["-c", 'mcp_servers={"quote”"={enabled=false}}']


def test_doctor_codex_disables_special_names_with_same_launch_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    entries = [{"name": name, "enabled": True} for name in ("robomate", "with.dot")]

    def listing(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps(
                entries if len(calls) == 1 else [entry | {"enabled": False} for entry in entries]
            ),
        )

    monkeypatch.setattr(CLI.subprocess, "run", listing)
    argv = ["codex", "-C", "/work", "-c", "approval_policy=on-request"]
    env = {"CODEX_HOME": "/operator"}
    flags = CLI.doctor_codex_mcp_flags(argv, environment=env, cwd="/work")
    assert flags == [
        "-c",
        'mcp_servers={"robomate"={enabled=false},"with.dot"={enabled=false}}',
    ]
    assert calls[0][0] == [*argv, "mcp", "list", "--json"]
    assert calls[1][0] == [*argv, *flags, "mcp", "list", "--json"]
    assert all(kwargs["env"] == env and kwargs["cwd"] == "/work" for _, kwargs in calls)


# -- a broken fake child (#464) --------------------------------------------------------


# An immediately failing child that records its pid (so cleanup is checkable)
# and prints a diagnostic, but dies before writing its launch marker.
IMMEDIATE_FAIL_CHILD = (
    """\
import os, sys
"""
    + fake_harness.CHILD_PID_RECORD
    + """\
print("fake child failed before its launch marker", file=sys.stderr, flush=True)
sys.exit(7)
"""
)

# The real incident (#464): a malformed script (nested Python/heredoc escaping).
# Python cannot even compile it, so no child code runs, no marker is written and
# the interpreter's SyntaxError is the diagnostic evidence.
SYNTAX_ERROR_CHILD = """\
def broken(:
    pass
"""

BROKEN_FAKE_CHILDREN = {
    "immediate-fail": (IMMEDIATE_FAIL_CHILD, "fake child failed before its launch marker"),
    "syntax-error": (SYNTAX_ERROR_CHILD, "SyntaxError"),
}


@pytest.mark.parametrize("case", list(BROKEN_FAKE_CHILDREN))
def test_broken_fake_child_fails_with_finite_attempts_and_diagnostics(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    fake_supervision: Any,
    capfd: pytest.CaptureFixture[str],
    case: str,
) -> None:
    """#464: a child that dies before its marker fails clearly, and never loops."""
    child, evidence = BROKEN_FAKE_CHILDREN[case]
    area["fake"].write_text(child, encoding="utf-8")
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0"]))
    # The hub reports the join the child's bridge made before it died; a later
    # phase stays active/busy however many attempts happen, so only the finite
    # resume count can end the supervision. The #1043 fast-exit cap is disabled
    # here: this deliberately fast-failing child would otherwise stop it first.
    active = {"workflow": workflow(), "agents": [agent_row()]}
    joined: dict[str, Any] = {"workflow": workflow(), "agents": [agent_row()]}
    joined["agents"][0]["activity"] = {"instance": "instance-1"}
    hub = FakeHub(after_attempts(area, active, joined))

    code = invoke(
        start_words(area, "bob", "implementer", "claude-code", "--max-fast-exits", "0"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )
    output = capfd.readouterr().out
    sessions = (area["sessions"] / "bob.jsonl",)

    # One start plus the bounded resumes, then EXIT_RESUMES_SPENT: counted as a
    # finite attempt count, never asserted as a short wall-clock duration.
    assert code == LAUNCHER.EXIT_RESUMES_SPENT
    assert attempts(*sessions) == SUPERVISED_MAX_RESUMES + 1
    assert launches(area) == []
    codes = exit_codes(*sessions)
    assert len(codes) == SUPERVISED_MAX_RESUMES + 1 and all(code != 0 for code in codes)

    # The failure is clear and preserves the child's exit code and output.
    with pytest.raises(AssertionError) as raised:
        fake_supervision.check(
            expect=1, markers=len(launches(area)), sessions=sessions, output=output
        )
    message = str(raised.value)
    assert "before writing its launch marker" in message
    assert evidence in message

    # Cleanup leaves only this test's own children, all of them gone.
    assert live_own_pids(fake_supervision.pids) == []


def test_a_resume_stop_names_the_full_runnable_ask_command(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    fake_supervision: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#491: the hint after a resume names the hub and runs from any directory."""

    area["fake"].write_text(IMMEDIATE_FAIL_CHILD, encoding="utf-8")
    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00002"
    now = datetime.now(UTC)
    saved_log(area, conversation, now - timedelta(minutes=10), now - timedelta(minutes=1))
    live = workflow(created=(now - timedelta(minutes=5)).isoformat())
    active = {"workflow": live, "agents": [agent_row()]}
    joined: dict[str, Any] = {"workflow": live, "agents": [agent_row()]}
    joined["agents"][0]["activity"] = {"instance": "instance-1"}
    hub = snapshotting(FakeHub(after_attempts(area, active, joined, events=("manual_resume",))))

    # --max-fast-exits 0: the #1043 cap would stop this deliberately
    # fast-failing child before the bounded resume count the hint follows.
    code = invoke(
        [
            "resume",
            "bob",
            "--hub",
            str(area["checkout"]),
            "--resume-delay-s",
            "0",
            "--max-fast-exits",
            "0",
        ],
        programs=programs(area),
        reader=hub,
    )

    assert code == LAUNCHER.EXIT_RESUMES_SPENT
    script = ROOT / "scripts/agent-launcher.py"
    if os.name == "nt":
        expected = (
            f"& 'uv' 'run' '--locked' '--project' '{ROOT}' 'python' '{script}' "
            f"'ask' 'bob' '--hub' '{area['checkout']}'"
        )
    else:
        expected = (
            f"uv run --locked --project {ROOT} python {script} ask bob --hub '{area['checkout']}'"
        )
    err = capsys.readouterr().err
    assert f"To only ask bob questions: {expected}" in err
    assert "To only ask bob questions: agent-launcher.py ask bob" not in err


# A child that hangs on every attempt and never writes its launch marker. The
# watchdog must keep sweeping across automatic resumes, not fire once (#464
# r1-1); otherwise the resumed child hangs with no watchdog left.
HANG_FAKE_CHILD = (
    """\
import os, sys, time
"""
    + fake_harness.CHILD_PID_RECORD
    + """\
print("fake child hanging before its launch marker", file=sys.stderr, flush=True)
time.sleep(10**6)
"""
)


def test_hung_child_on_every_attempt_is_bounded_and_cleaned_up(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    fake_supervision: Any,
) -> None:
    """#464 r1-1: the LIVENESS_S watchdog keeps sweeping across resumes."""
    # Shorten this instance's hang bound so the test is fast; the sweep reads
    # liveness_s fresh each poll, so the change takes effect mid-run.
    fake_supervision.liveness_s = 0.3
    area["fake"].write_text(HANG_FAKE_CHILD, encoding="utf-8")
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0"]))
    # The hub reports the join the child's bridge made before it hung; the
    # later phase stays active/busy, so only the finite resume count ends it.
    # The #1043 fast-exit cap is disabled for the same reason as in the
    # broken-child test above.
    active = {"workflow": workflow(), "agents": [agent_row()]}
    joined: dict[str, Any] = {"workflow": workflow(), "agents": [agent_row()]}
    joined["agents"][0]["activity"] = {"instance": "instance-1"}
    hub = FakeHub(after_attempts(area, active, joined))

    code = invoke(
        start_words(area, "bob", "implementer", "claude-code", "--max-fast-exits", "0"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )
    sessions = (area["sessions"] / "bob.jsonl",)

    # Termination by the finite resume count, with no external timeout: every
    # hung child (including the resumed ones) was swept by the watchdog. Count
    # attempts and exit codes, never assert a short wall-clock duration.
    assert code == LAUNCHER.EXIT_RESUMES_SPENT
    assert attempts(*sessions) == SUPERVISED_MAX_RESUMES + 1
    assert launches(area) == []
    codes = exit_codes(*sessions)
    assert len(codes) == SUPERVISED_MAX_RESUMES + 1 and all(code != 0 for code in codes)

    # Cleanup swept only this test's own children; none remain alive.
    assert live_own_pids(fake_supervision.pids) == []


# -- stop by hand (#534) -----------------------------------------------------------

# A real launcher process, with the production signal handling and supervision,
# whose hub reader is scripted in-process so no HTTP is needed. The subprocess
# is the launcher PID that `stop` finds in the lock and the launch rows.
BACKGROUND_LAUNCHER = """\
import importlib.util
import json
import os
import sys

spec = importlib.util.spec_from_file_location("launcher_cli", sys.argv[1])
cli = importlib.util.module_from_spec(spec)
sys.modules["launcher_cli"] = cli
spec.loader.exec_module(cli)
config = json.loads(sys.argv[2])
if config["terminal"]:
    import fcntl
    import termios

    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


class Reader:
    def read(self):
        return (
            config["hub_id"],
            {
                "id": config["workflow_id"],
                "status": "active",
                "run_id": config["run_id"],
            },
        )


cli.sandbox_preflight = lambda *args, **kwargs: None
cli.check_mcp_entry = lambda harness, mode=None: None
if config["legacy_windows"]:
    # Model an orphan from before the launcher put Windows harnesses in jobs.
    import subprocess
    cli.common.start_harness = lambda argv, **kw: (subprocess.Popen(argv, **kw), None)
if interrupt_path := config["interrupt_path"]:
    import _thread
    import threading
    from pathlib import Path

    sys.path.insert(0, str(Path(sys.argv[1]).resolve().parents[1] / "tests"))
    from timing import wait_until_sync

    def interrupt():
        wait_until_sync(Path(interrupt_path).exists, "the test triggers KeyboardInterrupt")
        _thread.interrupt_main()

    threading.Thread(target=interrupt, daemon=True).start()
programs = dict.fromkeys(cli.PROGRAMS, config["command"])
raise SystemExit(cli.main(config["words"], programs=programs, reader=Reader()))
"""


def fake_command(area: dict[str, Path], *, cmd_shim: bool) -> list[str]:
    python = getattr(sys, "_base_executable", sys.executable) if os.name == "nt" else sys.executable
    if os.name == "nt" and cmd_shim:
        command = area["root"] / "fake-harness.cmd"
        command.write_text(f'@"{python}" "{area["fake"]}"\n', encoding="utf-8")
        return [str(command)]
    return [python, str(area["fake"])]


def spawn_background_launcher(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    *,
    legacy_windows: bool = False,
    cmd_shim: bool = False,
    interrupt_path: Path | None = None,
    terminal: int | None = None,
    command: list[str] | None = None,
) -> subprocess.Popen[str]:
    """Run the real launcher in a subprocess, hanging its fake harness (#534)."""

    monkeypatch.setenv("FAKE_PLAN", json.dumps(["hang"]))
    helper = area["root"] / "background launcher.py"
    helper.write_text(BACKGROUND_LAUNCHER, encoding="utf-8")
    config = {
        "command": command if command is not None else fake_command(area, cmd_shim=cmd_shim),
        "legacy_windows": os.name == "nt" and legacy_windows,
        "interrupt_path": str(interrupt_path) if interrupt_path is not None else None,
        "terminal": terminal is not None,
        "hub_id": HUB,
        "workflow_id": WORKFLOW,
        "run_id": RUN,
        "words": [
            "start",
            "bob",
            "--role",
            "implementer",
            "--harness",
            "claude-code",
            "--hub",
            str(area["checkout"]),
            "--workdir",
            str(area["worktree"]),
            "--max-resumes",
            "0",
            "--resume-delay-s",
            "0",
            "--read-retry-delay-s",
            "0",
            *(["--interactive"] if terminal is not None else []),
        ],
    }
    with (area["root"] / "background-launcher.log").open("wb") as output:
        return subprocess.Popen(
            [
                sys.executable,
                str(helper),
                str(ROOT / "scripts/agent-launcher.py"),
                json.dumps(config),
            ],
            cwd=area["root"],
            env=os.environ | {"PYTHONIOENCODING": "utf-8"},
            stdin=terminal,
            stdout=output if terminal is None else terminal,
            stderr=subprocess.PIPE,
            start_new_session=terminal is not None,
            text=True,
            encoding="utf-8",
        )


def kill_background_launcher(process: subprocess.Popen[str], launch: dict[str, Any]) -> None:
    # The venv trampoline's handle is not the Windows launcher's own PID.
    if os.name == "nt":
        os.kill(launch["launcher_pid"], signal.SIGTERM)
    else:
        process.kill()
    process.wait(timeout=LIVENESS_S)


def wait_for_launch(area: dict[str, Path]) -> dict[str, Any]:
    """The recorded start row, once the background launcher has written it."""

    def started() -> dict[str, Any] | None:
        path = area["sessions"] / "bob.jsonl"
        try:
            values = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        except (OSError, ValueError):
            return None
        return values[0] if values and values[0].get("event") == "start" else None

    row = wait_until_sync(started, "the background launcher records its start")
    assert row is not None
    return row


def stop_words(area: dict[str, Path]) -> list[str]:
    return ["stop", "bob", "--hub", str(area["checkout"])]


@pytest.mark.parametrize("legacy", [False, True])
def test_stop_reports_an_empty_orphan_group(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    legacy: bool,
) -> None:
    if sys.platform != "linux":
        pytest.skip("Linux orphan and zombie liveness")
    process = spawn_background_launcher(area, monkeypatch)
    try:
        start = wait_for_launch(area)
        pid = start["pid"]
        assert start["pgid"] == pid
        wait_until_sync(lambda: (area["harness_dir"] / "pid").exists(), "the fake harness starts")
        kill_background_launcher(process, start)
        if legacy:
            del start["group_marker"], start["process_start"]
            journal = area["sessions"] / "bob.jsonl"
            journal.write_text(json.dumps(start) + "\n", encoding="utf-8")
        os.kill(pid, signal.SIGKILL)
        wait_until_sync(lambda: not RECOVERY.process_alive(pid), "the lone group member exits")

        assert CLI.main(stop_words(area), programs=programs(area)) == 0
        report = capsys.readouterr().err
        assert "Nothing is running" in report and "--confirm-stopped" in report
        assert [row["event"] for row in rows(area)] == ["start"]
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=LIVENESS_S)


@pytest.mark.parametrize(
    "scenario", ["leader-gone", "leader-vanishes", "stale-group", "changed-start", "null-start"]
)
def test_stop_checks_recorded_group_ownership(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    fake_supervision: Any,
    scenario: str,
) -> None:
    if sys.platform != "linux":
        pytest.skip("group evidence uses Linux procfs")
    fake_supervision.liveness_s = 3 * LIVENESS_S
    descendant = area["root"] / "descendant.py"
    descendant.write_text(
        fake_harness.CHILD_PID_RECORD + "\nimport time\ntime.sleep(600)\n", encoding="utf-8"
    )
    monkeypatch.setenv("FAKE_POST_RUN_DESCENDANT", str(descendant))
    process = spawn_background_launcher(area, monkeypatch)
    try:
        start = wait_for_launch(area)
        leader = start["pid"]
        pids = wait_until_sync(
            lambda: pids if len(pids := live_own_pids(fake_supervision.pids)) == 2 else None,
            "both fake processes run before the launcher is killed",
        )
        assert pids is not None
        (member,) = [pid for pid in pids if pid != leader]
        kill_background_launcher(process, start)

        def kill_leader() -> None:
            os.kill(leader, signal.SIGKILL)
            wait_until_sync(lambda: not RECOVERY.process_alive(leader), "the group leader exits")
            assert RECOVERY.process_alive(member)

        if scenario == "leader-vanishes":
            collect: Callable[[int], dict[int, str]] = LAUNCHER.collect_descendants

            def collect_then_kill(pid: int) -> dict[int, str]:
                descendants = collect(pid)
                kill_leader()
                return descendants

            monkeypatch.setattr(LAUNCHER, "collect_descendants", collect_then_kill)
        elif scenario in ("leader-gone", "stale-group"):
            kill_leader()

        if scenario == "stale-group":
            # Model reuse with a real leaderless group under the recorded
            # number whose member carries a different launch marker.
            journal = area["sessions"] / "bob.jsonl"
            journal.write_text(
                json.dumps(start | {"group_marker": "0" * 32}) + "\n", encoding="utf-8"
            )
            assert (
                CLI.main(stop_words(area), programs=programs(area)) == LAUNCHER.EXIT_CANNOT_RESUME
            )
            assert RECOVERY.process_alive(member)
            assert [row["event"] for row in rows(area)] == ["start"]
        elif scenario in ("changed-start", "null-start"):
            # Keep the actual leader and its recorded process name. Only
            # the recorded start identity differs from the running process.
            journal = area["sessions"] / "bob.jsonl"
            expected = "another-start" if scenario == "changed-start" else None
            journal.write_text(
                json.dumps(start | {"process_start": expected}) + "\n", encoding="utf-8"
            )
            assert (
                CLI.main(stop_words(area), programs=programs(area)) == LAUNCHER.EXIT_CANNOT_RESUME
            )
            assert RECOVERY.process_alive(leader) and RECOVERY.process_alive(member)
            assert [row["event"] for row in rows(area)] == ["start"]
        else:
            assert CLI.main(stop_words(area), programs=programs(area)) == 0
            (exit_row,) = [row for row in rows(area) if row["event"] == "exit"]
            assert exit_row["pgid"] == start["pgid"] == leader
            assert exit_row["stopped_by"] == "agent-launcher stop"
            assert not RECOVERY.process_alive(member)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=LIVENESS_S)


def test_interactive_pty_reports_exec_failure_without_a_launch_row(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "linux":
        pytest.skip("Linux controlling PTY probe")
    import pty
    import termios

    master, slave = pty.openpty()
    process = None
    try:
        terminal_settings = termios.tcgetattr(slave)
        missing = area["root"] / "missing-harness"
        process = spawn_background_launcher(
            area, monkeypatch, terminal=slave, command=[str(missing)]
        )
        _, error = process.communicate(timeout=LIVENESS_S)
        assert process.returncode == LAUNCHER.EXIT_CANNOT_RESUME
        assert "Could not start the harness" in error and str(missing) in error
        assert not (area["sessions"] / "bob.jsonl").exists()
        assert termios.tcgetattr(slave) == terminal_settings
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=LIVENESS_S)
        os.close(slave)
        os.close(master)


@pytest.mark.parametrize("stop_attached", [False, True])
def test_interactive_launcher_keeps_the_terminal_and_cleans_its_group(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    fake_supervision: Any,
    stop_attached: bool,
) -> None:
    if sys.platform != "linux":
        pytest.skip("Linux controlling PTY probe")
    import pty
    import termios

    fake_supervision.liveness_s = 3 * LIVENESS_S
    descendant = area["root"] / "descendant.py"
    descendant.write_text(
        "import signal, time\nsignal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        + fake_harness.CHILD_PID_RECORD
        + "\ntime.sleep(600)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FAKE_POST_RUN_DESCENDANT", str(descendant))
    input_record = area["root"] / "terminal.json"
    monkeypatch.setenv("FAKE_TERMINAL_RESULT", str(input_record))
    master, slave = pty.openpty()
    process = None
    try:
        os.set_blocking(master, False)
        terminal_settings = termios.tcgetattr(slave)
        process = spawn_background_launcher(area, monkeypatch, terminal=slave)
        start = wait_for_launch(area)
        assert os.tcgetpgrp(master) == start["launcher_pid"]
        os.write(master, b"operator input\n")
        input_data = wait_until_sync(
            lambda: (
                input_record.read_text(encoding="utf-8") or None if input_record.exists() else None
            ),
            "the harness reads from its controlling terminal",
        )
        assert input_data is not None
        assert json.loads(input_data) == {
            "line": "operator input",
            "foreground": start["pid"],
            "group": start["pid"],
        }
        output = bytearray()

        def relayed_output() -> bool:
            with suppress(BlockingIOError):
                output.extend(os.read(master, 4096))
            return b"received operator input" in output

        assert wait_until_sync(relayed_output, "the harness output reaches the operator terminal")
        assert os.tcgetpgrp(master) == start["launcher_pid"]
        assert launches(area)[0]["env"]["HUB_HARNESS_MODE"] == "interactive"
        assert wait_until_sync(
            lambda: len(live_own_pids(fake_supervision.pids)) == 2,
            "the harness and its SIGHUP-ignoring descendant both run",
        )
        if stop_attached:
            assert CLI.main(stop_words(area), programs=programs(area)) == 0
            assert process.wait(timeout=LIVENESS_S) == LAUNCHER.EXIT_INTERRUPTED
        else:
            os.kill(start["pid"], signal.SIGTERM)
            assert process.wait(timeout=LIVENESS_S) == 256 - signal.SIGTERM
        assert termios.tcgetattr(slave) == terminal_settings
        assert wait_until_sync(
            lambda: not live_own_pids(fake_supervision.pids), "no interactive child survives"
        )
        (exit_row,) = [row for row in rows(area) if row["event"] == "exit"]
        assert exit_row["pgid"] == start["pgid"] == start["pid"]
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=LIVENESS_S)
        os.close(slave)
        os.close(master)


@pytest.mark.parametrize(
    "how",
    ["interrupt", "orphan", "legacy-windows-orphan"]
    if os.name == "nt"
    else ["interrupt", "orphan"],
)
def test_stopping_harness_cleans_up_its_descendants(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    fake_supervision: Any,
    how: str,
) -> None:
    """Exercise job and group ownership, and the Windows orphan fallback through a .cmd shim."""
    # Let this test's liveness assertion see a leak before the fixture sweeps it.
    fake_supervision.liveness_s = 3 * LIVENESS_S
    descendant = area["root"] / "descendant.py"
    descendant.write_text(
        "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        + fake_harness.CHILD_PID_RECORD
        + "\ntime.sleep(600)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FAKE_POST_RUN_DESCENDANT", str(descendant))
    interrupt_path = area["root"] / "interrupt" if os.name == "nt" and how == "interrupt" else None
    process = spawn_background_launcher(
        area,
        monkeypatch,
        cmd_shim=True,
        legacy_windows=how == "legacy-windows-orphan",
        interrupt_path=interrupt_path,
    )
    start = None
    verified = False
    try:
        start = wait_for_launch(area)
        assert wait_until_sync(
            lambda: len(live_own_pids(fake_supervision.pids)) == 2,
            "the fake harness and its signal-ignoring descendant both run",
        )
        if how == "interrupt":
            if interrupt_path is not None:
                interrupt_path.touch()
            else:
                os.kill(start["launcher_pid"], signal.SIGINT)
            assert process.wait(timeout=LIVENESS_S) == LAUNCHER.EXIT_INTERRUPTED
        else:
            kill_background_launcher(process, start)
            if os.name != "nt" or how == "legacy-windows-orphan":
                assert len(live_own_pids(fake_supervision.pids)) == 2
            assert CLI.main(stop_words(area), programs=programs(area)) == 0

        assert wait_until_sync(
            lambda: not live_own_pids(fake_supervision.pids),
            f"no fake process survives {how}",
        )
        verified = True
    finally:
        if process.poll() is None:
            if start is not None:
                kill_background_launcher(process, start)
            else:
                process.kill()
                process.wait(timeout=LIVENESS_S)
        if not verified:
            print(
                (area["root"] / "background-launcher.log").read_text(
                    encoding="utf-8", errors="replace"
                )
            )
            if process.stderr is not None:
                print(process.stderr.read())

    assert start is not None
    (exit_row,) = [row for row in rows(area) if row["event"] == "exit"]
    if os.name != "nt":
        assert exit_row["pgid"] == start["pgid"] == start["pid"]
    elif how == "legacy-windows-orphan":
        assert exit_row["tree_root_pid"] == start["pid"]
    else:
        assert exit_row["job"] == start["job"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX setsid process-group escape (#879)")
@pytest.mark.parametrize("how", ["attached", "orphan", "interrupt"])
def test_stop_terminates_setsid_descendant_writing_to_file(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    fake_supervision: Any,
    how: str,
) -> None:
    """#879: a setsid child writing to a file stops growing and exits after stop."""
    # Let this test's liveness assertion see a leak before the fixture sweeps it.
    fake_supervision.liveness_s = 3 * LIVENESS_S
    heartbeat = area["root"] / "heartbeat.log"
    meta = area["root"] / "setsid-meta.json"
    descendant = area["root"] / "setsid_writer.py"
    descendant.write_text(
        "import json, os, pathlib, signal, time\n"
        "os.setsid()\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        + fake_harness.CHILD_PID_RECORD
        + f"\npathlib.Path({str(meta)!r}).write_text("
        "json.dumps({'pid': os.getpid(), 'pgid': os.getpgrp(), 'sid': os.getsid(0)}), "
        "encoding='utf-8')\n"
        f"heartbeat = pathlib.Path({str(heartbeat)!r})\n"
        "while True:\n"
        "    with heartbeat.open('a', encoding='utf-8') as stream:\n"
        "        stream.write('tick\\n')\n"
        "        stream.flush()\n"
        "    time.sleep(0.02)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FAKE_POST_RUN_DESCENDANT", str(descendant))
    process = spawn_background_launcher(area, monkeypatch)
    start = None
    verified = False
    try:
        start = wait_for_launch(area)
        assert wait_until_sync(
            lambda: (
                len(live_own_pids(fake_supervision.pids)) == 2
                and meta.is_file()
                and meta.stat().st_size > 0
                and heartbeat.is_file()
                and len(heartbeat.read_text(encoding="utf-8").splitlines()) >= 2
            ),
            "the fake harness and its setsid heartbeat child both run",
        )
        child_info = json.loads(meta.read_text(encoding="utf-8"))
        child_pid = int(child_info["pid"])
        assert child_info["pgid"] != start["pgid"]
        assert child_info["sid"] != start["pgid"]

        if how == "attached":
            assert CLI.main(stop_words(area), programs=programs(area)) == 0
            assert process.wait(timeout=LIVENESS_S) == LAUNCHER.EXIT_INTERRUPTED
        elif how == "interrupt":
            os.kill(start["launcher_pid"], signal.SIGINT)
            assert process.wait(timeout=LIVENESS_S) == LAUNCHER.EXIT_INTERRUPTED
        else:
            kill_background_launcher(process, start)
            assert len(live_own_pids(fake_supervision.pids)) == 2
            assert CLI.main(stop_words(area), programs=programs(area)) == 0

        size_after_stop = heartbeat.stat().st_size
        assert wait_until_sync(
            lambda: (
                not RECOVERY.process_alive(child_pid) and not live_own_pids(fake_supervision.pids)
            ),
            f"setsid child is gone after {how}",
        )
        assert heartbeat.stat().st_size == size_after_stop
        verified = True
    finally:
        if process.poll() is None:
            if start is not None:
                kill_background_launcher(process, start)
            else:
                process.kill()
                process.wait(timeout=LIVENESS_S)
        if not verified:
            print(
                (area["root"] / "background-launcher.log").read_text(
                    encoding="utf-8", errors="replace"
                )
            )
            if process.stderr is not None:
                print(process.stderr.read())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux child subreaper (#938)")
def test_harness_subreaper_leaves_existing_child_to_its_owner(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    ) as unrelated:
        try:
            with LAUNCHER.harness_subreaper() as active:
                assert active is False
            assert "already has children" in capsys.readouterr().err
            assert unrelated.poll() is None
        finally:
            if unrelated.poll() is None:
                unrelated.kill()
                unrelated.wait(timeout=LIVENESS_S)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux child subreaper (#938)")
def test_finish_adopted_children_fails_when_a_child_outlasts_cleanup_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter((0.0, LAUNCHER.CHILD_KILL_AFTER_S))
    monkeypatch.setattr(
        LAUNCHER.time, "monotonic", lambda: next(clock, LAUNCHER.CHILD_KILL_AFTER_S)
    )
    monkeypatch.setattr(LAUNCHER.os, "waitpid", lambda *_args: (0, 0))
    with pytest.raises(OSError, match="timed out cleaning up adopted harness descendants"):
        LAUNCHER.finish_adopted_children()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux child subreaper (#938)")
@pytest.mark.parametrize("exit_code", [0, -signal.SIGTERM], ids=["clean-exit", "crash"])
def test_harness_self_exit_reaps_setsid_descendants(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    fake_supervision: Any,
    exit_code: int,
) -> None:
    allow_exit = area["root"] / "allow-exit"
    harness = area["root"] / "self-exiting-harness.py"
    harness.write_text(
        "import os, signal, subprocess, sys\n"
        "from pathlib import Path\n"
        "mode = sys.argv[1]\n"
        "if mode != 'harness':\n"
        "    os.setsid()\n"
        "    assert os.getsid(0) == os.getpid()\n" + fake_harness.CHILD_PID_RECORD + "\n"
        "if mode != 'leaf':\n"
        "    next_mode = 'branch' if mode == 'harness' else 'leaf'\n"
        "    subprocess.Popen([sys.executable, __file__, next_mode], "
        "env={k: v for k, v in os.environ.items() if k != 'ROBOMATE_HARNESS_GROUP'})\n"
        "if mode != 'harness':\n"
        "    while True:\n"
        "        signal.pause()\n"
        f"sys.path.insert(0, {str(ROOT / 'tests')!r})\n"
        "from timing import wait_until_sync\n"
        f"wait_until_sync(Path({str(allow_exit)!r}).exists, 'the test allows harness exit')\n"
        f"if {exit_code} < 0:\n"
        f"    os.kill(os.getpid(), {-exit_code})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    with spawn_background_launcher(
        area, monkeypatch, command=[sys.executable, str(harness), "harness"]
    ) as process:
        try:
            start = wait_for_launch(area)

            descendants = wait_until_sync(
                lambda: (
                    pids
                    if len(pids := set(live_own_pids(fake_supervision.pids)) - {start["pid"]}) == 2
                    else None
                ),
                "both descendants record themselves after entering their own sessions",
            )
            assert descendants is not None
            allow_exit.touch()
            assert wait_until_sync(
                lambda: exit_codes(area["sessions"] / "bob.jsonl"), "the launcher records the exit"
            ) == [exit_code]
            assert not live_own_pids(fake_supervision.pids)
            assert all(not Path(f"/proc/{pid}").exists() for pid in descendants)
            process.wait(timeout=LIVENESS_S)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=LIVENESS_S)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX descendant walk (#879)")
def test_collect_and_expand_descendants_walk_tree_and_never_escape_it() -> None:
    """#879: walks follow only verified parent links and exclude unrelated trees."""
    snap = LAUNCHER.ProcessSnapshot
    before = {
        100: snap(100, 1, "proc:10"),
        101: snap(101, 100, "proc:11"),
        102: snap(102, 100, "proc:12"),
        103: snap(103, 102, "proc:13"),
        200: snap(200, 1, "proc:5"),
        201: snap(201, 200, "proc:6"),
    }
    descendants = LAUNCHER.collect_descendants(100, table=before)
    assert list(descendants.items()) == [
        (101, "proc:11"),
        (102, "proc:12"),
        (103, "proc:13"),
    ]
    assert 100 not in descendants and 200 not in descendants and 201 not in descendants

    # After group kill: 100 exited, 101 was reused by an unrelated process with a
    # child (300), and 102 was reparented to PID 1 and spawned a new grandchild (104).
    after = {
        101: snap(101, 1, "proc:99"),
        300: snap(300, 101, "proc:100"),
        102: snap(102, 1, "proc:12"),
        103: snap(103, 102, "proc:13"),
        104: snap(104, 102, "proc:14"),
        200: snap(200, 1, "proc:5"),
    }
    LAUNCHER.expand_descendants(descendants, root_pid=100, root_identity="proc:10", table=after)
    assert descendants == {
        101: "proc:11",
        102: "proc:12",
        103: "proc:13",
        104: "proc:14",
    }
    assert 300 not in descendants


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX descendant signalling (#879)")
def test_signal_verified_descendants_guards_against_pid_reuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#879: only descendants whose live identity still matches are signalled."""
    live = {
        501: "proc:10",
        502: "proc:99",
        os.getpid(): "proc:1",
    }
    monkeypatch.setattr(LAUNCHER, "posix_process_identity", lambda pid: live.get(pid))
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(LAUNCHER.os, "kill", lambda pid, sig: signalled.append((pid, sig)))

    sigkill = getattr(signal, "SIGKILL", 9)
    result = LAUNCHER.signal_verified_descendants(
        {
            501: "proc:10",
            502: "proc:11",
            503: "proc:12",
            os.getpid(): "proc:1",
        },
        sigkill,
    )
    assert result == [501]
    assert signalled == [(501, sigkill)]


def test_proc_stat_and_ps_line_parsers_handle_spaces_parens_and_zombies() -> None:
    """#879: stat/ps parsers tolerate tricky comm names, exec renames, and zombies."""
    fields_after_state = ["100"] + ["0"] * 17 + ["98765"] + ["0"] * 5
    raw = f"1234 (my (weird) proc) S {' '.join(fields_after_state)}\n"
    parsed = LAUNCHER._parse_proc_stat(1234, raw)
    assert parsed == LAUNCHER.ProcessSnapshot(1234, 100, "proc:98765")

    # r1-1: execve / prctl(PR_SET_NAME) changes comm without changing starttime,
    # so the /proc identity stays stable across exec while PID reuse changes it.
    after_exec = f"1234 (pytest) S {' '.join(fields_after_state)}\n"
    assert LAUNCHER._parse_proc_stat(1234, after_exec) == parsed
    reused_fields = ["100"] + ["0"] * 17 + ["98766"] + ["0"] * 5
    reused = f"1234 (pytest) S {' '.join(reused_fields)}\n"
    assert LAUNCHER._parse_proc_stat(1234, reused) == LAUNCHER.ProcessSnapshot(
        1234, 100, "proc:98766"
    )

    zombie = f"1234 (defunct) Z {' '.join(fields_after_state)}\n"
    assert LAUNCHER._parse_proc_stat(1234, zombie) is None

    ps_parsed = LAUNCHER._parse_ps_line("  1234   100 Fri Dec 11 08:01:26 2026 python3\n")
    assert ps_parsed == LAUNCHER.ProcessSnapshot(1234, 100, "ps:Fri Dec 11 08:01:26 2026:python3")


def test_stop_stops_an_attached_launcher_and_resume_needs_no_confirmation(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    fake_supervision: Any,
) -> None:
    """#534: stop signals the recorded launcher PID and waits for its stop row."""

    process = spawn_background_launcher(area, monkeypatch)
    try:
        start = wait_for_launch(area)
        launcher_pid = start["launcher_pid"]
        # uv's Windows venv python.exe is a trampoline: the recorded launcher
        # PID is the real interpreter, not the Popen handle (#534 Windows CI).
        assert launcher_pid != start["pid"]
        assert RECOVERY.process_alive(launcher_pid)
        # The held lock body names only its current holder (#534 r1-2). Skip
        # the locked first byte, which Windows denies to another process.
        lock = area["sessions"] / "bob.lock"
        with lock.open("rb") as stream:
            stream.seek(1)
            assert stream.read() == f"launcher_pid {launcher_pid}\n".encode()

        assert CLI.main(stop_words(area), programs=programs(area)) == 0
        process.wait(timeout=LIVENESS_S)
        err = process.stderr.read() if process.stderr is not None else ""
        assert f"launcher pid {launcher_pid}" in err

        events = [row["event"] for row in rows(area)]
        if os.name == "nt":
            # TerminateProcess cannot run the launcher's handler: stop records
            # the orphaned harness's exit itself.
            assert events == ["start", "exit"]
            assert rows(area)[-1]["stopped_by"] == "agent-launcher stop"
        else:
            assert process.returncode == LAUNCHER.EXIT_INTERRUPTED
            assert events == ["start", "exit", "stop"]
            assert rows(area)[-1]["reason"] == "interrupted"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=LIVENESS_S)

    # The recorded exit lets the next resume proceed without --confirm-stopped.
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = snapshotting(FakeHub(after_launches(area, active, active, released)))
    conversation = rows(area)[0]["conversation_id"]
    assert (
        invoke(
            [
                "resume",
                "bob",
                "--hub",
                str(area["checkout"]),
                "--read-retry-delay-s",
                "0",
                "--resume-session",
                conversation,
            ],
            programs=programs(area),
            reader=hub,
        )
        == 0
    )
    assert len(launches(area)) == 2
    assert live_own_pids(fake_supervision.pids) == []


def test_stop_terminates_an_orphaned_harness_and_records_its_exit(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    fake_supervision: Any,
) -> None:
    """#534: no launcher attached, but the recorded harness PID still runs."""

    process = spawn_background_launcher(area, monkeypatch, legacy_windows=True)
    harness_pid = 0
    try:
        start = wait_for_launch(area)
        harness_pid = start["pid"]
        # #571: the launch records where its child's bridge telemetry starts.
        assert start["telemetry_offset"] == 0
        pid_file = area["harness_dir"] / "pid"
        wait_until_sync(pid_file.exists, "the fake harness reports its pid")
        fake_pid = wait_until_sync(lambda: pid_file.read_text() or None, "its pid is written")
        assert fake_pid is not None
        assert int(fake_pid) == harness_pid
        kill_background_launcher(process, start)
        assert wait_until_sync(
            lambda: RECOVERY.process_alive(harness_pid),
            "the orphaned fake harness still runs",
        )

        assert CLI.main(stop_words(area), programs=programs(area)) == 0
        assert wait_until_sync(
            lambda: not RECOVERY.process_alive(harness_pid),
            "the recorded harness is terminated",
        )
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=LIVENESS_S)

    events = [row["event"] for row in rows(area)]
    # No join in this launch's telemetry, so stop writes only its exit row.
    assert events == ["start", "exit"]
    stopped = rows(area)[-1]
    assert stopped["pid"] == harness_pid
    assert stopped["stopped_by"] == "agent-launcher stop"
    assert live_own_pids(fake_supervision.pids) == []


def test_stop_records_an_orphaned_harness_join_and_resume_takes_over(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    fake_supervision: Any,
) -> None:
    """#571: the orphan stop writes the launch's joined row before its exit row."""

    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    process = spawn_background_launcher(area, monkeypatch, legacy_windows=True)
    harness_pid = 0
    try:
        start = wait_for_launch(area)
        harness_pid = start["pid"]
        wait_until_sync(
            lambda: (area["sessions"] / "bob-bridge.jsonl").exists(),
            "the fake harness writes its bridge telemetry",
        )
        kill_background_launcher(process, start)
        assert wait_until_sync(
            lambda: RECOVERY.process_alive(harness_pid),
            "the orphaned fake harness still runs",
        )

        assert CLI.main(stop_words(area), programs=programs(area)) == 0
        assert wait_until_sync(
            lambda: not RECOVERY.process_alive(harness_pid),
            "the recorded harness is terminated",
        )
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=LIVENESS_S)

    # The launch's own successful join is written before its stopped_by exit row,
    # with the fields the launcher's own joined row carries.
    events = [row["event"] for row in rows(area)]
    assert events == ["start", "joined", "exit"]
    joined, stopped = rows(area)[1:]
    assert joined["conversation_id"] == start["conversation_id"]
    assert joined["agent"] == "bob"
    assert joined["harness"] == "claude-code"
    assert joined["role"] == "implementer"
    assert joined["hub_id"] == HUB
    assert joined["workflow_id"] == WORKFLOW
    assert joined["run_id"] == RUN
    assert stopped["stopped_by"] == "agent-launcher stop"
    assert live_own_pids(fake_supervision.pids) == []

    # The recorded join lets the next resume send the bounded takeover.
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["hang", "exit:0"]))
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}
    hub = snapshotting(FakeHub(after_launches(area, active, active, released)))
    assert (
        invoke(
            [
                "resume",
                "bob",
                "--hub",
                str(area["checkout"]),
                "--read-retry-delay-s",
                "0",
                "--resume-delay-s",
                "0",
                "--resume-session",
                start["conversation_id"],
            ],
            programs=programs(area),
            reader=hub,
        )
        == 0
    )
    assert len(launches(area)) == 2
    resumed = launches(area)[1]
    assert resumed["argv"][-1] == CLI.continuation("bob", "implementer", joined=True)
    assert 'join(name="bob", role="implementer", takeover=true)' in resumed["argv"][-1]


def test_stop_leaves_a_reused_harness_pid_alone(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#534: a live recorded PID whose process name changed is not ours to stop."""

    process = spawn_background_launcher(area, monkeypatch, legacy_windows=True)
    try:
        start = wait_for_launch(area)
        harness_pid = start["pid"]
        kill_background_launcher(process, start)
        monkeypatch.setattr(CLI, "process_name", lambda pid: "unrelated.exe")

        assert CLI.main(stop_words(area), programs=programs(area)) == LAUNCHER.EXIT_CANNOT_RESUME
        err = capsys.readouterr().err
        assert "may have been reused" in err and "Left it alone" in err
        assert not any(row.get("event") == "exit" for row in rows(area))
        assert RECOVERY.process_alive(harness_pid)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=LIVENESS_S)


def test_stop_with_nothing_running_changes_nothing(
    area: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """#534: no launcher and no recorded harness means a report, not a write."""

    area["sessions"].mkdir(parents=True)
    before = files(area["root"], area["harness_dir"])
    assert CLI.main(stop_words(area), programs=programs(area)) == 0
    assert "no launch is recorded" in capsys.readouterr().err
    assert files(area["root"], area["harness_dir"]) == before

    now = datetime.now(UTC)
    saved_log(
        area,
        "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00004",
        now - timedelta(minutes=2),
        now - timedelta(minutes=1),
    )
    before = files(area["root"], area["harness_dir"])
    content = (area["sessions"] / "bob.jsonl").read_bytes()
    assert CLI.main(stop_words(area), programs=programs(area)) == 0
    assert "has its exit row" in capsys.readouterr().err
    assert (area["sessions"] / "bob.jsonl").read_bytes() == content
    assert files(area["root"], area["harness_dir"]) == before


def test_stop_does_not_clean_up_under_an_unknown_lock_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#534 r2-1: a held lock with no readable holder is not the dead launcher's."""

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    start = {
        "agent": "bob",
        "harness": "claude-code",
        "role": "implementer",
        "event": "start",
        "timestamp": datetime.now(UTC).isoformat(),
        "conversation_id": "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00005",
        "hub_id": HUB,
        "workflow_id": WORKFLOW,
        "run_id": RUN,
        "pid": 4242,
        "launcher_pid": 999999,
        "process": "python",
    }
    log = sessions / "bob.jsonl"
    log.write_text(json.dumps(start) + "\n", encoding="utf-8")
    monkeypatch.setattr(CLI, "launcher_attached", lambda path: True)
    monkeypatch.setattr(CLI, "lock_holder_pid", lambda path: None)
    monkeypatch.setattr(CLI, "process_alive", lambda pid: False)
    monkeypatch.setattr(CLI, "LOCK_SETTLE_S", 0.01)

    code = CLI.main(["stop", "bob", "--sessions-dir", str(sessions)])

    assert code == LAUNCHER.EXIT_CANNOT_RESUME
    assert "lock is still held" in capsys.readouterr().err
    values = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert not any(row.get("event") == "exit" for row in values)


def test_stop_without_a_process_identity_leaves_the_pid_alone(
    area: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """#534: an older launch row's live PID is unknown, not a match."""

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        area["sessions"].mkdir(parents=True)
        start = {
            "agent": "bob",
            "harness": "claude-code",
            "role": "implementer",
            "event": "start",
            "timestamp": datetime.now(UTC).isoformat(),
            "conversation_id": IDS["claude-code"],
            "hub_id": HUB,
            "workflow_id": WORKFLOW,
            "run_id": RUN,
            "pid": child.pid,
            "workdir": str(area["worktree"]),
        }
        (area["sessions"] / "bob.jsonl").write_text(json.dumps(start) + "\n", encoding="utf-8")

        assert CLI.main(stop_words(area), programs=programs(area)) == LAUNCHER.EXIT_CANNOT_RESUME
        err = capsys.readouterr().err
        assert "recorded no process identity" in err
        assert not any(row.get("event") == "exit" for row in rows(area))
        assert RECOVERY.process_alive(child.pid)
    finally:
        child.kill()
        child.wait(timeout=LIVENESS_S)


# -- Windows-safe liveness (#464 r2-1) --------------------------------------------


def test_watchdog_ignores_patched_monotonic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_supervision: Any
) -> None:
    """A healthy recorded child survives a clock patch after supervision starts (#475)."""
    import time

    child = tmp_path / "healthy.py"
    child.write_text(fake_harness.CHILD_PID_RECORD + "\nimport time\ntime.sleep(0.3)\n")
    monkeypatch.setattr(time, "monotonic", lambda: 1000.0)
    process = subprocess.Popen([sys.executable, str(child)])
    assert process.wait() == 0


def test_windows_pid_creation_guards_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A reused PID is excluded; unavailable timestamps retain the fallback (#473)."""
    pids = tmp_path / "pids"
    pids.write_text(
        "42\tfake.py\t123\n43\tfake.py\t123\n44\tfake.py\tbad\n"
        "45\tfake.py\t123\ninvalid\n0\tfake.py\t123\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(fake_harness, "_IS_WINDOWS", True)
    monkeypatch.setattr(fake_harness, "_windows_alive", lambda pid: True)
    monkeypatch.setattr(
        fake_harness, "_windows_creation_time", lambda pid: {42: 123, 43: 124}.get(pid)
    )
    assert fake_harness.live_own_pids(pids) == [42, 44, 45]


@pytest.mark.skipif(os.name != "nt", reason="requires Windows process creation times")
def test_windows_child_records_creation_time(tmp_path: Path, fake_supervision: Any) -> None:
    child = tmp_path / "child.py"
    child.write_text(fake_harness.CHILD_PID_RECORD + "\ninput()\n", encoding="utf-8")
    process = subprocess.Popen([sys.executable, str(child)], stdin=subprocess.PIPE)
    try:
        wait_until_sync(
            lambda: (
                fake_supervision.pids.is_file()
                and fake_supervision.pids.read_text(encoding="utf-8").endswith("\n")
            ),
            "child PID record",
        )
        parts = fake_supervision.pids.read_text(encoding="utf-8").strip().split("\t")
        recorded_pid = int(parts[0])
        assert int(parts[2]) == fake_harness._windows_creation_time(recorded_pid)
        assert fake_harness.live_own_pids(fake_supervision.pids) == [recorded_pid]
    finally:
        process.communicate(input=b"\n")


def test_windows_creation_time_query_failure_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    import ctypes

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise ctypes.ArgumentError("unavailable")

    monkeypatch.setattr(ctypes, "WinDLL", fail, raising=False)
    assert fake_harness._windows_creation_time(42) is None


def test_windows_liveness_uses_still_active_query(monkeypatch: pytest.MonkeyPatch) -> None:
    """Liveness is OpenProcess + GetExitCodeProcess == STILL_ACTIVE, never
    os.kill(pid, 0) (CTRL_C_EVENT on Windows). Exercise the ctypes path on
    Linux with a stand-in kernel32."""
    import ctypes
    from types import SimpleNamespace

    import fake_harness

    calls: list[tuple[Any, ...]] = []

    class Fn:
        def __init__(self, result: Any) -> None:
            self.result = result

        def __call__(self, *args: Any) -> Any:
            calls.append(args)
            return self.result(*args) if callable(self.result) else self.result

    def kernel(handle: Any, code: int, exit_ok: bool = True) -> Any:
        def get_exit(_handle: Any, pcode: Any) -> int:
            pcode._obj.value = code
            return int(exit_ok)

        return SimpleNamespace(
            OpenProcess=Fn(lambda access, inherit, pid: handle),
            GetExitCodeProcess=Fn(get_exit),
            CloseHandle=Fn(lambda _handle: 1),
        )

    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_k: kernel(1, 259), raising=False)
    assert fake_harness._windows_alive(4242) is True
    assert (0x1000, False, 4242) in calls

    calls.clear()
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_k: kernel(1, 0), raising=False)
    assert fake_harness._windows_alive(4242) is False  # exited (code 0)

    calls.clear()
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_k: kernel(0, 259), raising=False)
    assert fake_harness._windows_alive(4242) is False  # OpenProcess failed


def test_windows_supervision_never_sends_console_ctrl_c(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The Windows path must never call os.kill(pid, 0) and must terminate only
    with a specific-pid SIGTERM, so no console or unrelated process is hit."""
    import fake_harness

    pids = tmp_path / "pids"
    pids.write_text("4242\tC:\\fake.py\n", encoding="utf-8")
    kills: list[tuple[int, int]] = []
    monkeypatch.setattr(fake_harness, "_IS_WINDOWS", True)
    monkeypatch.setattr(fake_harness, "_windows_alive", lambda pid: True)
    monkeypatch.setattr("os.kill", lambda pid, sig: kills.append((pid, sig)))

    assert fake_harness.live_own_pids(pids) == [4242]
    fake_harness.kill_own(pids)

    assert all(sig != 0 for _, sig in kills), "os.kill(pid, 0) would Ctrl-C the console"
    assert (4242, signal.SIGTERM) in kills


def test_start_refuses_missing_user_mcp_entry(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mcp_preflight import check  # type: ignore[import-not-found]

    monkeypatch.setattr(CLI, "check_mcp_entry", check)
    missing = area["root"] / "empty-codex"
    missing.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(missing))
    rc = CLI.main(
        [
            "start",
            "bob",
            "--role",
            "implementer",
            "--harness",
            "codex",
            "--hub",
            str(area["checkout"]),
        ],
        programs=programs(area),
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "codex" in err and "[mcp_servers.robomate]" in err and "user-level" in err
    assert not (area["harness_dir"] / "launches.jsonl").exists()
    assert not area["sessions"].exists()


def _claude_entry(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, budget: str | None
) -> None:
    """A user-level Claude Code entry whose env names ``budget`` when given."""
    home = area["root"] / "claude-home"
    home.mkdir(exist_ok=True)
    entry: dict[str, Any] = {"type": "stdio", "timeout": 1900000, "env": {}}
    if budget is not None:
        entry["env"] = {"HUB_MCP_TIMEOUT_S": budget}
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"robomate": entry}}), encoding="utf-8"
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))


def test_start_refuses_a_budgetless_headless_entry(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#771: a headless print launch must not silently fall back to a 100 s hold."""
    from mcp_preflight import check

    monkeypatch.setattr(CLI, "check_mcp_entry", check)
    _claude_entry(area, monkeypatch, None)
    hub = FakeHub(after_launches(area, {"workflow": workflow(), "agents": []}))
    rc = CLI.main(
        [
            "start",
            "bob",
            "--role",
            "implementer",
            "--harness",
            "claude-code",
            "--hub",
            str(area["checkout"]),
        ],
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "HUB_MCP_TIMEOUT_S" in err and "print" in err
    assert "robomate install claude-code" in err
    assert not (area["harness_dir"] / "launches.jsonl").exists()
    assert not area["sessions"].exists()


def _budgetless_entry(harness: str, home: Path) -> None:
    """Write the harness's user-level robomate entry without a budget."""
    if harness == "claude-code":
        path = home / ".claude.json"
        content = json.dumps(
            {"mcpServers": {"robomate": {"type": "stdio", "timeout": 1900000, "env": {}}}}
        )
    elif harness == "codex":
        path = home / ".codex" / "config.toml"
        content = '[mcp_servers.robomate]\ncommand = "uv"\n'
    elif harness == "opencode":
        path = home / ".config" / "opencode" / "opencode.json"
        content = json.dumps({"mcp": {"robomate": {"type": "local", "command": ["uv"]}}})
    elif harness == "antigravity":
        path = home / ".gemini" / "config" / "mcp_config.json"
        content = json.dumps({"mcpServers": {"robomate": {"command": "uv"}}})
    else:
        raise AssertionError(harness)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@pytest.mark.parametrize("harness", ["claude-code", "codex", "opencode", "antigravity"])
def test_interactive_start_needs_no_long_hold_budget(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    """#771 r1-1: an interactive launch is never refused for a short budget."""
    from mcp_preflight import check

    monkeypatch.setattr(CLI, "check_mcp_entry", check)
    home = area["root"] / f"{harness}-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    _budgetless_entry(harness, home)
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0"]))
    hub = FakeHub(after_launches(area, {"workflow": workflow(), "agents": []}))
    code = invoke(
        start_words(area, "bob", "implementer", harness, "--interactive"),
        programs=programs(area),
        reader=hub,
        workspace=workspace_of(area),
    )
    assert code == 0
    (launch,) = launches(area)
    assert launch["env"]["HUB_HARNESS_MODE"] == "interactive"


def test_headless_resume_needs_the_budget_but_interactive_does_not(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#771 r1-4: resume is a launch, so a stale entry fails headless resume."""
    from mcp_preflight import check

    monkeypatch.setattr(CLI, "check_mcp_entry", check)
    _claude_entry(area, monkeypatch, None)
    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00003"
    now = datetime.now(UTC)
    saved_log(area, conversation, now - timedelta(minutes=10), now - timedelta(minutes=1))
    live = workflow(created=(now - timedelta(minutes=5)).isoformat())
    status = after_launches(area, {"workflow": live, "agents": [agent_row()]})

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.snapshot":
            return {"hub_id": HUB, "workflow": live, "tasks": [], "taken_at": now.isoformat()}
        if method == "hub.questions":
            return {"questions": []}
        return status(method)

    words = ["resume", "bob", "--hub", str(area["checkout"]), "--read-retry-delay-s", "0"]
    assert CLI.main(words, programs=programs(area), reader=FakeHub(answer)) == 2
    err = capsys.readouterr().err
    assert "HUB_MCP_TIMEOUT_S" in err and "robomate install claude-code" in err
    assert launches(area) == []
    monkeypatch.setenv("FAKE_PLAN", json.dumps(["exit:0"]))
    code = invoke(
        [*words, "--interactive"],
        programs=programs(area),
        reader=FakeHub(answer),
    )
    assert code == 0
    assert launches(area)[0]["env"]["HUB_HARNESS_MODE"] == "interactive"


def test_opencode_v2_headless_start_and_resume_use_standalone_and_v2_policy(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_harness("opencode", monkeypatch)
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "opencode v2.4.1")
    v2_sources = [
        {
            "type": "document",
            "path": "/home/user/.config/opencode/opencode.jsonc",
            "info": {
                "agents": {
                    "build": {
                        "permissions": [
                            {"action": "*", "resource": "*", "effect": "allow"},
                        ]
                    }
                },
                "mcp": {
                    "servers": {
                        "robomate": {
                            "type": "local",
                            "command": ["robomate", "mcp", "--harness", "opencode"],
                            "disabled": False,
                            "codemode": False,
                        }
                    }
                },
            },
        }
    ]
    monkeypatch.setenv("FAKE_OPENCODE_CONFIG", json.dumps(v2_sources))
    lane_tmp = area["root"] / "assigned tmp"
    token_dir = area["state"].resolve()
    detached = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released")]}
    hub = FakeHub(after_launches(area, detached, detached, released))
    assert (
        invoke(
            start_words(
                area,
                "bob",
                "implementer",
                "opencode",
                "--model",
                "opencode-go/glm-5.3-flash",
                "--effort",
                "high",
                "--lane-tmp-dir",
                str(lane_tmp),
            ),
            programs=programs(area),
            reader=hub,
            workspace=workspace_of(area),
        )
        == 0
    )
    names = []
    for launch in launches(area):
        argv = launch["argv"]
        assert "--standalone" in argv
        assert "--auto" not in argv
        assert "--variant" not in argv
        assert argv[argv.index("--model") + 1] == "opencode-go/glm-5.3-flash#high"
        name = argv[argv.index("--agent") + 1]
        names.append(name)
        content = json.loads(launch["env"]["OPENCODE_CONFIG_CONTENT"])
        assert "plugin" not in content
        assert "agent" not in content
        rules = content["agents"][name]["permissions"]
        ext_deny_idx = rules.index(
            {"action": "external_directory", "resource": "*", "effect": "deny"}
        )
        ext_worktree_idx = rules.index(
            {
                "action": "external_directory",
                "resource": area["worktree"].as_posix() + "/*",
                "effect": "allow",
            }
        )
        ext_lane_tmp_idx = rules.index(
            {
                "action": "external_directory",
                "resource": lane_tmp.as_posix() + "/*",
                "effect": "allow",
            }
        )
        assert ext_deny_idx < ext_worktree_idx < ext_lane_tmp_idx
        assert {"action": "read", "resource": "/*", "effect": "deny"} in rules
        assert {"action": "read", "resource": "../*", "effect": "deny"} in rules
        assert {
            "action": "read",
            "resource": area["worktree"].as_posix() + "/*",
            "effect": "allow",
        } in rules
        assert {
            "action": "read",
            "resource": lane_tmp.as_posix() + "/*",
            "effect": "allow",
        } in rules
        abs_token = token_dir.as_posix().rstrip("/")
        rel_token = "../" + token_dir.relative_to(area["root"].resolve()).as_posix().rstrip("/")
        assert rules[-6:] == [
            {"action": "external_directory", "resource": abs_token, "effect": "deny"},
            {"action": "external_directory", "resource": f"{abs_token}/*", "effect": "deny"},
            {"action": "read", "resource": abs_token, "effect": "deny"},
            {"action": "read", "resource": f"{abs_token}/*", "effect": "deny"},
            {"action": "read", "resource": rel_token, "effect": "deny"},
            {"action": "read", "resource": f"{rel_token}/*", "effect": "deny"},
        ]
    assert len(names) == len(set(names)) == 2


def test_opencode_v2_interactive_ask_and_safe_mode(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_harness("opencode", monkeypatch)
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "opencode v2.4.1")
    monkeypatch.setenv("FAKE_OPENCODE_CONFIG", json.dumps([]))
    assert (
        invoke(
            [
                "start",
                "bob",
                "--role",
                "implementer",
                "--harness",
                "opencode",
                "--model",
                "opencode-go/glm-5.3-flash",
                "--effort",
                "low",
                "--interactive",
                "--safe-mode",
                "--hub",
                str(area["checkout"]),
            ],
            programs=programs(area),
            reader=FakeHub(lambda _: {"workflow": workflow(), "agents": []}),
            workspace=workspace_of(area),
        )
        == 0
    )
    start_launch = launches(area)[0]
    assert "--standalone" in start_launch["argv"]
    assert "--model" not in start_launch["argv"]
    assert "--variant" not in start_launch["argv"]
    assert "--auto" not in start_launch["argv"]
    start_cfg = json.loads(start_launch["env"]["OPENCODE_CONFIG_CONTENT"])
    assert start_cfg["model"] == "opencode-go/glm-5.3-flash#low"
    assert start_cfg["agents"]["build"]["permissions"] == [
        {"action": "*", "resource": "*", "effect": "ask"}
    ]

    # Seed a saved conversation ID and verify `ask` disables robomate in 2.x shape.
    log_file = area["sessions"] / "bob.jsonl"
    with log_file.open("a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                {
                    "event": "start",
                    "agent": "bob",
                    "harness": "opencode",
                    "harness_version": "2.4.1",
                    "role": "implementer",
                    "model": "opencode-go/glm-5.3-flash",
                    "effort": "low",
                    "workdir": str(area["worktree"]),
                    "conversation_id": "ses_v2ask123",
                }
            )
            + "\n"
        )
    assert (
        invoke(
            ["ask", "bob", "--sessions-dir", str(area["sessions"]), "--safe-mode"],
            programs=programs(area),
            reader=FakeHub(lambda _: {"workflow": workflow(), "agents": []}),
            workspace=workspace_of(area),
        )
        == 0
    )
    ask_launch = launches(area)[-1]
    assert "--standalone" in ask_launch["argv"]
    assert "--session" in ask_launch["argv"] and "ses_v2ask123" in ask_launch["argv"]
    assert "--model" not in ask_launch["argv"]
    ask_cfg = json.loads(ask_launch["env"]["OPENCODE_CONFIG_CONTENT"])
    assert ask_cfg["mcp"]["servers"]["robomate"] == {
        "type": "local",
        "command": ["false"],
        "disabled": True,
    }
    assert ask_cfg["model"] == "opencode-go/glm-5.3-flash#low"


def test_opencode_v2_doctor_grants_selected_roots(tmp_path: Path) -> None:
    from fnmatch import fnmatchcase

    roots = [tmp_path / "consultation", tmp_path / "run"]
    env = CLI.doctor_opencode_environment(
        {}, tmp_path / "profile", [str(r) for r in roots], v2=True
    )
    rules: list[dict[str, str]] = json.loads(env["OPENCODE_CONFIG_CONTENT"])["agents"]["build"][
        "permissions"
    ]

    def effect(action: str, resource: str) -> str:
        return [
            rule["effect"]
            for rule in rules
            if fnmatchcase(action, rule["action"]) and fnmatchcase(resource, rule["resource"])
        ][-1]

    for action in ("read", "edit", "write", "glob", "grep", "list", "external_directory"):
        for root in roots:
            assert effect(action, root.as_posix()) == "allow"
            assert effect(action, (root / "nested" / "file").as_posix()) == "allow"
        assert effect(action, (tmp_path / "outside" / "file").as_posix()) == "ask"
        # Traversal out of a granted root must still ask (#783, #881).
        traversal = (roots[0] / ".." / "outside" / "file").as_posix()
        assert effect(action, traversal) == "ask"
    for command in ("hostname", "ps"):
        assert effect("bash", command) == "ask"


def test_opencode_v2_doctor_read_grants_are_read_only(tmp_path: Path) -> None:
    from fnmatch import fnmatchcase

    workdir = tmp_path / "consultation"
    workdir.mkdir()
    guide = tmp_path / "robomate" / "docs" / "denise" / "guide.md"
    guide.parent.mkdir(parents=True)
    guide.write_text("# guide\n", encoding="utf-8")
    sibling = guide.parent / "other.md"
    sibling.write_text("# other\n", encoding="utf-8")
    logs = tmp_path / "run" / "logs"
    logs.mkdir(parents=True)
    hub_log = logs / "hub.log"
    hub_log.write_text("log\n", encoding="utf-8")
    env = CLI.doctor_opencode_environment(
        {},
        tmp_path / "profile",
        [str(workdir)],
        read_grants=[str(guide), str(logs)],
        v2=True,
    )
    rules: list[dict[str, str]] = json.loads(env["OPENCODE_CONFIG_CONTENT"])["agents"]["build"][
        "permissions"
    ]

    def effect(action: str, resource: str) -> str:
        return [
            rule["effect"]
            for rule in rules
            if fnmatchcase(action, rule["action"]) and fnmatchcase(resource, rule["resource"])
        ][-1]

    # OpenCode gates an outside file on its parent directory, so that gate is
    # granted; the read itself stays on the named guide file.
    assert effect("external_directory", guide.parent.as_posix() + "/*") == "allow"
    assert effect("read", guide.as_posix()) == "allow"
    assert effect("read", sibling.as_posix()) == "ask"
    assert effect("edit", guide.as_posix()) == "ask"
    assert effect("write", guide.as_posix()) == "ask"
    # The indexed logs directory is readable, not writable.
    assert effect("external_directory", logs.as_posix() + "/*") == "allow"
    assert effect("read", logs.as_posix()) == "allow"
    assert effect("read", hub_log.as_posix()) == "allow"
    assert effect("edit", hub_log.as_posix()) == "ask"
    assert effect("write", hub_log.as_posix()) == "ask"
    assert effect("bash", "hostname") == "ask"


def test_opencode_v2_doctor_read_grants_stay_read_only_under_write_roots(
    tmp_path: Path,
) -> None:
    from fnmatch import fnmatchcase

    checkout = tmp_path / "robomate"
    guide = checkout / "docs" / "denise" / "guide.md"
    guide.parent.mkdir(parents=True)
    guide.write_text("# guide\n", encoding="utf-8")
    readme = checkout / "README.md"
    readme.write_text("readme\n", encoding="utf-8")
    run_dir = tmp_path / "run"
    logs = run_dir / "logs"
    logs.mkdir(parents=True)
    hub_log = logs / "hub.log"
    hub_log.write_text("log\n", encoding="utf-8")
    env = CLI.doctor_opencode_environment(
        {},
        tmp_path / "profile",
        [str(checkout), str(run_dir)],
        read_grants=[str(guide), str(logs)],
        v2=True,
    )
    rules: list[dict[str, str]] = json.loads(env["OPENCODE_CONFIG_CONTENT"])["agents"]["build"][
        "permissions"
    ]

    def effect(action: str, resource: str) -> str:
        return [
            rule["effect"]
            for rule in rules
            if fnmatchcase(action, rule["action"]) and fnmatchcase(resource, rule["resource"])
        ][-1]

    # The guide sits under a writable checkout: it stays readable, not writable.
    assert effect("read", guide.as_posix()) == "allow"
    assert effect("edit", guide.as_posix()) == "ask"
    assert effect("write", guide.as_posix()) == "ask"
    # The logs sit under the writable run directory: the same override applies.
    assert effect("read", hub_log.as_posix()) == "allow"
    assert effect("edit", hub_log.as_posix()) == "ask"
    assert effect("write", hub_log.as_posix()) == "ask"
    # The override reaches only the granted paths, not the rest of the roots.
    assert effect("edit", readme.as_posix()) == "allow"
    assert effect("write", (run_dir / "manifest.json").as_posix()) == "allow"


def test_doctor_grants_the_guide_and_run_logs_read_only(
    area: dict[str, Path], run: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from fnmatch import fnmatchcase

    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "opencode v2.4.2")
    monkeypatch.setenv("FAKE_OPENCODE_CONFIG", json.dumps([]))
    # Nest the indexed logs under the writable run directory (r1-1 overlap).
    logs = run["run_dir"] / "logs"
    logs.mkdir()
    (logs / "hub.log").write_text("log\n", encoding="utf-8")
    CLI.denise.write_joined_settings(
        run["run_dir"],
        {
            "settings_from": "none",
            "harness": "opencode",
            "model": "",
            "effort": "",
            "status": "ready",
            "skip_reason": "",
        },
        clean_login=True,
        logs_dir=logs,
    )

    assert (
        invoke(
            ["doctor", "--hub", str(area["checkout"]), "--run", RUN],
            programs=programs(area),
            reader=no_hub(),
        )
        == 0
    )

    (launch,) = launches(area)
    rules: list[dict[str, str]] = json.loads(launch["env"]["OPENCODE_CONFIG_CONTENT"])["agents"][
        "build"
    ]["permissions"]

    def effect(action: str, resource: str) -> str:
        return [
            rule["effect"]
            for rule in rules
            if fnmatchcase(action, rule["action"]) and fnmatchcase(resource, rule["resource"])
        ][-1]

    guide = ROOT / "docs" / "denise" / "guide.md"
    assert effect("external_directory", guide.parent.as_posix() + "/*") == "allow"
    assert effect("read", guide.as_posix()) == "allow"
    assert effect("edit", guide.as_posix()) == "ask"
    assert effect("write", guide.as_posix()) == "ask"
    assert effect("external_directory", logs.as_posix() + "/*") == "allow"
    assert effect("read", (logs / "hub.log").as_posix()) == "allow"
    assert effect("write", (logs / "hub.log").as_posix()) == "ask"


def test_opencode_v2_doctor_mcp_verification(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    program = programs(area)["opencode"]
    env = dict(os.environ)
    env["FAKE_OPENCODE_VERSION"] = "opencode v2.4.1"
    # Enabled server in 2.x shape must be refused.
    env["FAKE_OPENCODE_CONFIG"] = json.dumps(
        [
            {
                "type": "document",
                "info": {
                    "mcp": {
                        "servers": {
                            "robomate": {
                                "type": "local",
                                "command": ["robomate", "mcp"],
                                "disabled": False,
                            }
                        }
                    }
                },
            }
        ]
    )
    with pytest.raises(CLI.Usage, match="enabled or unknown MCP"):
        CLI.verify_doctor_opencode_mcp(program, env, area["worktree"], v2=True)
    # Disabled server in 2.x shape passes.
    env["FAKE_OPENCODE_CONFIG"] = json.dumps(
        [
            {
                "type": "document",
                "info": {
                    "mcp": {
                        "servers": {
                            "robomate": {
                                "type": "local",
                                "command": ["false"],
                                "disabled": True,
                            }
                        }
                    }
                },
            }
        ]
    )
    CLI.verify_doctor_opencode_mcp(program, env, area["worktree"], v2=True)


def test_opencode_v2_provider_error_recognizes_v2_shape() -> None:
    import launcher_common as common  # type: ignore[import-not-found]

    line_401 = json.dumps(
        {
            "type": "error",
            "sessionID": "ses_v2err401",
            "error": {
                "type": "provider.auth",
                "message": "API key expired",
                "status": 401,
                "response": {
                    "body": json.dumps(
                        {
                            "error": {
                                "type": "authentication_error",
                                "code": "api_key_expired",
                            }
                        }
                    )
                },
            },
        }
    )
    assert common.provider_error(line_401, "anthropic") == (
        "ses_v2err401",
        ("anthropic", 401, "authentication_error", "api_key_expired", False),
    )

    line_400 = json.dumps(
        {
            "type": "error",
            "sessionID": "ses_v2err400",
            "error": {
                "type": "provider.request",
                "status": 400,
                "response": {"body": json.dumps({"error": {"type": "invalid_request_error"}})},
            },
        }
    )
    assert common.provider_error(line_400, "anthropic") == (
        "ses_v2err400",
        ("anthropic", 400, "invalid_request_error", None, False),
    )

    line_dict_body = json.dumps(
        {
            "type": "error",
            "sessionID": "ses_v2dict",
            "error": {
                "type": "provider.request",
                "status": 400,
                "response": {"body": {"error": {"type": "invalid_request_error"}}},
            },
        }
    )
    assert common.provider_error(line_dict_body, "anthropic") == (
        "ses_v2dict",
        ("anthropic", 400, "invalid_request_error", None, False),
    )


def test_opencode_v2_policy_preserves_global_denies_and_default_env_asks(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_harness("opencode", monkeypatch)
    monkeypatch.setenv("FAKE_BRIDGE_JOIN", "success")
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "opencode v2.4.1")
    monkeypatch.setenv("FAKE_OPENCODE_CONFIG", json.dumps([]))
    resolved_agents = [
        {
            "id": "build",
            "permissions": [
                {"action": "*", "resource": "*", "effect": "allow"},
                {"action": "read", "resource": "*.env", "effect": "ask"},
                {"action": "read", "resource": "*.env.*", "effect": "ask"},
                {"action": "read", "resource": "*.env.example", "effect": "allow"},
                {"action": "read", "resource": "*", "effect": "allow"},
                {"action": "edit", "resource": "*", "effect": "ask"},
                {"action": "edit", "resource": "*.md", "effect": "allow"},
                {"action": "edit", "resource": "/home/*", "effect": "allow"},
                {"action": "shell", "resource": "rm *", "effect": "deny"},
                {"action": "read", "resource": "*secret*", "effect": "deny"},
            ],
        }
    ]
    monkeypatch.setenv("FAKE_OPENCODE_AGENTS", json.dumps(resolved_agents))
    detached = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released")]}
    hub = FakeHub(after_launches(area, detached, released))
    assert (
        invoke(
            start_words(area, "bob", "implementer", "opencode"),
            programs=programs(area),
            reader=hub,
            workspace=workspace_of(area),
        )
        == 0
    )
    launch = launches(area)[0]
    name = launch["argv"][launch["argv"].index("--agent") + 1]
    rules = json.loads(launch["env"]["OPENCODE_CONFIG_CONTENT"])["agents"][name]["permissions"]
    # Never inject a blanket allow-all or re-add broad, leading-wildcard, or outside allows.
    assert {"action": "*", "resource": "*", "effect": "allow"} not in rules
    assert {"action": "read", "resource": "*", "effect": "allow"} not in rules
    assert {"action": "read", "resource": "*.env.example", "effect": "allow"} not in rules
    assert {"action": "edit", "resource": "*.md", "effect": "allow"} not in rules
    assert {"action": "edit", "resource": "/home/*", "effect": "allow"} not in rules
    ext_deny_idx = rules.index({"action": "external_directory", "resource": "*", "effect": "deny"})
    ext_allow_idx = rules.index(
        {
            "action": "external_directory",
            "resource": area["worktree"].as_posix() + "/*",
            "effect": "allow",
        }
    )
    worktree_allow_idx = rules.index(
        {"action": "read", "resource": area["worktree"].as_posix() + "/*", "effect": "allow"}
    )
    env_ask_idx = rules.index({"action": "read", "resource": "*.env", "effect": "ask"})
    secret_deny_idx = rules.index({"action": "read", "resource": "*secret*", "effect": "deny"})
    token_deny_idx = len(rules) - 6
    assert (
        ext_deny_idx
        < ext_allow_idx
        < worktree_allow_idx
        < env_ask_idx
        < secret_deny_idx
        < token_deny_idx
    )


def test_opencode_v2_saved_1x_session_uses_installed_2x_binary_and_refuses_ask_fork(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    use_harness("opencode", monkeypatch)
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "opencode v2.4.1")
    monkeypatch.setenv("FAKE_OPENCODE_CONFIG", json.dumps([]))
    area["sessions"].mkdir(parents=True, exist_ok=True)
    log_file = area["sessions"] / "bob.jsonl"
    log_file.write_text(
        json.dumps(
            {
                "event": "start",
                "agent": "bob",
                "harness": "opencode",
                "harness_version": "1.19.5",
                "role": "implementer",
                "model": "opencode-go/glm-5.3-flash",
                "effort": "high",
                "workdir": str(area["worktree"]),
                "conversation_id": "ses_saved1x",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert (
        invoke(
            ["ask", "bob", "--sessions-dir", str(area["sessions"])],
            programs=programs(area),
            reader=FakeHub(lambda _: {"workflow": workflow(), "agents": []}),
            workspace=workspace_of(area),
        )
        == 0
    )
    ask_launch = launches(area)[-1]
    assert "--standalone" in ask_launch["argv"]
    assert "--model" not in ask_launch["argv"]
    ask_cfg = json.loads(ask_launch["env"]["OPENCODE_CONFIG_CONTENT"])
    assert ask_cfg["mcp"]["servers"]["robomate"] == {
        "type": "local",
        "command": ["false"],
        "disabled": True,
    }

    # Interactive --fork is unsupported on OpenCode 2.x and must fail cleanly without launching.
    before_count = len(launches(area))
    rc = invoke(
        ["ask", "bob", "--sessions-dir", str(area["sessions"]), "--fork"],
        programs=programs(area),
        reader=FakeHub(lambda _: {"workflow": workflow(), "agents": []}),
        workspace=workspace_of(area),
    )
    assert rc == 2
    assert "does not support --fork" in capsys.readouterr().err
    assert len(launches(area)) == before_count


def test_opencode_v2_effort_without_model_prints_note(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from opencode_headless import _fold_v2_variant

    assert CLI.model_flags("opencode", "", "high", interactive=False, opencode_v2=True) == []
    assert "requires --model" in capsys.readouterr().err

    assert _fold_v2_variant(["opencode", "run", "--variant", "high"]) == ["opencode", "run"]
    assert "requires --model" in capsys.readouterr().err


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
def test_sandbox_preflight_override_start_warns_records_and_keeps_claude_fail_if_unavailable(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    harness: str,
) -> None:
    """#554: failing verifier still refuses by default, warns and records under override."""

    monkeypatch.setattr(CLI, "sandbox_preflight", REAL_SANDBOX_PREFLIGHT)
    use_harness(harness, monkeypatch)
    monkeypatch.setattr(CLI.sys, "platform", "linux")
    failure = "Sandbox check failed: nested user namespace"
    calls: list[list[str]] = []
    real_run = subprocess.run

    def stub_run(argv: Any, *a: Any, **kw: Any) -> subprocess.CompletedProcess[Any]:
        if isinstance(argv, list) and argv and str(argv[0]).endswith("verify-sandboxes.sh"):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", failure)
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(CLI.subprocess, "run", stub_run)
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}

    # Without --allow-unsandboxed, start refuses with the existing message and launches nothing.
    refused = invoke(
        start_words(area, "bob", "implementer", harness),
        programs=programs(area),
        reader=FakeHub(after_launches(area, active, released)),
        workspace=workspace_of(area),
    )
    err = capsys.readouterr().err
    assert refused == 2
    assert failure in err and "docs/user-guide.md#linux-sandbox-grants" in err
    assert launches(area) == []

    # With --allow-unsandboxed, start still runs the check, warns loudly, records override.
    code = invoke(
        [*start_words(area, "bob", "implementer", harness), "--allow-unsandboxed"],
        programs=programs(area),
        reader=FakeHub(after_launches(area, active, released)),
        workspace=workspace_of(area),
    )
    err = capsys.readouterr().err
    assert code == 0
    expected_mode = "--codex" if harness == "codex" else "--claude"
    assert [call[-1] for call in calls] == [expected_mode, expected_mode]
    assert "bob" in err and failure in err
    assert "will not run with proper sandboxing" in err
    assert "may not work at all" in err
    assert "docs/user-guide.md#linux-sandbox-grants" in err
    assert "install-bwrap-apparmor.sh" in err
    if harness == "claude-code":
        assert "failIfUnavailable: true" in err
    launched = launches(area)
    assert len(launched) == 1
    if harness == "claude-code":
        argv = launched[0]["argv"]
        settings = json.loads(argv[argv.index("--settings") + 1])
        assert settings["sandbox"]["failIfUnavailable"] is True
    starts = [row for row in rows(area) if row["event"] == "start"]
    assert len(starts) == 1
    assert starts[0]["sandbox_check"] == "overridden"
    assert starts[0]["sandbox_check_failure"] == failure

    # Interactive start also enforces refusal without the flag and records override with it.
    int_base = [*start_words(area, "charlie", "reviewer", harness), "--interactive"]
    assert (
        invoke(
            int_base,
            programs=programs(area),
            reader=FakeHub(after_launches(area, active, released)),
            workspace=workspace_of(area),
        )
        == 2
    )
    capsys.readouterr()
    assert (
        invoke(
            [*int_base, "--allow-unsandboxed"],
            programs=programs(area),
            reader=FakeHub(after_launches(area, active, released)),
            workspace=workspace_of(area),
        )
        == 0
    )
    int_err = capsys.readouterr().err
    assert "charlie" in int_err and "will not run with proper sandboxing" in int_err
    charlie_starts = [row for row in rows(area, "charlie") if row["event"] == "start"]
    assert charlie_starts[-1]["sandbox_check"] == "overridden"
    assert charlie_starts[-1]["sandbox_check_failure"] == failure


@pytest.mark.parametrize("interactive", [False, True], ids=["headless", "interactive"])
def test_sandbox_preflight_override_is_not_inherited_on_resume(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    interactive: bool,
) -> None:
    """#554: a later resume re-checks and refuses unless --allow-unsandboxed is given again."""

    monkeypatch.setattr(CLI, "sandbox_preflight", REAL_SANDBOX_PREFLIGHT)
    use_harness("claude-code", monkeypatch)
    monkeypatch.setattr(CLI.sys, "platform", "linux")
    failure = "Sandbox check failed: nested user namespace"
    calls: list[list[str]] = []
    real_run = subprocess.run

    def stub_run(argv: Any, *a: Any, **kw: Any) -> subprocess.CompletedProcess[Any]:
        if isinstance(argv, list) and argv and str(argv[0]).endswith("verify-sandboxes.sh"):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", failure)
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(CLI.subprocess, "run", stub_run)
    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00554"
    now = datetime.now(UTC)
    saved_log(
        area,
        conversation,
        now - timedelta(minutes=10),
        now - timedelta(minutes=1),
        sandbox_check="overridden",
        sandbox_check_failure=failure,
    )
    live = workflow(created=(now - timedelta(minutes=5)).isoformat())
    status = after_launches(
        area,
        {"workflow": live, "agents": [agent_row()]},
        {"workflow": live, "agents": [agent_row("released", context="c2")]},
    )

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.snapshot":
            return {"hub_id": HUB, "workflow": live, "tasks": [], "taken_at": now.isoformat()}
        if method == "hub.questions":
            return {"questions": []}
        return status(method)

    base = ["resume", "bob", "--hub", str(area["checkout"]), "--read-retry-delay-s", "0"]
    if interactive:
        base.append("--interactive")

    # Resume without --allow-unsandboxed must NOT inherit the start row's override.
    refused = invoke(base, programs=programs(area), reader=FakeHub(answer))
    err = capsys.readouterr().err
    assert refused == 2
    assert failure in err and "docs/user-guide.md#linux-sandbox-grants" in err
    assert launches(area) == []

    # Resume WITH --allow-unsandboxed runs the check, warns, launches, and records override.
    code = invoke([*base, "--allow-unsandboxed"], programs=programs(area), reader=FakeHub(answer))
    err = capsys.readouterr().err
    assert code == 0
    assert len(calls) == 2
    assert "bob" in err and failure in err
    assert "will not run with proper sandboxing" in err
    assert "may not work at all" in err
    assert len(launches(area)) == 1
    resumed = [row for row in rows(area) if row["event"] == "manual_resume"]
    assert len(resumed) == 1
    assert resumed[0]["sandbox_check"] == "overridden"
    assert resumed[0]["sandbox_check_failure"] == failure


def test_sandbox_preflight_override_records_passed_when_check_succeeds(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(CLI, "sandbox_preflight", REAL_SANDBOX_PREFLIGHT)
    use_harness("codex", monkeypatch)
    monkeypatch.setattr(CLI.sys, "platform", "linux")
    real_run = subprocess.run

    def stub_run(argv: Any, *a: Any, **kw: Any) -> subprocess.CompletedProcess[Any]:
        if isinstance(argv, list) and argv and str(argv[0]).endswith("verify-sandboxes.sh"):
            return subprocess.CompletedProcess(argv, 0, "Sandbox checks passed.\n", "")
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(CLI.subprocess, "run", stub_run)
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}

    code = invoke(
        [*start_words(area, "bob", "implementer", "codex"), "--allow-unsandboxed"],
        programs=programs(area),
        reader=FakeHub(after_launches(area, active, released)),
        workspace=workspace_of(area),
    )
    err = capsys.readouterr().err
    assert code == 0
    assert "will not run with proper sandboxing" not in err
    assert "--allow-unsandboxed was not needed" in err
    starts = [row for row in rows(area) if row["event"] == "start"]
    assert starts[0]["sandbox_check"] == "passed"
    assert "sandbox_check_failure" not in starts[0]


def test_sandbox_override_diagnostic_reads_only_latest_matching_launch(tmp_path: Path) -> None:
    from agent_hub_common.launcher_observations import sandbox_override_diagnostic

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    log = sessions / "charlie.jsonl"
    log.write_text(
        json.dumps(
            {
                "event": "start",
                "agent": "charlie",
                "hub_id": HUB,
                "workflow_id": WORKFLOW,
                "sandbox_check": "overridden",
                "sandbox_check_failure": "nested userns\x1b[31m denied",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    diag = sandbox_override_diagnostic(sessions, "charlie", HUB, WORKFLOW)
    assert diag is not None
    assert "sandbox preflight overridden" in diag and "nested userns" in diag
    assert "\x1b" not in diag
    # Different workflow or hub must not see this override.
    assert sandbox_override_diagnostic(sessions, "charlie", HUB, "other-wf") is None
    assert sandbox_override_diagnostic(sessions, "charlie", "other-hub", WORKFLOW) is None
    # A subsequent clean resume clears the diagnostic.
    with log.open("a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                {
                    "event": "manual_resume",
                    "agent": "charlie",
                    "hub_id": HUB,
                    "workflow_id": WORKFLOW,
                    "sandbox_check": "passed",
                }
            )
            + "\n"
        )
    assert sandbox_override_diagnostic(sessions, "charlie", HUB, WORKFLOW) is None


def test_capture_remedy_and_stop_note_include_allow_unsandboxed_only_when_overridden(
    area: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#554 r1-1: interactive capture_remedy() and stop_note() include flag only when overridden."""

    monkeypatch.setattr(CLI, "sandbox_preflight", REAL_SANDBOX_PREFLIGHT)
    use_harness("codex", monkeypatch)
    monkeypatch.setattr(CLI.sys, "platform", "linux")
    failure = "Sandbox check failed: nested user namespace"
    real_run = subprocess.run

    def stub_run(argv: Any, *a: Any, **kw: Any) -> subprocess.CompletedProcess[Any]:
        if isinstance(argv, list) and argv and str(argv[0]).endswith("verify-sandboxes.sh"):
            return subprocess.CompletedProcess(argv, 1, "", failure)
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(CLI.subprocess, "run", stub_run)
    active = {"workflow": workflow(), "agents": [agent_row()]}
    released = {"workflow": workflow(), "agents": [agent_row("released", context="c2")]}

    # Overridden interactive codex start: stdout pre-note and stderr post-exit remedy carry flag.
    code = invoke(
        [
            *start_words(area, "charlie", "reviewer", "codex"),
            "--interactive",
            "--allow-unsandboxed",
        ],
        programs=programs(area),
        reader=FakeHub(after_launches(area, active, released)),
        workspace=workspace_of(area),
    )
    captured = capsys.readouterr()
    assert code == 0
    expected_remedy = "agent-launcher.py resume charlie --resume-session ID --allow-unsandboxed"
    assert expected_remedy in captured.out
    assert expected_remedy in captured.err

    # stop_agent reads charlie's overridden launch row and adds --allow-unsandboxed to stop_note.
    assert invoke(["stop", "charlie", "--hub", str(area["checkout"])]) == 0
    stop_err = capsys.readouterr().err
    assert "`agent-launcher.py resume charlie --allow-unsandboxed`" in stop_err

    # Non-overridden interactive start and stop omit --allow-unsandboxed.
    monkeypatch.setattr(
        CLI.subprocess,
        "run",
        lambda argv, *a, **kw: (
            subprocess.CompletedProcess(argv, 0, "Sandbox checks passed.\n", "")
            if isinstance(argv, list) and argv and str(argv[0]).endswith("verify-sandboxes.sh")
            else real_run(argv, *a, **kw)
        ),
    )
    assert (
        invoke(
            [*start_words(area, "bob", "implementer", "codex"), "--interactive"],
            programs=programs(area),
            reader=FakeHub(after_launches(area, active, released)),
            workspace=workspace_of(area),
        )
        == 0
    )
    clean_cap = capsys.readouterr()
    assert "agent-launcher.py resume bob --resume-session ID," in clean_cap.out
    assert "--allow-unsandboxed" not in clean_cap.out
    assert "--allow-unsandboxed" not in clean_cap.err

    assert invoke(["stop", "bob", "--hub", str(area["checkout"])]) == 0
    clean_stop_err = capsys.readouterr().err
    assert "`agent-launcher.py resume bob`" in clean_stop_err
    assert "--allow-unsandboxed" not in clean_stop_err


@pytest.mark.parametrize("version", ["opencode v1.2.0", "opencode v2.4.1"])
def test_doctor_opencode_effort_version_gate(
    area: dict[str, Path],
    run: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    version: str,
) -> None:
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", version)
    if "v2" in version:
        monkeypatch.setenv("FAKE_OPENCODE_CONFIG", json.dumps([]))
    words = [
        "doctor",
        "--hub",
        str(area["checkout"]),
        "--run",
        RUN,
        "--harness",
        "opencode",
        "--clean-login",
        "--model",
        "provider/model",
        "--effort",
        "high",
    ]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 0
    (launch,) = launches(area)
    content = json.loads(launch["env"]["OPENCODE_CONFIG_CONTENT"])
    output = capsys.readouterr().out
    if "v2" in version:
        assert content["model"] == "provider/model#high"
        assert "not yet confirmed in an interactive session" in output
    else:
        assert "omits effort 'high'" in output
        context = json.loads((doctor_briefing(run) / "context.json").read_bytes())
        assert context["settings"]["effort"] == ""


def test_doctor_opencode_model_variant_takes_precedence_over_effort(
    area: dict[str, Path],
    run: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "opencode v2.4.1")
    monkeypatch.setenv("FAKE_OPENCODE_CONFIG", json.dumps([]))
    words = [
        "doctor",
        "--hub",
        str(area["checkout"]),
        "--run",
        RUN,
        "--harness",
        "opencode",
        "--clean-login",
        "--model",
        "provider/model#low",
        "--effort",
        "high",
    ]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 0
    (launch,) = launches(area)
    assert json.loads(launch["env"]["OPENCODE_CONFIG_CONTENT"])["model"] == "provider/model#low"
    assert "omitting effort 'high'" in capsys.readouterr().out
    settings = json.loads((doctor_briefing(run) / "context.json").read_bytes())["settings"]
    assert settings["effort"] == ""
    assert "omitting effort 'high'" in settings["effort_note"]


def test_doctor_refuses_an_opencode_model_the_profile_cannot_use(
    area: dict[str, Path],
    run: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "opencode v2.4.2")
    monkeypatch.setenv("FAKE_OPENCODE_CONFIG", json.dumps([]))
    # An unsigned per-run profile only lists free models, as on 2.4.2 (#881).
    monkeypatch.setenv("FAKE_OPENCODE_MODELS", "opencode/tinsel-alpha-free")

    assert (
        invoke(
            [
                "doctor",
                "--hub",
                str(area["checkout"]),
                "--run",
                RUN,
                "--harness",
                "opencode",
                "--clean-login",
                "--model",
                "opencode-go/glm-5.3",
            ],
            programs=programs(area),
            reader=no_hub(),
        )
        == 2
    )

    err = capsys.readouterr().err
    assert "cannot use model 'opencode-go/glm-5.3'" in err
    assert "/connect" in err and "opencode auth login opencode-go" in err
    profile = run["denise"] / "configs" / "opencode"
    assert str(profile) in err
    (probe,) = models_probes(area)
    assert probe["isolated"] is True
    assert launches(area) == []
    assert not (run["denise"] / "consultations").exists()


def test_doctor_accepts_an_opencode_model_the_profile_lists(
    area: dict[str, Path],
    run: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "opencode v2.4.2")
    monkeypatch.setenv("FAKE_OPENCODE_CONFIG", json.dumps([]))
    monkeypatch.setenv("FAKE_OPENCODE_MODELS", "opencode/tinsel-alpha-free\nopencode-go/glm-5.3")

    assert (
        invoke(
            [
                "doctor",
                "--hub",
                str(area["checkout"]),
                "--run",
                RUN,
                "--harness",
                "opencode",
                "--clean-login",
                "--model",
                "opencode-go/glm-5.3",
            ],
            programs=programs(area),
            reader=no_hub(),
        )
        == 0
    )
    (launch,) = launches(area)
    assert json.loads(launch["env"]["OPENCODE_CONFIG_CONTENT"])["model"] == "opencode-go/glm-5.3"
    # The probe must run against the isolated per-run profile, not the shared
    # service or the operator's own profile (#881 review r1-3).
    (probe,) = models_probes(area)
    profile = (run["denise"] / "configs" / "opencode").resolve()
    assert probe["isolated"] is True
    assert "--standalone" in probe["argv"]
    assert Path(probe["cwd"]).resolve() == (run["denise"] / "workspace").resolve()
    assert probe["xdg_config_home"] == str(profile / "config")
    assert probe["xdg_data_home"] == str(profile / "data")


@pytest.mark.parametrize(
    ("failure", "detail"),
    [("exit", "exited 1"), ("empty", "listed no models")],
)
def test_doctor_refuses_an_opencode_model_it_cannot_verify(
    area: dict[str, Path],
    run: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
    detail: str,
) -> None:
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "opencode v2.4.2")
    monkeypatch.setenv("FAKE_OPENCODE_CONFIG", json.dumps([]))
    if failure == "exit":
        monkeypatch.setenv("FAKE_OPENCODE_MODELS_EXIT", "1")
    else:
        monkeypatch.setenv("FAKE_OPENCODE_MODELS", "")

    assert (
        invoke(
            [
                "doctor",
                "--hub",
                str(area["checkout"]),
                "--run",
                RUN,
                "--harness",
                "opencode",
                "--clean-login",
                "--model",
                "opencode-go/glm-5.3",
            ],
            programs=programs(area),
            reader=no_hub(),
        )
        == 2
    )

    err = capsys.readouterr().err
    assert "could not verify that Denise's OpenCode profile" in err
    assert detail in err
    assert "/connect" in err and "opencode auth login opencode-go" in err
    assert launches(area) == []
    assert not (run["denise"] / "consultations").exists()


def test_doctor_refuses_when_the_opencode_model_probe_cannot_run(tmp_path: Path) -> None:
    with pytest.raises(CLI.Usage, match="failed or timed out") as failure:
        CLI.verify_doctor_opencode_model(
            [str(tmp_path / "missing opencode")],
            {"PATH": ""},
            tmp_path,
            "opencode-go/glm-5.3",
            profile=tmp_path / "profile",
            v2=True,
        )
    assert "/connect" in str(failure.value)


@pytest.mark.parametrize(("agent", "role"), [("bob", "implementer"), ("alice", "orchestrator")])
@pytest.mark.parametrize("interactive", [False, True])
def test_resume_model_and_effort_switch_persists_and_updates_bridge_env(
    area: dict[str, Path],
    agent: str,
    role: str,
    interactive: bool,
) -> None:
    """`resume --model/--effort` switches model on the same conversation and persists (#263)."""

    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00263"
    now = datetime.now(UTC)
    saved_log(
        area,
        conversation,
        now - timedelta(minutes=10),
        now - timedelta(minutes=2),
        agent=agent,
        role=role,
        harness="antigravity",
        model="gemini-4-argon",
        effort="medium",
        harness_version="1.5.29",
    )
    live = workflow(created=(now - timedelta(minutes=5)).isoformat())

    def make_reader(stop_after_one: bool = True) -> Any:
        if role == "orchestrator":
            orch_activity = {"holding": None, "heartbeat_age_s": None}
            phases = (
                [
                    {"workflow": live, "agents": [], "orchestrator_activity": orch_activity},
                    {
                        "workflow": workflow("done"),
                        "agents": [],
                        "orchestrator_activity": orch_activity,
                    },
                ]
                if stop_after_one
                else [{"workflow": live, "agents": [], "orchestrator_activity": orch_activity}]
            )
            status = after_launches(area, *phases)
        else:
            status = after_launches(
                area,
                {"workflow": live, "agents": [agent_row()]},
                {"workflow": live, "agents": [agent_row("released", context="c2")]},
            )

        def answer(method: str) -> dict[str, Any]:
            if method == "hub.snapshot":
                snap: dict[str, Any] = {
                    "hub_id": HUB,
                    "workflow": live,
                    "tasks": [],
                    "agents": [],
                    "taken_at": now.isoformat(),
                }
                if role == "orchestrator":
                    snap["orchestrator"] = {
                        "attached": False,
                        "activity": {
                            "attached": False,
                            "holding": False,
                            "heartbeat_age_s": None,
                        },
                    }
                return snap
            if method == "hub.questions":
                return {"questions": []}
            return status(method)

        return FakeOrchestratorHub(answer) if role == "orchestrator" else FakeHub(answer, agent)

    common_flags = ["--hub", str(area["checkout"]), "--read-retry-delay-s", "0"]
    if interactive:
        common_flags.append("--interactive")

    # 1. Switch model and effort on resume: updates harness flags, bridge env, and session log.
    code = invoke(
        ["resume", agent, "--model", "claude-opus-5-5", "--effort", "high", *common_flags],
        programs=programs(area),
        reader=make_reader(),
    )
    assert code == 0
    (first,) = launches(area)
    assert first["argv"][first["argv"].index("--model") + 1] == "claude-opus-5-5"
    assert first["argv"][first["argv"].index("--effort") + 1] == "high"
    assert conversation in first["argv"]
    assert {key: first["env"][key] for key in IDENTITY} == {
        "HUB_HARNESS": "antigravity",
        "HUB_HARNESS_VERSION": "1.5.29",
        "HUB_PROVIDER": "anthropic",
        "HUB_MODEL": "claude-opus-5-5",
        "HUB_EFFORT": "high",
    }
    log_rows = rows(area, agent)
    start_row = next(row for row in log_rows if row["event"] == "start")
    manual_row = next(row for row in log_rows if row["event"] == "manual_resume")
    assert start_row["model"] == "gemini-4-argon" and start_row["effort"] == "medium"
    assert manual_row["model"] == "claude-opus-5-5" and manual_row["effort"] == "high"

    # 2. A later plain resume keeps the switched model and effort.
    (area["harness_dir"] / "launches.jsonl").unlink()
    code = invoke(
        ["resume", agent, *common_flags],
        programs=programs(area),
        reader=make_reader(),
    )
    assert code == 0
    (second,) = launches(area)
    assert second["argv"][second["argv"].index("--model") + 1] == "claude-opus-5-5"
    assert second["argv"][second["argv"].index("--effort") + 1] == "high"
    assert second["env"]["HUB_MODEL"] == "claude-opus-5-5"
    assert second["env"]["HUB_EFFORT"] == "high"
    assert second["env"]["HUB_PROVIDER"] == "anthropic"

    # 3. Passing --effort "" clears the saved effort while keeping the switched model.
    (area["harness_dir"] / "launches.jsonl").unlink()
    code = invoke(
        ["resume", agent, "--effort", "", *common_flags],
        programs=programs(area),
        reader=make_reader(),
    )
    assert code == 0
    (third,) = launches(area)
    assert third["argv"][third["argv"].index("--model") + 1] == "claude-opus-5-5"
    assert "--effort" not in third["argv"]
    assert third["env"]["HUB_MODEL"] == "claude-opus-5-5"
    assert third["env"]["HUB_EFFORT"] == ""


def test_resume_model_switch_updates_codex_bridge_flags(area: dict[str, Path]) -> None:
    """Codex forwards MCP env via `-c mcp_servers.robomate.env.*`: resume --model updates them."""

    conversation = "0b8a51c4-6a7e-4b6f-9c55-0c0ffee00264"
    now = datetime.now(UTC)
    saved_log(
        area,
        conversation,
        now - timedelta(minutes=10),
        now - timedelta(minutes=2),
        harness="codex",
        model="gpt-5.3-codex",
        effort="medium",
        harness_version="0.155.1",
    )
    live = workflow(created=(now - timedelta(minutes=5)).isoformat())
    status = after_launches(
        area,
        {"workflow": live, "agents": [agent_row()]},
        {"workflow": live, "agents": [agent_row("released", context="c2")]},
    )

    def answer(method: str) -> dict[str, Any]:
        if method == "hub.snapshot":
            return {"hub_id": HUB, "workflow": live, "tasks": [], "taken_at": now.isoformat()}
        if method == "hub.questions":
            return {"questions": []}
        return status(method)

    code = invoke(
        [
            "resume",
            "bob",
            "--hub",
            str(area["checkout"]),
            "--model",
            "gpt-5.4",
            "--effort",
            "high",
            "--read-retry-delay-s",
            "0",
        ],
        programs=programs(area),
        reader=FakeHub(answer),
    )
    assert code == 0
    (launch,) = launches(area)
    argv = launch["argv"]
    assert argv[argv.index("--model") + 1] == "gpt-5.4"
    assert "model_reasoning_effort=high" in argv
    assert 'mcp_servers.robomate.env.HUB_MODEL="gpt-5.4"' in argv
    assert 'mcp_servers.robomate.env.HUB_EFFORT="high"' in argv
    assert 'mcp_servers.robomate.env.HUB_PROVIDER="openai"' in argv


@pytest.mark.parametrize(("agent", "role"), [("bob", "implementer"), ("alice", "orchestrator")])
def test_supervisor_stops_instead_of_reverting_after_hub_model_switch(
    area: dict[str, Path],
    agent: str,
    role: str,
) -> None:
    """An automatic resume must not revert to the old model once the hub records a switch (#263)."""

    live = workflow()
    started_row = {
        **agent_row("idle", context="c1", instance="inst-1"),
        "name": agent,
        "harness": "claude-code",
        "model": "claude-sonnet-5-5",
        "model_source": "env",
        "effort": "medium",
        "effort_source": "env",
    }
    switched_row = {
        **agent_row("lost", context="c1", instance="inst-2"),
        "name": agent,
        "harness": "claude-code",
        "model": "claude-opus-5-5",
        "model_source": "env",
        "effort": "medium",
        "effort_source": "env",
    }
    status = after_launches(
        area,
        {"workflow": live, "agents": [started_row]},
        {"workflow": live, "agents": [switched_row]},
    )
    reader: Any = FakeOrchestratorHub(status) if role == "orchestrator" else FakeHub(status, agent)
    launch_record = area["harness_dir"] / "launches.jsonl"
    script = area["root"] / f"fake-{agent}-switch.py"
    telemetry = area["sessions"] / f"{agent}-bridge.jsonl"
    script.write_text(
        f"""
import json, os, sys
from pathlib import Path
with Path({str(launch_record)!r}).open("a", encoding="utf-8") as out:
    out.write(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ)}}) + "\\n")
with Path({str(telemetry)!r}).open("a", encoding="utf-8") as out:
    out.write(json.dumps({{"event": "tool_call", "tool": "join", "phase": "success"}}) + "\\n")
sys.exit(1)
""",
        encoding="utf-8",
    )
    code = invoke(
        [
            *start_words(area, agent, role, "claude-code"),
            "--model",
            "claude-sonnet-5-5",
            "--effort",
            "medium",
            "--max-resumes",
            "3",
            "--resume-delay-s",
            "0",
        ],
        programs={"claude-code": [sys.executable, str(script)]},
        reader=reader,
        workspace=workspace_of(area),
    )
    assert code == LAUNCHER.EXIT_CANNOT_RESUME
    assert len(launches(area)) == 1
    stop_row = next(row for row in reversed(rows(area, agent)) if row["event"] == "stop")
    assert stop_row["reason"] == "model_switched"


def test_supervisor_stops_instead_of_reverting_after_session_log_switch(
    area: dict[str, Path],
) -> None:
    """If the session log records a different model before auto-resume, the supervisor stops."""

    live = workflow()
    same_row = {
        **agent_row("idle", context="c1", instance="inst-1"),
        "harness": "claude-code",
        "model": "claude-sonnet-5-5",
        "model_source": "env",
    }
    status = after_launches(
        area,
        {"workflow": live, "agents": []},
        {"workflow": live, "agents": [same_row]},
    )
    launch_record = area["harness_dir"] / "launches.jsonl"
    log_file = area["sessions"] / "bob.jsonl"
    telemetry = area["sessions"] / "bob-bridge.jsonl"
    switched = False

    def answer(method: str) -> dict[str, Any]:
        nonlocal switched
        if not switched and method == "hub.status" and len(launches(area)) >= 1:
            switched = True
            with log_file.open("a", encoding="utf-8") as out:
                out.write(
                    json.dumps(
                        {
                            "event": "manual_resume",
                            "agent": "bob",
                            "role": "implementer",
                            "harness": "claude-code",
                            "model": "claude-opus-5-5",
                            "effort": "",
                            "workdir": str(area["worktree"]),
                        }
                    )
                    + "\n"
                )
        return status(method)

    script = area["root"] / "fake-bob-log-switch.py"
    script.write_text(
        f"""
import json, os, sys
from pathlib import Path
with Path({str(launch_record)!r}).open("a", encoding="utf-8") as out:
    out.write(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ)}}) + "\\n")
with Path({str(telemetry)!r}).open("a", encoding="utf-8") as out:
    out.write(json.dumps({{"event": "tool_call", "tool": "join", "phase": "success"}}) + "\\n")
sys.exit(1)
""",
        encoding="utf-8",
    )
    code = invoke(
        [
            *start_words(area, "bob", "implementer", "claude-code"),
            "--model",
            "claude-sonnet-5-5",
            "--max-resumes",
            "3",
            "--resume-delay-s",
            "0",
        ],
        programs={"claude-code": [sys.executable, str(script)]},
        reader=FakeHub(answer),
        workspace=workspace_of(area),
    )
    assert code == LAUNCHER.EXIT_CANNOT_RESUME
    assert len(launches(area)) == 1
    stop_row = next(row for row in reversed(rows(area)) if row["event"] == "stop")
    assert stop_row["reason"] == "model_switched"


def test_operator_relaunch_uses_launcher_profile(
    area: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from robomate import cli

    hub = discovery.LocalHub(
        area["checkout"], {"hub_id": HUB}, area["state"], area["state"] / "token"
    )
    endpoint = discovery.HubEndpoint("http://localhost:9", "bridge")

    def connect(selector: str) -> tuple[discovery.HubEndpoint, discovery.LocalHub]:
        assert selector == "selected"
        return endpoint, hub

    def replace(
        url: str, token: str, method: str, *, operator_token: str, params: dict[str, str]
    ) -> dict[str, Any]:
        assert (url, token, method, operator_token) == (
            endpoint.url,
            "bridge",
            "hub.replace_agent",
            "operator",
        )
        assert params == {"agent": "bob", "harness": "claude-code", "model": "new-model"}
        return {"new_task_id": "next", "standing_role": "implementer", "new_profile": params}

    launcher = ROOT / "scripts/agent-launcher.py"

    def launch(argv: list[str]) -> int:
        assert argv[:4] == [sys.executable, str(launcher), "start", "bob"]
        active = {"workflow": workflow(), "agents": [agent_row("busy")]}
        released = {"workflow": workflow(), "agents": [agent_row("released")]}
        return invoke(
            argv[2:],
            programs=programs(area),
            reader=FakeHub(after_launches(area, active, released)),
            workspace=workspace_of(area),
        )

    monkeypatch.setenv("HUB_MODEL", "old-model")
    monkeypatch.setattr(cli, "_connect", connect)
    monkeypatch.setattr(cli, "_rpc", replace)
    monkeypatch.setattr(cli, "operator_token_path", lambda: area["root"] / "operator")
    monkeypatch.setattr(cli, "read_token_file", lambda *args: "operator")
    monkeypatch.setattr(subprocess, "call", launch)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "robomate",
            "agent",
            "replace",
            "bob",
            "--hub",
            "selected",
            "--harness",
            "claude-code",
            "--model",
            "new-model",
            "--relaunch",
            str(launcher),
        ],
    )
    cli.main()
    (child,) = launches(area)
    assert child["env"]["HUB_MODEL"] == "new-model"
    assert child["env"]["HUB_HARNESS"] == "claude-code"
    assert Path(child["cwd"]) == area["worktree"]
    assert any(row.get("model") == "new-model" for row in rows(area))


@pytest.fixture
def doctor_auth_area(area: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    auth_log = area["harness_dir"] / "auth.jsonl"
    temporary = area["root"] / "doctor temp"
    temporary.mkdir(mode=0o700)
    monkeypatch.setattr(CLI.doctor_cleanup.tempfile, "tempdir", str(temporary))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("FAKE_AUTH_LOG", str(auth_log))
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "opencode v2.4.2")
    monkeypatch.setenv("FAKE_OPENCODE_CONFIG", "[]")
    return auth_log, temporary.resolve()


def doctor_words(area: dict[str, Path], harness: str = "opencode") -> list[str]:
    return ["doctor", "--hub", str(area["checkout"]), "--run", RUN, "--harness", harness]


@pytest.mark.parametrize("consent", ["n", "", "eof", "non-tty", "clean"])
def test_doctor_does_not_export_without_consent(
    area: dict[str, Path],
    run: dict[str, Path],
    doctor_auth_area: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    consent: str,
) -> None:
    def answer(prompt: str) -> str:
        assert prompt.strip() == "Share this OpenCode login into Denise's ephemeral profile? [y/N]"
        if consent == "eof":
            raise EOFError
        return consent

    auth_log, temporary = doctor_auth_area
    monkeypatch.setattr(sys.stdin, "isatty", lambda: consent != "non-tty")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", answer)
    words = doctor_words(area)
    if consent == "clean":
        words.append("--clean-login")
    assert invoke(words, programs=programs(area), reader=no_hub()) == (
        2 if consent == "non-tty" else 0
    )
    captured = capsys.readouterr()
    assert not auth_log.exists()
    assert list(temporary.iterdir()) == []
    if consent == "clean":
        records = launches(area)
        assert len(records) == 1
        (launch,) = records
        assert launch["env"]["XDG_DATA_HOME"] == str(
            run["denise"] / "configs" / "opencode" / "data"
        )
        assert "Ephemeral destination" not in captured.out
    else:
        assert not launches(area)
        assert "--clean-login" in captured.out + captured.err
        assert "Ephemeral destination" in captured.out
    if consent == "non-tty":
        assert "--no-warning-on-shared-credentials" in captured.err
    elif consent != "clean":
        context = json.loads((doctor_briefing(run) / "context.json").read_bytes())
        assert context["credential_sharing"]["mode"] == "declined"
        assert "/connect" in captured.out and "auth login" in captured.out


@pytest.mark.parametrize("skip_prompt", [False, True])
def test_doctor_shares_opencode_login_and_removes_the_private_copy(
    area: dict[str, Path],
    run: dict[str, Path],
    doctor_auth_area: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    skip_prompt: bool,
) -> None:
    auth_log, temporary = doctor_auth_area
    source = area["root"] / "operator data"
    monkeypatch.setenv("XDG_DATA_HOME", str(source))
    words = doctor_words(area)
    if skip_prompt:
        words.append("--no-warning-on-shared-credentials")
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    else:
        words.extend(["--model", "provider/model"])

        def consent(prompt: str) -> str:
            assert prompt.strip().endswith("[y/N]")
            assert not auth_log.exists()
            return "y"

        monkeypatch.setattr("builtins.input", consent)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    assert invoke(words, programs=programs(area), reader=no_hub()) == 0
    records = [json.loads(line) for line in auth_log.read_bytes().splitlines()]
    assert len(records) == 3
    exported, imported, logged_out = records
    provider = None if skip_prompt else "provider"
    assert exported["argv"] == ["auth", "export", "--standalone"] + ([provider] if provider else [])
    assert exported["data_home"] == str(source)
    assert imported["argv"] == ["auth", "import", "--standalone"]
    assert imported["providers"] == ["provider"]
    data = Path(imported["data_home"])
    assert data.parent == temporary
    assert data.name == "robomate-doctor-" + doctor_briefing(run).name
    marker = imported["marker_before_import"]
    assert marker["pid"] == os.getpid()
    assert marker["ephemeral_dir"] == str(data)
    assert marker["integration_id"] == provider
    assert marker["credential_ids"] == []
    if os.name != "nt":
        assert imported["mode"] == 0o700
        assert imported["marker_mode"] == 0o600
    assert logged_out["argv"] == ["auth", "logout", "--standalone", "provider", "cred_synthetic"]
    assert logged_out["credential_ids"] == ["cred_synthetic"]
    assert logged_out["data_home"] == str(data)
    assert launches(area)[0]["env"]["XDG_DATA_HOME"] == str(data)
    if provider:
        (probe,) = models_probes(area)
        assert probe["xdg_data_home"] == str(data)
    assert not list(temporary.iterdir())
    assert not (run["denise"] / "configs" / "opencode" / "data").exists()
    context_raw = (doctor_briefing(run) / "context.json").read_text(encoding="utf-8")
    sharing = json.loads(context_raw)["credential_sharing"]
    assert sharing["mode"] == "imported"
    assert sharing["provider"] == provider
    assert sharing["prompt_skipped"] is skip_prompt
    assert bool(sharing["consented_at"]) is not skip_prompt
    assert "ephemeral" in (doctor_briefing(run) / "startup.md").read_text(encoding="utf-8")
    captured = capsys.readouterr()
    for private in ("cred_synthetic", "synthetic-secret"):
        assert private not in context_raw + captured.err + captured.out


@pytest.mark.parametrize(
    "signum",
    [signal.SIGINT, signal.SIGTERM, *([signal.SIGBREAK] if hasattr(signal, "SIGBREAK") else [])],
)
def test_doctor_signal_cleans_up_imported_credentials(
    area: dict[str, Path],
    run: dict[str, Path],
    doctor_auth_area: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    signum: int,
) -> None:
    def interrupt(*args: Any) -> None:
        handler = signal.getsignal(signum)
        assert callable(handler)
        handler(signum, None)

    auth_log, temporary = doctor_auth_area
    original = signal.getsignal(signum)
    monkeypatch.setattr(CLI, "call_shared_doctor", interrupt)
    words = [*doctor_words(area), "--no-warning-on-shared-credentials"]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 128 + signum
    assert signal.getsignal(signum) == original
    rows = [json.loads(line) for line in auth_log.read_bytes().splitlines()]
    assert rows[-1]["argv"] == ["auth", "logout", "--standalone", "provider", "cred_synthetic"]
    assert not list(temporary.iterdir())


@pytest.mark.parametrize("status", [0, 1])
def test_doctor_checks_antigravity_login_before_launch(
    area: dict[str, Path],
    run: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
) -> None:
    monkeypatch.setenv("FAKE_AGY_LOGIN_EXIT", str(status))
    assert (
        invoke(doctor_words(area, "antigravity"), programs=programs(area), reader=no_hub())
        == status * 2
    )
    captured = capsys.readouterr()
    if status:
        assert not launches(area)
        assert all(
            item in captured.err for item in ("agy login", "--no-browser", "D-Bus", "AGY_ADC_AUTH")
        )
    else:
        assert len(launches(area)) == 1
        assert "OS keyring" in captured.out
        context = json.loads((doctor_briefing(run) / "context.json").read_bytes())
        assert context["credential_sharing"]["mode"] == "keyring"


@pytest.mark.parametrize("command", ["doctor", "post-run"])
def test_denise_sweeps_stale_credential_storage_before_launch(
    area: dict[str, Path],
    doctor_auth_area: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    _, temporary = doctor_auth_area
    cleanup = CLI.doctor_cleanup
    assert temporary in cleanup.cleanup_roots()
    data = temporary / "robomate-doctor-stale"
    cleanup.create_pending(data, None)
    monkeypatch.setattr(cleanup, "process_alive", lambda _: False)
    words = [command, "--hub", str(area["checkout"]), "--run", RUN]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 2
    assert not data.exists()
    assert not cleanup.marker_path(data).exists()


def test_doctor_cleans_up_after_partial_import(
    area: dict[str, Path],
    run: dict[str, Path],
    doctor_auth_area: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    auth_log, temporary = doctor_auth_area
    monkeypatch.setenv("FAKE_AUTH_IMPORT_EXIT", "1")
    words = [*doctor_words(area), "--no-warning-on-shared-credentials"]
    assert invoke(words, programs=programs(area), reader=no_hub()) == 2
    calls = [json.loads(line)["argv"] for line in auth_log.read_bytes().splitlines()]
    assert calls[-1] == ["auth", "logout", "--standalone", "provider", "cred_synthetic"]
    assert not launches(area)
    assert not list(temporary.iterdir())
    assert "Could not share the OpenCode login" in capsys.readouterr().err


def test_shared_doctor_terminates_its_live_child_on_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = getattr(sys, "_base_executable", sys.executable)
    started = tmp_path / "started"
    words = [
        executable,
        "-c",
        "import pathlib, sys, threading\n"
        "pathlib.Path(sys.argv[1]).touch()\n"
        "threading.Event().wait()\n",
        str(started),
    ]
    original_popen = subprocess.Popen
    launched: list[subprocess.Popen[bytes]] = []

    def open_child(argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        child = original_popen(argv, **kwargs)
        if argv == words:
            launched.append(child)
            original_wait = child.wait
            interrupted = False

            def wait(timeout: float | None = None) -> int:
                nonlocal interrupted
                if not interrupted:
                    interrupted = True
                    wait_until_sync(started.is_file, "the doctor child started")
                    assert child.poll() is None
                    raise CLI.DoctorInterrupted(signal.SIGTERM)
                return original_wait(timeout)

            monkeypatch.setattr(child, "wait", wait)
        return child

    monkeypatch.setattr(subprocess, "Popen", open_child)
    try:
        with pytest.raises(CLI.DoctorInterrupted):
            CLI.call_shared_doctor(words, str(tmp_path), dict(os.environ))
        assert len(launched) == 1
        assert launched[0].poll() is not None
    finally:
        for child in launched:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=LIVENESS_S)
