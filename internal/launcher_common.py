"""Shared headless launcher mechanics for Alice and workers (#165).

Exact per-harness start/resume and conversation IDs,
pinned hub reads, child supervision, session logs, #158 backoff, the #169
warning/cap for a long-run failure loop and the #1043 warning/cap for a
fast-exit loop with no hub-visible progress.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import io
import itertools
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from agent_hub_common.agent_dirs import agent_dir_mode
from agent_hub_common.launch_env import harness_path
from agent_hub_common.stdio import strip_terminal_sequences
from opencode_headless import OpenCodeConfigError as OpenCodeConfigError

if TYPE_CHECKING:
    from launcher_job import HarnessJob

_JOURNAL_LOCK = threading.Lock()

DEFAULT_MAX_RESUMES: int | None = None
DEFAULT_RESUME_DELAY_S = 5.0
DEFAULT_RESUME_MAX_DELAY_S = 30 * 60.0
DEFAULT_RESUME_TOTAL_S = 12 * 60 * 60.0
DEFAULT_RESUME_SERIES_RESET_S = 5 * 60.0
#: A long run that exits non-zero is a failed series reset (#169). Warn after
#: this many in a row, and stop after ``DEFAULT_MAX_SERIES_RESETS``; a shorter
#: run or a clean exit clears the count.
DEFAULT_WARN_SERIES_RESETS = 3
DEFAULT_MAX_SERIES_RESETS = 6
#: A run that exits non-zero within ``DEFAULT_FAST_EXIT_MAX_S`` with no
#: hub-visible progress is a fast exit (#1043). Warn after
#: ``DEFAULT_WARN_FAST_EXITS`` in a row and, when enabled, stop after
#: ``DEFAULT_MAX_FAST_EXITS``; 0 (the default) keeps retrying within the
#: existing backoff and resume time budget (#1160). A clean exit, a slower
#: run, or hub-visible progress clears the count and any operator notice.
DEFAULT_FAST_EXIT_MAX_S = 30.0
DEFAULT_WARN_FAST_EXITS = 2
DEFAULT_MAX_FAST_EXITS = 0
#: The hub notice kind the launcher raises and clears for a fast-exit loop.
FAST_EXIT_NOTICE_KIND = "fast_exit"
#: Notice clear reasons reported to the hub.
FAST_EXIT_CLEAR_RECOVERED = "recovered"
FAST_EXIT_CLEAR_STOPPED = "launcher_stopped"
#: How often a running child is checked for recovery while a notice is active.
NOTICE_WATCH_POLL_S = 0.25
#: How often the launcher checks the hub for progress while a notice is active.
NOTICE_PROGRESS_POLL_S = 1.0
#: How often a failed clear of an already-recovered notice is retried (#1160).
NOTICE_CLEAR_RETRY_S = 30.0
DEFAULT_READ_RETRIES = 5
#: ``workspace_setup``'s sentinel: prepare a uv project, do nothing elsewhere (#603).
WORKSPACE_SETUP_AUTO = "auto"
#: ``workspace_setup``'s sentinel: turn setup off (#682).
WORKSPACE_SETUP_NONE = "none"
#: What the ``auto`` sentinel runs, one definition shared with ``start-run.py``.
#: ``--compile-bytecode`` keeps #647's fast first launch at sync now that the
#: project setting is gone (#694): it must not run on every ``uv run``.
DEFAULT_WORKSPACE_SETUP = "uv sync --locked --all-packages --dev --compile-bytecode"
# Workers tolerate a hub restart without exhausting the short Alice read window (#165 r1-1).
DEFAULT_WORKER_READ_RETRIES = 60
DEFAULT_READ_RETRY_DELAY_S = 2.0
HUB_TIMEOUT_S = 10.0
# How long, after the harness exits, its remaining output may take to arrive.
RELAY_GRACE_S = 0.5
#: How much of the harness's last output a terminal stop row may quote (#1069).
HARNESS_REASON_MAX_CHARS = 300
# How long a terminated harness child has to exit before it is killed.
CHILD_KILL_AFTER_S = 10.0
HARNESS_GROUP_ENV = "ROBOMATE_HARNESS_GROUP"

EXIT_DONE = 0
EXIT_RESUMES_SPENT = 1
EXIT_HUB_UNREADABLE = 3
EXIT_CANNOT_RESUME = 4
EXIT_PAUSED = 5
EXIT_NEVER_JOINED = 6
EXIT_PROVIDER_ERROR = 7
EXIT_SERIES_RESETS_SPENT = 8
EXIT_FAST_EXITS_SPENT = 9
EXIT_INTERRUPTED = 130

HARNESSES = ("claude-code", "codex", "opencode", "antigravity", "devin")
#: Harnesses checked by Linux sandbox preflight (#498, #554).
SANDBOX_CHECK_HARNESSES = ("codex", "claude-code")
NATIVE_WINDOWS = sys.platform == "win32"


def post_run_isolation(harness: str, *, allow_unsandboxed: bool) -> str:
    """Select the shell isolation required by both post-run entry points."""
    if harness == "codex":
        return "read-only"
    if harness == "claude-code" and not NATIVE_WINDOWS:
        return "strict"
    if harness in ("opencode", "claude-code"):
        if allow_unsandboxed:
            return "unsandboxed"
        label = "Claude Code on native Windows" if harness == "claude-code" else "OpenCode"
        raise ValueError(f"{label} requires an explicit opt-in to run without an OS sandbox.")
    raise ValueError(f"{harness} has no headless post-run adapter with MCP disabled.")


def post_run_fresh_harness(charlie_harness: str, override: str) -> str:
    """Use Charlie's harness for a fresh review when it supports sandboxed review."""
    return override or (
        charlie_harness if charlie_harness in (*SANDBOX_CHECK_HARNESSES, "claude") else "claude"
    )


#: Verifier script relative to ``scripts/`` (#498, #554).
VERIFY_SANDBOXES_REL = Path("host-setup/ubuntu-24.04/verify-sandboxes.sh")
#: Claude Code's longer Linux bridge socket name (#769). The name after its
#: lane tmp directory is 34 bytes; with the separator and a Unix socket
#: path's 107, the directory may be at most 72.
CLAUDE_SOCKET_PREFIX = "claude-socks-"
CLAUDE_SOCKET_NAME = f"{CLAUDE_SOCKET_PREFIX}<16 hex>.sock"
CLAUDE_SOCKET_NAME_BYTES = len(CLAUDE_SOCKET_PREFIX) + 16 + len(".sock")
UNIX_SOCKET_PATH_LIMIT = 107
CLAUDE_LANE_TMP_LIMIT = UNIX_SOCKET_PATH_LIMIT - 1 - CLAUDE_SOCKET_NAME_BYTES


def claude_lane_tmp_problem(
    harness: str, lane_tmp: Path | None, *, probe: bool = True
) -> str | None:
    """Why Claude Code on Linux cannot place its bridge sockets under ``lane_tmp`` (#769).

    Claude Code creates ``claude-http-<16 hex>.sock`` and, when its HTTP and
    SOCKS ports differ, ``claude-socks-<16 hex>.sock``. The byte length is
    checked first so a refusal names the fix; then a real socket with that
    name pattern proves the directory can hold it, and a failure there is
    reported as the OS error it is. Returns None when usable, or when the
    check does not apply: not Linux, not Claude Code, no assigned directory.
    Without an assigned directory the harness uses an ambient temporary root
    this cannot see. ``probe=False`` is for a caller that must not create the
    directory yet; it still refuses an over-long one.
    """

    if not sys.platform.startswith("linux") or harness != "claude-code" or lane_tmp is None:
        return None
    length = len(os.fsencode(str(lane_tmp)))
    if length > CLAUDE_LANE_TMP_LIMIT:
        return _claude_lane_tmp_length_message(lane_tmp, length)
    if not probe:
        return None
    probe_path = lane_tmp / f"{CLAUDE_SOCKET_PREFIX}{uuid.uuid4().hex[:16]}.sock"
    try:
        lane_tmp.mkdir(parents=True, mode=agent_dir_mode(), exist_ok=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as test:
            test.bind(str(probe_path))
    except OSError as exc:
        return (
            f"lane tmp directory {lane_tmp} cannot hold Claude Code's "
            f"{CLAUDE_SOCKET_NAME} bridge socket: {exc}"
        )
    finally:
        with contextlib.suppress(OSError):
            probe_path.unlink()
    return None


def _claude_lane_tmp_length_message(lane_tmp: Path, length: int) -> str:
    return (
        f"lane tmp directory {lane_tmp} is {length} bytes; Claude Code on Linux allows "
        f"at most {CLAUDE_LANE_TMP_LIMIT} for its {CLAUDE_SOCKET_NAME} socket: a Unix socket "
        f"path holds {UNIX_SOCKET_PATH_LIMIT} bytes"
    )


def sandbox_override_warning(overrides: Mapping[str, tuple[str, str]]) -> str:
    """Loud, specific warning when sandbox preflight fails under --allow-unsandboxed (#554)."""

    who = ", ".join(overrides)
    details = "; ".join(
        f"{agent} ({harness}): {failure}" for agent, (harness, failure) in overrides.items()
    )
    uses_claude = any(harness == "claude-code" for harness, _ in overrides.values())
    claude_note = (
        " Claude Code keeps failIfUnavailable: true by default and may refuse to start."
        if uses_claude
        else ""
    )
    return (
        "WARNING: sandbox preflight failed and was overridden with --allow-unsandboxed "
        f"for {who}: {details}\n"
        f"  {who} will not run with proper sandboxing: commands may run outside the harness "
        "sandbox, behind only the harness permission gate, or not at all.\n"
        f"  {who} may not work at all: if the harness cannot run commands without its sandbox, "
        f"the agent cannot complete the run.{claude_note}\n"
        "  Fix the host instead: see docs/user-guide.md#linux-sandbox-grants and "
        "scripts/host-setup/ubuntu-24.04/install-bwrap-apparmor.sh."
    )


# Duplicated in worker_mcp.client because this launcher is standard-library only;
# test_worker_tools checks the bridge copy against this constant.
WORKER_TURN_RULE = (
    "Every reply must contain a tool call until await_assignment returns release: true. "
    "If you wait for CI or other work, wait in the foreground. Do not end your turn until "
    "await_assignment returns release: true."
)

ORCHESTRATOR_HUB_BOUNDARY = (
    "Use only the configured robomate MCP tools to reach the hub. Never read the hub's "
    "state or token directory. Do not substitute robomate's "
    "Python packages, hub HTTP or RPC, or CLI commands that require the hub token. If join "
    "or another required hub tool is unavailable, report the missing tools in your final "
    "message and end the turn. Do not search robomate's source, worktree binding, state "
    "or token paths for another way in."
)
ORCHESTRATOR_TURN_RULE = (
    "Do not end your turn until the workflow is done or the operator abandonment procedure "
    "calls for exit, unless a required hub tool is unavailable."
)
ORCHESTRATOR_KICKOFF = (
    "Then call get_state. If no run is live and work is queued, call start_workflow() "
    "with no statement."
)
ORCHESTRATOR_RESUME_RULE = "Do not initialize the workflow again or repeat completed work."

# The one prompt every automatic resume sends (#146). Fixed text: it names no
# state, snapshot, operator decision or approval, so it cannot be mistaken for
# one (#131).
CONTINUE_PROMPT = (
    "Your previous harness process exited before the workflow was done, and the "
    "launcher has resumed this same conversation. This message is a fixed "
    "continuation: it carries no operator decision, approval, or state. Replace "
    "your previous Alice bridge session by calling join with your configured "
    'name, role="orchestrator", takeover=true first. '
    f"{ORCHESTRATOR_KICKOFF} Reconcile using the returned orchestrator guide's "
    "On resume section. This "
    "replaces only your session; it grants no workflow authority. Keep an "
    "escalated or paused workflow as it is: escalation "
    "ends only through the operator's user_answered event. "
    f"{ORCHESTRATOR_RESUME_RULE} Continue the existing assignment. "
    f"{ORCHESTRATOR_TURN_RULE} {ORCHESTRATOR_HUB_BOUNDARY}"
)

_CODEX_ID = re.compile(r"session id:\s*([0-9a-fA-F][0-9a-fA-F-]{35})\b")
_CODEX_THREAD = re.compile(r'"thread_id"\s*:\s*"([0-9a-fA-F-]{36})"')
_OPENCODE_ID = re.compile(r'"sessionI[Dd]"\s*:\s*"(ses_[A-Za-z0-9]+)"')
_AGY_ID = re.compile(
    r'"(?:conversation_?[iI][dD]|conversationID|session_?[iI][dD]|sessionID)"\s*:\s*"([^"\s]{6,128})"'
)
# Devin's print output is the reply text alone, and a hub tool result relayed
# there can carry robomate's own session_id, so only the top level of its ATIF
# export and its own session list are trusted (#663, measured on 3000.18.2).
_DEVIN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,127}")
#: One ``devin list`` read, and how often and how many times a launch repeats it.
DEVIN_LIST_TIMEOUT_S = 10.0
DEVIN_CAPTURE_POLL_S = 2.0
DEVIN_CAPTURE_POLLS = 30


class Stop(Exception):
    """End the launcher with an exit code and a reason for the operator."""

    def __init__(self, code: int, reason: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Launch:
    argv: list[str]
    stdin: str | None


ProviderSignature = tuple[str, int, str, str | None, bool]


def clean_harness_line(line: str) -> str | None:
    """One harness output line as a quoted reason: terminal-safe, one line, bounded (#1069)."""

    text = re.sub(r"\s+", " ", strip_terminal_sequences(line)).strip()
    if not text:
        return None
    if len(text) > HARNESS_REASON_MAX_CHARS:
        text = text[: HARNESS_REASON_MAX_CHARS - 3] + "..."
    return text


#: Routine JSON lifecycle events that carry no harness reason (#1069 r1-2):
#: a ``step_finish`` after OpenCode's cancelled-input line must not replace it.
HARNESS_LIFECYCLE_EVENT_TYPES = frozenset(
    {"step_start", "step_finish", "thread.started", "turn.started", "turn.completed"}
)


def is_harness_lifecycle_line(line: str) -> bool:
    """Whether ``line`` is a routine harness lifecycle event, not a reason."""

    try:
        event = json.loads(line)
    except ValueError:
        return False
    kind = event.get("type") if isinstance(event, dict) else None
    # Only a string type can match; an unhashable JSON value (r2-1) is output,
    # and testing it against the frozenset would raise and end the relay.
    return isinstance(kind, str) and kind in HARNESS_LIFECYCLE_EVENT_TYPES


def provider_error(line: str, provider: str) -> tuple[str | None, ProviderSignature | None] | None:
    """Extract only the two known permanent OpenCode provider failures (1.x and 2.x)."""
    try:
        event = json.loads(line)
    except ValueError:
        return None
    try:
        if not isinstance(event, dict) or event.get("type") != "error":
            return None
        session = event.get("sessionID")
        session = session if isinstance(session, str) else None
        error = event["error"]
        if not isinstance(error, dict):
            return session, None
        if error.get("name") == "APIError" and isinstance(error.get("data"), dict):
            # OpenCode 1.x: error.name == "APIError" + error.data.{statusCode,isRetryable,...}.
            data = error["data"]
            status = data["statusCode"]
            retryable = data["isRetryable"]
            raw_body = data["responseBody"]
        elif isinstance(error.get("response"), dict) and "status" in error:
            # OpenCode 2.x shape: error.{type,status,response.body}.
            status = error["status"]
            retryable = error.get("isRetryable", False)
            raw_body = error["response"]["body"]
        else:
            return session, None
        body = raw_body if isinstance(raw_body, dict) else json.loads(raw_body)
        detail = body["error"]
        kind, code = detail["type"], detail.get("code")
        if (
            type(status) is not int
            or retryable is not False
            or not isinstance(kind, str)
            or (code is not None and not isinstance(code, str))
        ):
            return session, None
        if not (
            (status == 400 and kind == "invalid_request_error")
            or (status == 401 and kind == "authentication_error" and code == "api_key_expired")
        ):
            return session, None
        return session, (provider, status, kind, code, False)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None, None


def text_launch(harness: str, base: list[str], text: str, session_id: str) -> Launch:
    """The first launch with ``text`` as the prompt: one line, or Codex's standard input.

    agent-launcher.py sends the join line this way (#247): no prompt file.
    """

    if harness == "claude-code":
        # stream-json makes Claude Code print one JSON event per line as it
        # happens, so logs/<agent>.log follows the run; --verbose is required
        # with --print (checked with 2.1.332) (#770).
        return Launch(
            [
                *base,
                "--session-id",
                session_id,
                "--output-format",
                "stream-json",
                "--verbose",
                "-p",
                text,
            ],
            None,
        )
    if harness == "codex":
        # exec --json prints one event per line, so logs/<agent>.log can be
        # parsed reliably (#790); the prompt still arrives on standard input.
        return Launch([*base, "--json", "-"], text)
    if harness == "opencode":
        return Launch([*base, "--format", "json", text], None)
    if harness == "devin":
        return Launch([*base, "-p", text], None)
    return Launch([*base, "--output-format", "stream-json", "-p", text], None)


def resume_launch(harness: str, base: list[str], conversation: str, text: str) -> Launch:
    """A resume of ``conversation``; ``text`` is a one-line instruction or the continuation."""

    if harness == "claude-code":
        # Same streaming output as a first launch, for the same reason (#770).
        return Launch(
            [
                *base,
                "--resume",
                conversation,
                "--output-format",
                "stream-json",
                "--verbose",
                "-p",
                text,
            ],
            None,
        )
    if harness == "codex":
        # resume --json prints the same events as a start, including its
        # thread.started line (#790); the continuation stays on standard input.
        return Launch([*base, "resume", "--json", conversation, "-"], text)
    if harness == "opencode":
        return Launch([*base, "--format", "json", "--session", conversation, text], None)
    if harness == "devin":
        return Launch([*base, "--resume", conversation, "-p", text], None)
    return Launch(
        [*base, "--conversation", conversation, "--output-format", "stream-json", "-p", text],
        None,
    )


def conversation_in(harness: str, line: str) -> str | None:
    """The conversation ID a harness printed on ``line``, if any."""

    if harness == "codex":
        match = _CODEX_ID.search(line) or _CODEX_THREAD.search(line)
    elif harness == "opencode":
        match = _OPENCODE_ID.search(line)
    elif harness == "antigravity":
        match = _AGY_ID.search(line)
    else:
        return None
    return match.group(1) if match else None


def export_path(base: list[str]) -> Path | None:
    """The file a Devin ``--export PATH`` in ``base`` writes after each turn."""

    if "--export" not in base[:-1]:
        return None
    return Path(base[base.index("--export") + 1])


def exported_conversation(base: list[str]) -> str | None:
    """The session ID in the export a Devin launch wrote, if any."""

    path = export_path(base)
    if path is None:
        return None
    try:
        export = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    found = export.get("session_id") if isinstance(export, dict) else None
    return found if isinstance(found, str) and _DEVIN_ID.fullmatch(found) else None


def devin_sessions(
    argv: list[str], cwd: str | Path, environment: Mapping[str, str]
) -> set[str] | None:
    """The sessions Devin itself lists for ``cwd``, or ``None`` when it cannot say (#663).

    ``argv`` is a Devin launch; the words before its first flag are the program.
    """

    program = list(itertools.takewhile(lambda word: not word.startswith("-"), argv))
    try:
        listed = subprocess.run(
            [*program, "list", "--format", "json"],
            cwd=cwd,
            env=dict(environment),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=DEVIN_LIST_TIMEOUT_S,
            check=True,
        )
        rows = json.loads(listed.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if not isinstance(rows, list):
        return None
    here = Path(cwd).resolve()
    return {
        row["id"]
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("id"), str)
        and _DEVIN_ID.fullmatch(row["id"])
        and isinstance(row.get("working_directory"), str)
        and Path(row["working_directory"]).resolve() == here
    }


def devin_conversation(
    before: set[str] | None, argv: list[str], cwd: str | Path, environment: Mapping[str, str]
) -> str | None:
    """The one session created in ``cwd`` since ``before``; anything else is no capture."""

    if before is None:
        return None
    created = (devin_sessions(argv, cwd, environment) or set()) - before
    return created.pop() if len(created) == 1 else None


def log_session(path: Path, **fields: object) -> None:
    record = {"timestamp": datetime.now(UTC).isoformat(timespec="seconds"), **fields}
    with _JOURNAL_LOCK, path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, sort_keys=True) + "\n")


def safe_output_streams() -> None:
    """Configure only this launcher's streams; do not alter the child environment."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def say(message: str) -> None:
    print(f"agent-launcher: {message}", file=sys.stderr, flush=True)


def launch_environment(
    workdir: str | Path, environment: Mapping[str, str] | None = None
) -> dict[str, str]:
    """The environment of a process started in ``workdir``: PWD names it, no launcher venv.

    ``subprocess.Popen(cwd=...)`` changes the child's working directory but not an
    inherited ``PWD``, which some harnesses (opencode) use to choose their project.
    Strip the launcher's activation and uv recursion variables so the harness's
    own uv uses its worktree. Share PATH selection with the installer so a bridge
    the operator put on PATH remains available after a direct or single-uv launch.
    If the only PATH entries were uv's, remove ``PATH`` so the child
    falls back to the OS default search path instead of finding no commands.
    """

    result = dict(os.environ if environment is None else environment)
    path, _ = harness_path(result)
    if path is None:
        result.pop("PATH", None)
    else:
        result["PATH"] = path
    result.pop("VIRTUAL_ENV", None)
    result.pop("UV_RUN_RECURSION_DEPTH", None)
    result["PWD"] = str(Path(workdir).resolve())
    return result


def backoff_delay(initial_s: float, cap_s: float, failures_in_series: int) -> float:
    """The wait before the next resume: doubling from ``initial_s`` to ``cap_s`` (#158).

    Shared by Alice and all worker harnesses; standard library only.
    """
    if not initial_s > 0:
        return 0.0
    if failures_in_series >= 30:
        return cap_s
    return min(initial_s * (2.0**failures_in_series), cap_s)


def retry_at_iso(delay_s: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=max(0.0, delay_s))).isoformat(timespec="seconds")


# -- hub reads ------------------------------------------------------------------


class HubReader:
    """Bearer-only reads of the run hub; never an orchestrator session."""

    def __init__(self, url: str, token_file: Path) -> None:
        self.url = url.rstrip("/")
        self.token_file = token_file
        self.last_agents: list[dict[str, Any]] = []
        #: The workflow dict the last successful read returned, for the
        #: #1043 progress fingerprint; None before any read and when the hub
        #: names no workflow.
        self.last_workflow: dict[str, Any] | None = None
        #: The open tasks the last successful read named (#1043 fingerprint).
        self.last_tasks: list[dict[str, Any]] = []
        #: Active operator notices the last status read named (#1160).
        self.last_notices: list[dict[str, Any]] = []

    def call(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        token = self.token_file.read_text(encoding="utf-8").strip()
        request = urllib.request.Request(
            f"{self.url}/rpc",
            data=json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": method, "params": dict(params or {})}
            ).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=HUB_TIMEOUT_S) as response:
            body = json.load(response)
        if not isinstance(body, dict) or not isinstance(body.get("result"), dict):
            raise ValueError(f"malformed {method} response")
        result: dict[str, Any] = body["result"]
        return result

    def read(self) -> tuple[str, dict[str, Any] | None]:
        """The hub ID and the workflow (``id``, ``status``, ``run_id`` when the hub
        names one), or None before initialization."""

        info = self.call("hub.info")
        hub_id = info.get("hub_id")
        if not isinstance(hub_id, str) or not hub_id:
            raise ValueError("hub.info names no hub_id")
        status = self.call("hub.status")
        agents = status.get("agents")
        self.last_agents = (
            [a for a in agents if isinstance(a, dict)] if isinstance(agents, list) else []
        )
        tasks = status.get("tasks")
        self.last_tasks = (
            [t for t in tasks if isinstance(t, dict)] if isinstance(tasks, list) else []
        )
        notices = status.get("operator_notices")
        self.last_notices = (
            [n for n in notices if isinstance(n, dict)] if isinstance(notices, list) else []
        )
        workflow = status.get("workflow")
        if workflow is None:
            self.last_workflow = None
            return hub_id, None
        if (
            not isinstance(workflow, dict)
            or not isinstance(workflow.get("id"), str)
            or workflow.get("status")
            not in ("active", "paused", "escalated", "done", "queued", "abandoned")
        ):
            raise ValueError("hub.status has a malformed workflow")
        found = {"id": workflow["id"], "status": workflow["status"]}
        if isinstance(workflow.get("run_id"), str) and workflow["run_id"]:
            found["run_id"] = workflow["run_id"]
        abandoned = status.get("latest_abandoned_run")
        if isinstance(abandoned, dict):
            found["latest_abandoned_run"] = abandoned
            if workflow["status"] == "abandoned":
                found["on_done"] = abandoned.get("on_done", "release")
        self.last_workflow = found
        return hub_id, found


def terminal_for_launcher(workflow: dict[str, Any]) -> bool:
    status = workflow["status"]
    return status == "done" or (
        status == "abandoned"
        and (
            bool(workflow.get("successor"))
            or (workflow.get("on_done") != "standby" and not workflow.get("queued"))
        )
    )


class Launcher:
    agent = "alice"
    continue_prompt = CONTINUE_PROMPT
    #: Whether recovery treats this agent as the orchestrator; None decides by name.
    orchestrator: bool | None = None

    def __init__(self, args: argparse.Namespace, reader: HubReader | None = None) -> None:
        self.args = args
        self.reader = reader or HubReader(args.hub_url, args.token_file)
        self.harness: str = args.harness
        self.base = [shutil.which(args.command[0]) or args.command[0], *args.command[1:]]
        self.hub_id: str | None = None
        self.workflow_id: str | None = None
        self.conversation: str | None = None
        self.child: subprocess.Popen[str] | None = None
        self.child_job: HarnessJob | None = None
        self._child_subreaper: contextlib.ExitStack | None = None
        self._child_descendants: dict[int, str] = {}
        self.stopped_tree: dict[str, object] = {}
        self.child_exit_at: str | None = None
        self.last_exit_code: int | None = None
        self.pending_launch: tuple[str, dict[str, Any]] | None = None
        self.interrupted = False
        self.resumes = 0
        self.resume_deadline: float | None = None
        self.provider_observation: list[tuple[str | None, ProviderSignature | None]] | None = None
        self.last_harness_output: str | None = None
        """The last relayed harness output line, cleaned (#1069)."""
        self.stop_noted = False
        self.fast_exit_notice_active = False
        self.launch_progress_before: str | None = None
        self._notice_progress_check_at: float | None = None
        self._notice_clear_attempt_at: float | None = None

    def resume_name(self) -> str:
        raise NotImplementedError

    def start_name(self) -> str:
        raise NotImplementedError

    def first_launch(self) -> Launch:
        raise NotImplementedError

    def manual_resume_text(self) -> str:
        raise NotImplementedError

    def log(self, event: str, **fields: object) -> None:
        log_session(
            self.args.sessions,
            agent=self.agent,
            harness=self.harness,
            event=event,
            conversation_id=self.conversation,
            hub_id=self.hub_id,
            workflow_id=self.workflow_id,
            **fields,
        )

    # -- reading the hub ----------------------------------------------------------

    def read_hub(self) -> dict[str, Any] | None:
        """Read the pinned hub and workflow, retrying boundedly; stop on failure."""

        problem = ""
        for attempt in range(1, self.args.read_retries + 1):
            if self.interrupted:
                raise Stop(EXIT_INTERRUPTED, "interrupted", "interrupted")
            try:
                hub_id, workflow = self.reader.read()
            except (OSError, urllib.error.URLError, ValueError) as exc:
                problem = f"hub unreadable: {exc}"
            else:
                if self.hub_id is not None and hub_id != self.hub_id:
                    problem = f"hub {hub_id} is not the pinned hub {self.hub_id}"
                elif (
                    self.workflow_id is not None
                    and workflow is not None
                    and workflow["status"] == "queued"
                    and (abandoned := workflow.get("latest_abandoned_run"))
                    and abandoned.get("workflow_id") == self.workflow_id
                ):
                    # The retired workflow still owns this launcher. Alice can
                    # resume it long enough to activate the queued successor.
                    return abandoned | {
                        "id": self.workflow_id,
                        "queued": True,
                        "agent": workflow.get("agent"),
                    }
                elif (
                    self.workflow_id is not None
                    and workflow is not None
                    and workflow["id"] != self.workflow_id
                    and self.workflow_moved_on(workflow)
                ):
                    # This hub runs one live workflow at a time, so a different
                    # live one means the pinned workflow ended and a queued run
                    # was activated. Report that end; never adopt the successor.
                    abandoned = workflow.get("latest_abandoned_run") or {}
                    previous_status = (
                        "abandoned" if abandoned.get("workflow_id") == self.workflow_id else "done"
                    )
                    return {
                        "id": self.workflow_id,
                        "status": previous_status,
                        "run_id": getattr(self, "run_id", None),
                        "successor": workflow["id"],
                        "successor_run_id": workflow.get("run_id"),
                        "agent": workflow.get("agent"),
                    }
                elif (
                    self.workflow_id is not None
                    and workflow is not None
                    and workflow["id"] != self.workflow_id
                ):
                    problem = (
                        f"workflow {workflow['id']} is not the pinned workflow {self.workflow_id}"
                    )
                elif self.workflow_id is not None and workflow is None:
                    problem = f"the pinned workflow {self.workflow_id} has disappeared"
                else:
                    self.hub_id = hub_id
                    if workflow is not None:
                        self.workflow_id = workflow["id"]
                    return workflow
            say(f"read {attempt}/{self.args.read_retries} failed: {problem}")
            if attempt < self.args.read_retries:
                self.sleep(self.args.read_retry_delay_s)
        raise Stop(
            EXIT_HUB_UNREADABLE,
            "hub_unreadable",
            f"{problem}. Not guessing the workflow's state and not launching again. Check "
            f"`robomate status` in the target repository, then resume by hand with "
            f"{self.resume_name()} and conversation {self.conversation or '(unknown)'}.",
        )

    def refresh_workflow_id_best_effort(self) -> None:
        """Pin a workflow that appeared while the child ran (#223).

        Best-effort only for the exit row, and only when no workflow is pinned
        yet, so steady-state runs add no extra hub reads: a dead hub leaves
        previous IDs for resumable(). Never adopts another hub's workflow.
        """

        if self.workflow_id is not None:
            return
        try:
            fresh_hub, fresh = self.reader.read()
        except (OSError, ValueError, urllib.error.URLError):
            return
        if fresh is not None and (self.hub_id is None or fresh_hub == self.hub_id):
            if self.hub_id is None:
                self.hub_id = fresh_hub
            self.workflow_id = fresh["id"]

    def hub_progress_fingerprint(self) -> str:
        """A fingerprint of the hub-visible state a harness run can advance (#1043).

        Built only from the pinned reads the launcher already makes: the
        workflow's id, status and run, the open tasks' ids, roles, assignees
        and states, and this agent's held task and latest progress note.
        Heartbeats, call timestamps and other volatile activity are excluded,
        so merely joining or calling the hub again is not progress. Two
        fingerprints taken just before a launch and just after its exit
        differ exactly when the run changed something durable on the hub.
        """

        workflow = getattr(self.reader, "last_workflow", None)
        flow = (
            {}
            if not isinstance(workflow, dict)
            else {
                "id": workflow.get("id"),
                "status": workflow.get("status"),
                "run_id": workflow.get("run_id"),
            }
        )
        # An absent agent and a present agent with no task or progress note
        # contribute the same fields (r1-1): a fresh join alone is not progress.
        own: dict[str, Any] = {
            "current_task": None,
            "last_progress_at": None,
            "latest_note": None,
        }
        for entry in getattr(self.reader, "last_agents", ()) or ():
            if isinstance(entry, dict) and entry.get("name") == self.agent:
                own = {
                    "current_task": entry.get("current_task"),
                    "last_progress_at": entry.get("last_progress_at"),
                    "latest_note": entry.get("latest_note"),
                }
                break
        tasks = [
            {
                "id": task.get("id"),
                "role": task.get("role"),
                "assignee": task.get("assignee"),
                "state": task.get("state"),
                "workflow_id": task.get("workflow_id"),
            }
            for task in (getattr(self.reader, "last_tasks", ()) or ())
            if isinstance(task, dict)
        ]
        return json.dumps(
            {"workflow": flow, "agent": own, "tasks": tasks},
            sort_keys=True,
            default=str,
        )

    def hub_has_fast_exit_notice(self) -> bool:
        """Whether the last hub status read named an active fast-exit notice here."""

        return any(
            isinstance(notice, dict)
            and notice.get("agent") == self.agent
            and notice.get("kind") == FAST_EXIT_NOTICE_KIND
            and notice.get("workflow_id", self.workflow_id) == self.workflow_id
            for notice in (getattr(self.reader, "last_notices", None) or ())
        )

    def raise_fast_exit_notice(self, exit_code: int, attempts: int, next_retry_at: str) -> None:
        """Raise or update the one hub operator notice for a fast-exit loop (#1160)."""

        if self.workflow_id is None:
            return
        reason = self.harness_reason(exit_code)
        params = {
            "workflow_id": self.workflow_id,
            "agent": self.agent,
            "kind": FAST_EXIT_NOTICE_KIND,
            "exit_code": exit_code,
            "last_harness_error": reason,
            "attempts": attempts,
            "next_retry_at": next_retry_at,
        }
        try:
            self.reader.call("hub.raise_operator_notice", params)
        except (OSError, urllib.error.URLError, ValueError) as exc:
            self.log("fast_exit_notice_failed", error=type(exc).__name__)
            say(f"could not raise the fast-exit operator notice on the hub: {exc}")
            return
        self.fast_exit_notice_active = True
        self.log(
            "fast_exit_notice",
            exit_code=exit_code,
            attempts=attempts,
            next_retry_at=next_retry_at,
            last_harness_error=reason,
        )

    def clear_fast_exit_notice_if_present(self, *, reason: str = FAST_EXIT_CLEAR_RECOVERED) -> None:
        """Clear this agent's active fast-exit notice, naming why (#1160)."""

        if self.workflow_id is None:
            return
        if not (self.fast_exit_notice_active or self.hub_has_fast_exit_notice()):
            return
        params = {
            "workflow_id": self.workflow_id,
            "agent": self.agent,
            "kind": FAST_EXIT_NOTICE_KIND,
            "reason": reason,
        }
        try:
            result = self.reader.call("hub.clear_operator_notice", params)
        except (OSError, urllib.error.URLError, ValueError) as exc:
            self.log("fast_exit_notice_clear_failed", error=type(exc).__name__)
            return
        self.fast_exit_notice_active = False
        notices = getattr(self.reader, "last_notices", None)
        if isinstance(notices, list):
            self.reader.last_notices = [
                notice
                for notice in notices
                if not (
                    isinstance(notice, dict)
                    and notice.get("agent") == self.agent
                    and notice.get("kind") == FAST_EXIT_NOTICE_KIND
                    and notice.get("workflow_id", self.workflow_id) == self.workflow_id
                )
            ]
        if isinstance(result, dict) and result.get("cleared"):
            if reason == FAST_EXIT_CLEAR_RECOVERED:
                self.log("fast_exit_recovered")
                say("the fast-exit loop recovered; cleared the operator notice")
            else:
                self.log("fast_exit_stopped", clear_reason=reason)
                say("launcher stopped; cleared the fast-exit operator notice")

    def hub_progress_since(self, progress_before: str) -> bool:
        """Best-effort pinned status read: True when the hub progress advanced (#1160)."""

        try:
            hub_id, workflow = self.reader.read()
        except (OSError, urllib.error.URLError, ValueError):
            return False
        if self.hub_id is not None and hub_id != self.hub_id:
            return False
        if self.workflow_id is not None and (
            workflow is None or workflow["id"] != self.workflow_id
        ):
            return False
        return self.hub_progress_fingerprint() != progress_before

    def retry_running_recovery_clear(self, now: float) -> bool:
        """Attempt the running-recovery clear at most once per retry interval."""

        if (
            self._notice_clear_attempt_at is not None
            and now - self._notice_clear_attempt_at < NOTICE_CLEAR_RETRY_S
        ):
            return True
        self._notice_clear_attempt_at = now
        self.clear_fast_exit_notice_if_present()
        return self.fast_exit_notice_active or self.hub_has_fast_exit_notice()

    def watch_running_recovery(self, run_started: float, progress_before: str) -> bool:
        """Clear an active fast-exit notice once the running child recovers (#1160).

        A resumed run longer than ``fast_exit_max_s`` is no longer a fast exit,
        and hub-visible progress also proves recovery. Returns whether the
        notice is still being watched.
        """

        if not (self.fast_exit_notice_active or self.hub_has_fast_exit_notice()):
            return False
        now = time.monotonic()
        fast_exit_max_s = float(getattr(self.args, "fast_exit_max_s", DEFAULT_FAST_EXIT_MAX_S))
        if fast_exit_max_s > 0 and now - run_started >= fast_exit_max_s:
            return self.retry_running_recovery_clear(now)
        if (
            self._notice_progress_check_at is not None
            and now - self._notice_progress_check_at < NOTICE_PROGRESS_POLL_S
        ):
            return True
        self._notice_progress_check_at = now
        if self.hub_progress_since(progress_before):
            return self.retry_running_recovery_clear(now)
        return True

    def sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while not self.interrupted and time.monotonic() < deadline:
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        if self.interrupted:
            raise Stop(EXIT_INTERRUPTED, "interrupted", "interrupted")

    # -- running the harness ------------------------------------------------------

    def launch_fields(self, action: str, resumes: int, launch_id: str) -> dict[str, Any]:
        """A launch row's fields, kept aside so an interrupt cannot lose the row (#534).

        ``run_child`` clears ``pending_launch`` after the row is written; the
        KeyboardInterrupt fallback writes it if the interrupt landed first.
        """

        fields: dict[str, Any] = {
            "resumes": resumes,
            "pid": self.child.pid if self.child is not None else None,
            "launcher_pid": os.getpid(),
        }
        self.pending_launch = (action, fields)
        # A later `stop` compares this with the live process name (#534, #176).
        if self.child is not None:
            fields["process"] = process_identity(self.child.pid)
            fields.update(harness_tree_fields(self.child, self.child_job))
            if os.name != "nt":
                fields["group_marker"] = launch_id
                fields["process_start"] = boot_scoped_identity(
                    posix_process_identity(self.child.pid)
                )
        if self.harness == "opencode":
            fields["launch_id"] = launch_id
        return fields

    def run_child(self, launch: Launch, action: str, resumes: int) -> int:
        """Run one harness process, relaying its output and watching for its conversation ID.

        The child's PID is logged with the launch, so an operator can signal
        that one process (#144's stall check, #146's exit check) and no other.
        """

        if self.interrupted:
            raise Stop(EXIT_INTERRUPTED, "interrupted", "interrupted")

        run_started = time.monotonic()
        progress_before = self.launch_progress_before
        self._notice_progress_check_at = None
        self._notice_clear_attempt_at = None
        launch_id = uuid.uuid4().hex
        self.resumes = resumes
        cwd = Path(getattr(self.args, "cwd", None) or Path.cwd()).resolve()
        environment = launch_environment(cwd, getattr(self.args, "env", None))
        argv = launch.argv
        if self.harness == "claude-code" and "--permission-prompts" not in argv:
            version = environment.get("HUB_HARNESS_VERSION", "")
            match = re.search(r"(\d+)\.(\d+)\.(\d+)", version)
            # 2.1.325 is the first version verified by #517. Older/unknown
            # versions retain their supported argv rather than receiving a new flag.
            if match and tuple(map(int, match.groups())) >= (2, 1, 325):
                position = argv.index("-p") if "-p" in argv else len(argv)
                argv = [*argv[:position], "--permission-prompts", "none", *argv[position:]]
        if self.harness == "opencode":
            from opencode_headless import prepare
            from permission_trace import PermissionTrace

            argv, environment = prepare(
                argv,
                environment,
                cwd,
                self.args.sessions,
                lane_tmp=getattr(getattr(self.args, "identity", None), "lane_tmp", None),
                uv_cache=getattr(getattr(self.args, "identity", None), "uv_cache", None),
                token_file=self.args.token_file,
            )
            trace_path = self.args.sessions.with_name(f"permission-{launch_id}.jsonl")
            environment["ROBOMATE_PERMISSION_EVENTS"] = str(trace_path)
            environment["ROBOMATE_PERMISSION_LAUNCH"] = launch_id
            trace = None
            try:
                trace_path.touch(mode=0o600, exist_ok=False)
                trace = PermissionTrace(trace_path, launch_id)
            except OSError:
                say("permission trace creation failed; local permission observation unavailable")
        devin_capture = self.harness == "devin" and self.conversation is None
        devin_before = devin_sessions(argv, cwd, environment) if devin_capture else None
        if os.name != "nt":
            environment[HARNESS_GROUP_ENV] = launch_id
        self.stopped_tree = {}
        self._child_descendants = {}
        with contextlib.ExitStack() as startup:
            subreaper = startup.enter_context(harness_subreaper())
            self.child, self.child_job = start_harness(
                argv,
                stdin=subprocess.PIPE if launch.stdin is not None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                # agent-launcher.py runs the harness in the agent's worktree (#247);
                cwd=cwd,
                # agent-launcher.py hands every joining child its hub selection (#247 r1-3).
                env=environment,
            )
            if subreaper:
                self._child_subreaper = startup.pop_all()
        self.log(
            action,
            **self.launch_fields(action, resumes, launch_id),
        )
        self.pending_launch = None
        if self.interrupted:
            # A signal that landed just before this launch.
            self.stop_child(wait=False)
        say(
            f"{action} ({self.harness}) pid {self.child.pid},"
            f" conversation {self.conversation or 'pending'}; launcher pid {os.getpid()}"
        )
        if launch.stdin is not None:
            threading.Thread(
                target=_feed, args=(self.child.stdin, launch.stdin), daemon=True
            ).start()
        # The output is relayed on its own thread and the child's exit is
        # awaited here, so a descendant that inherited the pipe (a bridge, a
        # shell) cannot hold recovery up after the harness itself exits.
        observation: list[tuple[str | None, ProviderSignature | None]] = []
        self.provider_observation = None
        self.last_harness_output = None
        child_exited = threading.Event()
        watcher: threading.Thread | None = None
        if devin_before is not None:
            watcher = threading.Thread(
                target=self.watch_devin_sessions,
                args=(devin_before, argv, cwd, environment, child_exited),
                daemon=True,
            )
            watcher.start()
        relay = threading.Thread(
            target=self.relay, args=(self.child.stdout, observation), daemon=True
        )
        relay.start()
        watch_notice = False
        if isinstance(progress_before, str):
            watch_notice = self.fast_exit_notice_active or self.hub_has_fast_exit_notice()
        if self.harness == "opencode" and trace is not None:
            from agent_hub_common.launcher_observations import ObservationPublisher

            status_dir = Path(
                environment.get("ROBOMATE_PERMISSION_STATUS_DIR", self.args.sessions.parent)
            )
            previous: list[dict[str, Any]] = []
            publisher = ObservationPublisher(status_dir, self.agent, say)
            trace_failed = False
            try:
                while True:
                    try:
                        trace.read()
                        pending = [
                            row
                            for (session, _), row in trace.pending.items()
                            if session == self.conversation
                        ]
                        if pending != previous:
                            if pending and self.workflow_id is None:
                                # Alice can create the workflow after her first
                                # child starts. Correlate that run before exposing
                                # a diagnosis, without changing hub activity.
                                self.refresh_workflow_id_best_effort()
                            self.log("permission_observation", launch_id=launch_id, pending=pending)
                            previous = pending
                        publisher.publish(
                            {
                                "hub_id": self.hub_id,
                                "workflow_id": self.workflow_id,
                                "launch_id": launch_id,
                                "session": self.conversation,
                                "journal": str(self.args.sessions),
                                "pid": self.child.pid,
                                "pending": pending,
                            },
                        )
                        trace_failed = False
                    except (OSError, ValueError) as exc:
                        if not trace_failed:
                            say(f"permission trace unavailable: {type(exc).__name__}")
                        trace_failed = True
                    try:
                        code = self.child.wait(timeout=NOTICE_WATCH_POLL_S if watch_notice else 0.2)
                        break
                    except subprocess.TimeoutExpired:
                        if watch_notice and isinstance(progress_before, str):
                            watch_notice = self.watch_running_recovery(run_started, progress_before)
            finally:
                try:
                    if previous:
                        self.log("permission_observation", launch_id=launch_id, pending=[])
                finally:
                    publisher.close()
                    try:
                        trace_path.unlink(missing_ok=True)
                    except OSError:
                        say("permission trace cleanup failed")
        elif watch_notice and isinstance(progress_before, str):
            while True:
                try:
                    code = self.child.wait(timeout=NOTICE_WATCH_POLL_S)
                    break
                except subprocess.TimeoutExpired:
                    watch_notice = self.watch_running_recovery(run_started, progress_before)
        else:
            code = wait_for_harness(self.child)
        if isinstance(progress_before, str) and (
            self.fast_exit_notice_active or self.hub_has_fast_exit_notice()
        ):
            self.watch_running_recovery(run_started, progress_before)
        self.child_exit_at = datetime.now(UTC).isoformat(timespec="seconds")
        self.last_exit_code = code
        self.finish_child()
        relay.join(RELAY_GRACE_S)
        if not relay.is_alive():
            self.provider_observation = list(observation)
        child_exited.set()
        if watcher is not None:
            watcher.join(DEVIN_LIST_TIMEOUT_S)
        if self.conversation is None and self.harness == "devin":
            # Devin writes its export only when a turn ends, so a stopped or
            # crashed turn is found in its session list instead (#663).
            found = exported_conversation(self.base) or devin_conversation(
                devin_before, argv, cwd, environment
            )
            if found is not None:
                self.record_conversation(found)
        return code

    def record_conversation(self, found: str) -> None:
        self.conversation = found
        self.log("conversation")
        with contextlib.suppress(OSError, UnicodeError):
            say(f"conversation {found}")

    def watch_devin_sessions(
        self,
        before: set[str],
        argv: list[str],
        cwd: Path,
        environment: Mapping[str, str],
        child_exited: threading.Event,
    ) -> None:
        """Record a new Devin session while its first turn runs (#663).

        The turn of a joined agent lasts the whole run, and the ID must
        outlive a launcher that is killed with it.
        """

        for _ in range(DEVIN_CAPTURE_POLLS):
            if child_exited.wait(DEVIN_CAPTURE_POLL_S):
                return
            found = devin_conversation(before, argv, cwd, environment)
            if found is not None:
                self.record_conversation(found)
                return

    def relay(
        self,
        stream: TextIO | None,
        observation: list[tuple[str | None, ProviderSignature | None]],
    ) -> None:
        """Copy the harness's output through, noting its conversation ID once."""

        if stream is None:
            return
        try:
            self._relay_lines(stream, observation)
        except Exception as exc:
            with contextlib.suppress(OSError, UnicodeError):
                say(f"output relay ended unexpectedly: {type(exc).__name__}: {exc}")

    def _relay_lines(
        self, stream: TextIO, observation: list[tuple[str | None, ProviderSignature | None]]
    ) -> None:
        output_failed = False
        for line in stream:
            try:
                sys.stdout.write(line)
                sys.stdout.flush()
            except (UnicodeEncodeError, OSError) as exc:
                if not output_failed:
                    with contextlib.suppress(OSError, UnicodeError):
                        say(f"output relay could not write a line: {type(exc).__name__}")
                    output_failed = True
            # A hand resume's run log (#791): one whole line, so another
            # append-mode writer such as start-run.py cannot split it.
            run_log = getattr(getattr(self, "args", None), "run_log", None)
            if run_log is not None:
                run_log.write(line)
            cleaned = clean_harness_line(line)
            if cleaned is not None and not is_harness_lifecycle_line(line):
                self.last_harness_output = cleaned
            if self.harness == "opencode":
                provider = "unknown"
                if "--model" in self.base[:-1]:
                    model = self.base[self.base.index("--model") + 1]
                    if "/" in model and model.split("/", 1)[0]:
                        provider = model.split("/", 1)[0]
                event = provider_error(line, provider)
                if event is not None:
                    observation.append(event)
            if self.conversation is None:
                found = conversation_in(self.harness, line)
                if found is not None:
                    self.record_conversation(found)

    def stop_child(self, *, wait: bool) -> None:
        """Terminate this launcher's own harness child, killing it after 10 s.

        From a signal handler `wait` is False: the main thread may be inside
        that child's `wait()` already, which a second `wait()` would deadlock;
        it returns once the child exits, and a timer kills a child that
        ignores the terminate.
        """

        child = self.child
        if child is None:
            return
        if child.poll() is None:
            if self.child_job is not None:
                self.child_job.terminate()
            else:
                # Walk parent links before signalling the group so descendants
                # in their own session/process group (setsid) are captured
                # before the leader exits and reparents them (#879).
                for pid, identity in collect_descendants(child.pid).items():
                    self._child_descendants.setdefault(pid, identity)
                signal_harness_group(child.pid, signal.SIGTERM)
                # Second walk narrows the window for a descendant that forked
                # or daemonized between the first walk and the signal (#879).
                expand_descendants(
                    self._child_descendants,
                    root_pid=child.pid if child.poll() is None else None,
                )
                signal_verified_descendants(self._child_descendants, signal.SIGTERM)
                if not wait:
                    # Escalate on the original child handle. The main thread
                    # cleans up the rest of the group after the child exits.
                    timer = threading.Timer(CHILD_KILL_AFTER_S, _kill_if_running, args=(child,))
                    timer.daemon = True
                    timer.start()
        if wait:
            try:
                child.wait(timeout=CHILD_KILL_AFTER_S)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            self.finish_child()

    def finish_child(self) -> None:
        """Clean up descendants before logging the exit or starting a new attempt."""
        child = self.child
        if child is None:
            return
        job = self.child_job
        descendants = self._child_descendants
        self._child_descendants = {}
        self.stopped_tree = harness_tree_fields(child, job)
        self.child = None
        self.child_job = None
        subreaper = self._child_subreaper
        self._child_subreaper = None
        with subreaper or contextlib.nullcontext():
            try:
                if job is not None:
                    job.close()
                elif os.name != "nt":
                    finish_harness_group(child.pid)
                    terminate_descendants(descendants)
            finally:
                if subreaper is not None:
                    finish_adopted_children()

    def interrupt(self, *_: object) -> None:
        """SIGTERM (and, on POSIX, SIGINT/SIGHUP): stop the child and launch nothing more."""

        self.interrupted = True
        self.stop_child(wait=False)

    def reap_interrupted(self) -> int | None:
        """Stop and reap the child an exception-based KeyboardInterrupt found.

        This is the fallback for an interrupt raised as an exception instead of
        delivered to ``interrupt``: Windows Ctrl-C and
        ``_thread.interrupt_main()``. Returns None when no child was running,
        so no exit row is needed.
        """

        child = self.child
        if child is None:
            return None
        self.stop_child(wait=True)
        self.child_exit_at = datetime.now(UTC).isoformat(timespec="seconds")
        return child.returncode

    def log_interrupted_exit(self, code: int) -> None:
        """Record the interrupted child's exit row when the loop did not (#534)."""

        if not launch_without_exit(self.args.sessions):
            return
        self.log(
            "exit",
            resumes=self.resumes,
            exit_code=code,
            exited_at=self.child_exit_at,
            **self.stopped_tree,
        )

    def interrupted_fallback(self) -> None:
        """Keep an interrupted child's exit row before the launcher stops with 130.

        A handler-driven interrupt writes the row in ``run()``; this covers the
        exception path, where a Windows Ctrl-C or ``_thread.interrupt_main``
        skips the loop (and, for a joined launcher, its join scan).
        """

        self.interrupted = True
        if self.pending_launch is not None:
            action, fields = self.pending_launch
            if not launch_recorded(self.args.sessions, fields):
                self.log(action, **fields)
            self.pending_launch = None
        code = self.reap_interrupted()
        if (
            code is None
            and self.last_exit_code is not None
            and launch_without_exit(self.args.sessions)
        ):
            # The child was reaped but the loop had not logged its exit yet.
            code = self.last_exit_code
        if code is not None:
            self.log_interrupted_exit(code)
            self.last_exit_code = None

    def harness_reason(self, exit_code: int | None = None) -> str | None:
        """The harness's own reason for a nonzero exit, when one is available (#1069).

        A single structured provider signature wins; otherwise the harness's
        last output line is quoted. A clean exit has no reason to surface.
        """

        code = exit_code if exit_code is not None else self.last_exit_code
        if not code:
            return None
        signatures = {
            signature for _, signature in (self.provider_observation or []) if signature is not None
        }
        if len(signatures) == 1:
            _provider, status, kind, detail, _retryable = next(iter(signatures))
            # The accepted HTTP 400 code is any string, so the structured
            # reason gets the same one-line cleaning and bound (r1-1).
            return clean_harness_line(
                " ".join(part for part in (f"provider error {status} {kind}", detail) if part)
            )
        return self.last_harness_output

    def terminal_harness_fields(self, exit_code: int | None = None) -> dict[str, object]:
        """Stop-row fields distinguishing the hub outcome from the harness exit (#1069)."""

        code = exit_code if exit_code is not None else self.last_exit_code
        if code is None:
            return {}
        fields: dict[str, object] = {"harness_exit_code": code}
        reason = self.harness_reason(code)
        if reason is not None:
            fields["harness_reason"] = reason
        return fields

    def terminal_harness_note(
        self, exit_code: int | None = None, harness_reason: str | None = None
    ) -> str:
        """The operator sentence for a nonzero harness exit at a terminal outcome (#1069)."""

        code = exit_code if exit_code is not None else self.last_exit_code
        if not code:
            return ""
        reason = harness_reason if harness_reason is not None else self.harness_reason(code)
        detail = f" ({reason})" if reason else ""
        return (
            f" The harness exited {code}{detail}; that nonzero harness exit is preserved "
            "separately and does not change the hub outcome above."
        )

    def resumable(self, exit_code: int, resumes: int) -> str:
        """Read the pinned hub and return "done" or "resume"; stop for anything else."""

        workflow = self.read_hub()
        if workflow is None:
            raise Stop(
                EXIT_CANNOT_RESUME,
                "no_workflow",
                f"the harness exited (code {exit_code}) before initializing the workflow. "
                "Not replaying the kickoff prompt. Inspect the harness output, then rerun "
                f"{self.start_name()} if nothing was done, or resume by hand.",
            )
        status = workflow["status"]
        if terminal_for_launcher(workflow):
            self.clear_fast_exit_notice_if_present(reason=FAST_EXIT_CLEAR_STOPPED)
            self.log(
                "stop",
                reason=status,
                workflow_status=status,
                resumes=resumes,
                **self.terminal_harness_fields(exit_code),
            )
            say(f"workflow {status} after {resumes} automatic resume(s)")
            self.announce_stop(
                status,
                workflow,
                harness_exit_code=exit_code,
                harness_reason=self.harness_reason(exit_code),
            )
            return "done"
        if self.conversation is None:
            raise Stop(
                EXIT_CANNOT_RESUME,
                "no_conversation",
                f"the harness exited (code {exit_code}) without printing its conversation "
                "ID, so there is nothing exact to resume. Find it in the harness's session "
                f"list and resume by hand with {self.resume_name()}.",
            )
        if status == "paused":
            raise Stop(
                EXIT_PAUSED,
                "paused",
                f"the workflow is paused; not restarting Alice while it is. Resume by hand "
                f"with {self.resume_name()} {self.conversation} when the operator is ready.",
            )
        if self.args.max_resumes is not None and resumes >= self.args.max_resumes:
            raise Stop(
                EXIT_RESUMES_SPENT,
                "resumes_spent",
                f"the harness exited (code {exit_code}) with the workflow {status} and the "
                f"{self.args.max_resumes} automatic resume(s) are spent. Run "
                f"{self.resume_name()} with no arguments to capture the snapshot and "
                "prepare recovery automatically; follow its prerequisite recommendations. "
                "(docs/development/agent-recovery.md).",
            )
        return "resume"

    def before_launch(self, resumes: int) -> bool:
        """Return False if a worker was released while waiting for its predecessor."""
        return True

    def stopped_note(
        self,
        reason: str,
        workflow: dict[str, Any] | None,
        *,
        harness_exit_code: int | None = None,
        harness_reason: str | None = None,
    ) -> str | None:
        """What the operator should do now that supervision has ended (per workflow)."""
        return None

    def workflow_moved_on(self, workflow: dict[str, Any] | None) -> bool:
        """Whether a different live workflow means the pinned one ended (#660)."""
        return False

    def announce_stop(
        self,
        reason: str,
        workflow: dict[str, Any] | None,
        *,
        harness_exit_code: int | None = None,
        harness_reason: str | None = None,
    ) -> None:
        """Print the stop/relaunch guidance once for a terminal outcome."""
        if self.stop_noted:
            return
        if harness_exit_code is None:
            harness_exit_code = self.last_exit_code
            if harness_exit_code is not None and harness_reason is None:
                harness_reason = self.harness_reason(harness_exit_code)
        note = self.stopped_note(
            reason, workflow, harness_exit_code=harness_exit_code, harness_reason=harness_reason
        )
        if note:
            self.stop_noted = True
            say(note)

    def run(self) -> int:
        try:
            return self._run()
        finally:
            # Every launcher exit, including a Stop for a cap, spent budget or
            # interruption, clears an active fast-exit notice (#1160 r1-2).
            self.clear_fast_exit_notice_if_present(reason=FAST_EXIT_CLEAR_STOPPED)

    def _run(self) -> int:
        if self.args.recover:
            from agent_recovery import prepare

            self.conversation, _ = prepare(
                self.args, self.reader, self.agent, orchestrator=self.orchestrator
            )
            self.args.resume_session = self.conversation
            # Saved pins survive a new launcher process, including its first read.
            from agent_recovery import pin, records

            saved = records(self.args.sessions, self.agent, self.harness)
            saved = [r for r in saved if r.get("conversation_id") in (None, self.conversation)]
            self.hub_id = pin(saved, "hub_id", self.args.hub_id)
            self.workflow_id = pin(saved, "workflow_id", self.args.workflow_id)
        manual = self.args.resume_session is not None
        workflow = self.read_hub()
        if manual:
            if workflow is None:
                raise Stop(
                    EXIT_CANNOT_RESUME,
                    "no_workflow",
                    "the hub has no workflow, so there is nothing to resume; run "
                    f"{self.start_name()} for a new workflow",
                )
            if terminal_for_launcher(workflow):
                status = workflow["status"]
                self.clear_fast_exit_notice_if_present(reason=FAST_EXIT_CLEAR_STOPPED)
                self.log("stop", reason=status, workflow_status=status, resumes=0)
                say(f"the workflow is already {status}; nothing to resume")
                self.announce_stop(status, workflow)
                return EXIT_DONE
            if self.args.recover and workflow["status"] == "paused" and not self.args.force:
                raise Stop(
                    EXIT_PAUSED,
                    "paused",
                    "Workflow paused during recovery. Have the "
                    "operator resume it, or retry with --force to reconcile "
                    "while preserving pause.",
                )
            self.conversation = self.args.resume_session.strip()
            launch = resume_launch(
                self.harness, self.base, self.conversation, self.manual_resume_text()
            )
            action = "manual_resume"
        else:
            if self.harness == "claude-code":
                self.conversation = str(uuid.uuid4())
            stale = export_path(self.base) if self.harness == "devin" else None
            if stale is not None:
                # An earlier start's export must not name this start's session.
                stale.unlink(missing_ok=True)
            launch = self.first_launch()
            action = "start"
        resumes = 0
        failures_in_series = 0
        # #169: consecutive runs that lasted the series-reset interval and then
        # failed. A clean exit or a shorter run clears it, so a worker making
        # progress in long runs is never counted as a crash loop.
        consecutive_failed_resets = 0
        # #1043: consecutive fast nonzero exits across which the hub-visible
        # fingerprint did not change. A clean exit, a slower run, or progress
        # clears it, so a harness that is advancing the run is never counted
        # as a fast-exit loop.
        consecutive_fast_exits = 0
        previous_error: ProviderSignature | None = None
        # The budget anchor: the first exit of the current series. Healthy
        # running time before it never spends the budget, and a series reset
        # refills it (r1-1: anchoring at launcher start stopped long-lived
        # launchers cold).
        series_start: float | None = None
        while True:
            if not self.before_launch(resumes):
                return EXIT_DONE
            progress_before = self.hub_progress_fingerprint()
            self.launch_progress_before = progress_before
            run_start = time.monotonic()
            exit_code = self.run_child(launch, action, resumes)
            run_duration = time.monotonic() - run_start
            # Cheap #223 narrowing: pin a workflow created while the child ran
            # on the exit row when readable; resumable() still enforces pins.
            self.refresh_workflow_id_best_effort()
            self.log(
                "exit",
                resumes=resumes,
                exit_code=exit_code,
                exited_at=self.child_exit_at,
                **self.stopped_tree,
            )
            if self.interrupted:
                raise Stop(EXIT_INTERRUPTED, "interrupted", "interrupted")
            if self.resumable(exit_code, resumes) == "done":
                return EXIT_DONE
            long_run = run_duration >= self.args.resume_series_reset_s
            if long_run and exit_code != 0:
                consecutive_failed_resets += 1
            else:
                consecutive_failed_resets = 0
            if long_run and (failures_in_series or resumes):
                failures_in_series = 0
                series_start = time.monotonic()
                self.log(
                    "series_reset",
                    resumes=resumes,
                    run_duration_s=round(run_duration, 3),
                    consecutive_failed_resets=consecutive_failed_resets,
                )
                say(
                    f"ran {run_duration:.0f} s, starting a new backoff series "
                    f"at {self.args.resume_delay_s:g} s"
                )
            if long_run:
                previous_error = None
            # #169: make a stuck long-run failure loop visible before it goes on
            # forever, then stop it with the manual-resume instructions.
            if (
                self.args.max_series_resets
                and consecutive_failed_resets >= self.args.max_series_resets
            ):
                self.log(
                    "series_reset_cap",
                    resumes=resumes,
                    exit_code=exit_code,
                    consecutive_failed_resets=consecutive_failed_resets,
                )
                raise Stop(
                    EXIT_SERIES_RESETS_SPENT,
                    "series_resets_spent",
                    f"the harness exited (code {exit_code}) after running at least "
                    f"{self.args.resume_series_reset_s:g} s for "
                    f"{consecutive_failed_resets} consecutive runs, so automatic "
                    "resumes are stuck in a long-run failure loop and have stopped. Run "
                    f"{self.resume_name()} with no arguments to capture the snapshot and "
                    "prepare recovery automatically; follow its prerequisite "
                    "recommendations. (docs/development/agent-recovery.md).",
                )
            if (
                self.args.warn_series_resets
                and consecutive_failed_resets
                and consecutive_failed_resets % self.args.warn_series_resets == 0
            ):
                self.log(
                    "series_reset_warning",
                    resumes=resumes,
                    exit_code=exit_code,
                    consecutive_failed_resets=consecutive_failed_resets,
                    max_series_resets=self.args.max_series_resets or None,
                )
                say(
                    f"WARNING: the harness exited (code {exit_code}) after running at "
                    f"least {self.args.resume_series_reset_s:g} s "
                    f"{consecutive_failed_resets} times in a row, so this may be a stuck "
                    "long-run failure loop."
                    + (
                        f" Automatic resumes stop after {self.args.max_series_resets}."
                        if self.args.max_series_resets
                        else ""
                    )
                    + f" If it does not recover, run {self.resume_name()} after fixing "
                    "the cause."
                )
            # #1043: a fast nonzero exit that left nothing durable changed on
            # the hub is the crash loop #169 cannot see: each run is far
            # shorter than the series-reset interval, so only the growing
            # backoff marks time passing. Warn, then stop retrying with the
            # manual-resume instructions instead of backing off silently
            # until the resume time budget is spent.
            fast_exit_max_s = float(getattr(self.args, "fast_exit_max_s", DEFAULT_FAST_EXIT_MAX_S))
            warn_fast_exits = int(
                getattr(self.args, "warn_fast_exits", DEFAULT_WARN_FAST_EXITS) or 0
            )
            max_fast_exits = int(getattr(self.args, "max_fast_exits", DEFAULT_MAX_FAST_EXITS) or 0)
            fast_exit = (
                exit_code != 0
                and fast_exit_max_s > 0
                and run_duration < fast_exit_max_s
                and self.hub_progress_fingerprint() == progress_before
            )
            if fast_exit:
                consecutive_fast_exits += 1
            else:
                consecutive_fast_exits = 0
                self.clear_fast_exit_notice_if_present()
            if max_fast_exits and consecutive_fast_exits >= max_fast_exits:
                self.log(
                    "fast_exit_cap",
                    resumes=resumes,
                    exit_code=exit_code,
                    consecutive_fast_exits=consecutive_fast_exits,
                    run_duration_s=round(run_duration, 3),
                    fast_exit_max_s=fast_exit_max_s,
                )
                raise Stop(
                    EXIT_FAST_EXITS_SPENT,
                    "fast_exits_spent",
                    f"the harness exited (code {exit_code}) after under "
                    f"{fast_exit_max_s:g} s for {consecutive_fast_exits} consecutive "
                    "runs with no hub-visible progress, so automatic resumes are "
                    "stuck in a fast-exit loop and have stopped instead of backing "
                    f"off silently. Inspect the harness output, fix the cause, then "
                    f"run {self.resume_name()} with no arguments to capture the "
                    "snapshot and prepare recovery automatically; follow its "
                    "prerequisite recommendations. "
                    "(docs/development/agent-recovery.md).",
                )
            if (
                warn_fast_exits
                and consecutive_fast_exits
                and consecutive_fast_exits % warn_fast_exits == 0
            ):
                self.log(
                    "fast_exit_warning",
                    resumes=resumes,
                    exit_code=exit_code,
                    consecutive_fast_exits=consecutive_fast_exits,
                    max_fast_exits=max_fast_exits or None,
                    run_duration_s=round(run_duration, 3),
                    fast_exit_max_s=fast_exit_max_s,
                )
                say(
                    f"WARNING: the harness exited (code {exit_code}) after under "
                    f"{fast_exit_max_s:g} s {consecutive_fast_exits} times in a row "
                    "with no hub-visible progress, so this may be a stuck fast-exit "
                    "loop."
                    + (f" Automatic resumes stop after {max_fast_exits}." if max_fast_exits else "")
                    + f" If it does not recover, run {self.resume_name()} after fixing "
                    "the cause."
                )
            observations = self.provider_observation
            signature: ProviderSignature | None = None
            if exit_code != 0 and observations and self.conversation:
                candidates = {
                    item for session, item in observations if session == self.conversation
                }
                if len(candidates) == 1 and all(
                    session == self.conversation for session, _ in observations
                ):
                    signature = next(iter(candidates))
            if signature is not None and signature == previous_error:
                remedy = (
                    "Replace the provider API key in the harness credential source"
                    if signature[1] == 401
                    else "Inspect the request or conversation; see https://github.com/RoboNater/robomate/issues/330"
                )
                raise Stop(
                    EXIT_PROVIDER_ERROR,
                    "repeated_non_retryable_provider_error",
                    f"Repeated provider error {signature[1]} {signature[2]}"
                    f"{' api_key_expired' if signature[1] == 401 else ''}. {remedy}, "
                    f"then manually resume with {self.resume_name()}.",
                )
            previous_error = signature
            delay = backoff_delay(
                self.args.resume_delay_s, self.args.resume_max_delay_s, failures_in_series
            )
            if series_start is None:
                series_start = time.monotonic()
            self.resume_deadline = series_start + self.args.resume_total_s
            elapsed = time.monotonic() - series_start
            if elapsed >= self.args.resume_total_s or elapsed + delay > self.args.resume_total_s:
                self.log(
                    "stop",
                    reason="time_budget_spent",
                    resumes=resumes,
                    elapsed_s=round(elapsed, 3),
                )
                raise Stop(
                    EXIT_RESUMES_SPENT,
                    "time_budget_spent",
                    f"the harness exited (code {exit_code}) and the resume time budget "
                    f"of {self.args.resume_total_s:g} s is spent after {resumes} "
                    f"automatic resume(s). Run {self.resume_name()} with no arguments to "
                    "capture the snapshot and prepare recovery automatically; "
                    "follow its prerequisite recommendations. "
                    "(docs/development/agent-recovery.md).",
                )
            resumes += 1
            failures_in_series += 1
            attempt_at = retry_at_iso(delay)
            if warn_fast_exits and consecutive_fast_exits >= warn_fast_exits:
                self.raise_fast_exit_notice(exit_code, consecutive_fast_exits, attempt_at)
            self.log(
                "wait",
                resumes=resumes,
                delay_s=delay,
                next_attempt=attempt_at,
            )
            count = (
                f"{resumes}/{self.args.max_resumes}"
                if self.args.max_resumes is not None
                else f"{resumes}"
            )
            say(
                f"harness exited (code {exit_code}); resuming"
                f" ({count}) in {delay:g} s at {attempt_at}"
            )
            # The existing sleep() raises Stop(130) when interrupted, so a
            # long backoff wait stops the launcher promptly on Ctrl-C/SIGTERM.
            self.sleep(delay)
            # The workflow may have been paused or finished during the delay,
            # or the hub replaced: decide again just before launching.
            if self.resumable(exit_code, resumes - 1) == "done":
                return EXIT_DONE
            assert self.conversation is not None
            launch = resume_launch(self.harness, self.base, self.conversation, self.continue_prompt)
            action = "resume"


def start_harness(
    argv: list[str], **kwargs: Any
) -> tuple[subprocess.Popen[str], HarnessJob | None]:
    if os.name == "nt":
        from launcher_job import start_in_job

        return start_in_job(argv, **kwargs)
    return subprocess.Popen(argv, start_new_session=True, **kwargs), None


def harness_tree_fields(child: subprocess.Popen[str], job: HarnessJob | None) -> dict[str, object]:
    if job is not None:
        return {"job": job.name}
    return {"pgid": child.pid} if os.name != "nt" else {}


def wait_for_harness(child: subprocess.Popen[str]) -> int:
    if os.name != "nt":
        return child.wait()
    # Return to Python periodically so Ctrl-C can reach the launcher's
    # KeyboardInterrupt fallback even if the child ignores the console event.
    while True:
        try:
            return child.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            pass


def signal_harness_group(pgid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, sig)


def finish_harness_group(pgid: int) -> None:
    # The launcher has reaped the group leader. The group ID stays reserved
    # while any of its processes remain. A live PID here indicates reuse.
    try:
        os.getpgid(pgid)
    except ProcessLookupError:
        signal_harness_group(pgid, signal.SIGKILL)


_PROC_ROOT = Path("/proc")


@contextlib.contextmanager
def harness_subreaper() -> Iterator[bool]:
    """Keep Linux orphans attached to the headless launcher until cleanup (#938)."""

    if sys.platform != "linux" or os.name != "posix":
        yield False
        return

    # Headless supervision owns one harness at a time and its relay threads
    # start no children. Verify we aren't sharing the process with another
    # child owner before using a process-wide subreaper and waitpid(-1).
    try:
        os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        pass
    else:
        say("skipping Linux harness orphan adoption because the launcher already has children")
        yield False
        return

    prctl = ctypes.CDLL(None, use_errno=True).prctl
    prctl.argtypes = [ctypes.c_int]
    prctl.restype = ctypes.c_int
    get_child_subreaper = 37
    set_child_subreaper = 36
    previous = ctypes.c_int()
    zero = ctypes.c_ulong(0)
    if prctl(get_child_subreaper, ctypes.byref(previous), zero, zero, zero) != 0:
        raise OSError(ctypes.get_errno(), "PR_GET_CHILD_SUBREAPER failed")
    if not previous.value and prctl(set_child_subreaper, ctypes.c_ulong(1), zero, zero, zero) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_CHILD_SUBREAPER failed")
    try:
        yield True
    finally:
        if not previous.value and prctl(set_child_subreaper, zero, zero, zero, zero) != 0:
            raise OSError(ctypes.get_errno(), "could not restore child subreaper setting")


def finish_adopted_children() -> None:
    """Kill and reap adopted children, including those reparented during cleanup."""

    launcher_pid = os.getpid()
    deadline = time.monotonic() + CHILD_KILL_AFTER_S
    while True:
        try:
            reaped, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            # The kernel has no child left to reap or to adopt another orphan.
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # A new attempt could overlap descendants the kernel has yet to reap.
            raise OSError("timed out cleaning up adopted harness descendants")
        if reaped:
            continue
        children = {
            pid: snap.identity
            for pid, snap in _proc_process_table().items()
            if snap.ppid == launcher_pid
        }
        signal_verified_descendants(children, signal.SIGKILL)
        time.sleep(min(0.05, remaining))


@dataclass(frozen=True)
class ProcessSnapshot:
    """One POSIX process entry used for descendant-tree walks (#879)."""

    pid: int
    ppid: int
    identity: str


def _parse_proc_stat(pid: int, raw: str) -> ProcessSnapshot | None:
    """Parse ``/proc/<pid>/stat``, ignoring zombies and malformed rows (#879).

    Uses ``starttime`` (clock ticks since boot) without ``comm``: ``comm``
    changes on ``execve`` and ``prctl(PR_SET_NAME)``, whereas ``starttime`` is
    fixed for the lifetime of the process.
    """

    lparen = raw.find("(")
    rparen = raw.rfind(")")
    if lparen == -1 or rparen == -1 or rparen <= lparen:
        return None
    fields = raw[rparen + 2 :].split()
    if len(fields) <= 19:
        return None
    state = fields[0]
    if state in ("Z", "X"):
        return None
    try:
        ppid = int(fields[1])
    except ValueError:
        return None
    starttime = fields[19]
    return ProcessSnapshot(pid=pid, ppid=ppid, identity=f"proc:{starttime}")


def _read_proc_stat(pid: int) -> ProcessSnapshot | None:
    try:
        raw = (_PROC_ROOT / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return _parse_proc_stat(pid, raw)


def _proc_process_table() -> dict[int, ProcessSnapshot]:
    table: dict[int, ProcessSnapshot] = {}
    try:
        with os.scandir(_PROC_ROOT) as entries:
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                snap = _read_proc_stat(int(entry.name))
                if snap is not None:
                    table[snap.pid] = snap
    except OSError:
        return {}
    return table


def _parse_ps_line(line: str) -> ProcessSnapshot | None:
    parts = line.split(None, 7)
    if len(parts) < 8:
        return None
    try:
        pid = int(parts[0])
        ppid = int(parts[1])
    except ValueError:
        return None
    lstart = " ".join(parts[2:7])
    comm = parts[7].strip()
    if not comm:
        return None
    return ProcessSnapshot(pid=pid, ppid=ppid, identity=f"ps:{lstart}:{comm}")


def _ps_process_table() -> dict[int, ProcessSnapshot]:
    env = {**os.environ, "LC_ALL": "C"}
    try:
        completed = subprocess.run(
            ["ps", "-e", "-o", "pid=,ppid=,lstart=,comm="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return {}
    if completed.returncode != 0:
        return {}
    table: dict[int, ProcessSnapshot] = {}
    for line in completed.stdout.splitlines():
        snap = _parse_ps_line(line)
        if snap is not None:
            table[snap.pid] = snap
    return table


def _read_ps_identity(pid: int) -> str | None:
    env = {**os.environ, "LC_ALL": "C"}
    try:
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "pid=,ppid=,lstart=,comm="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    if completed.returncode != 0:
        return None
    for line in completed.stdout.splitlines():
        snap = _parse_ps_line(line)
        if snap is not None and snap.pid == pid:
            return snap.identity
    return None


def posix_process_table() -> dict[int, ProcessSnapshot]:
    """Snapshot live POSIX processes (pid, ppid, identity) for tree walks (#879)."""

    if os.name == "nt":
        return {}
    if _PROC_ROOT.is_dir():
        return _proc_process_table()
    return _ps_process_table()


def posix_process_identity(pid: int) -> str | None:
    """Stable per-process identity (start time on /proc, start time + name on ps) (#879)."""

    if os.name == "nt" or pid <= 0:
        return None
    if _PROC_ROOT.is_dir():
        snap = _read_proc_stat(pid)
        return snap.identity if snap is not None else None
    return _read_ps_identity(pid)


def boot_scoped_identity(identity: str | None) -> str | None:
    """Qualify the Linux start tick before persisting it across reboots."""

    if identity is None or not identity.startswith("proc:"):
        return identity
    try:
        boot = (_PROC_ROOT / "sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return None
    return f"{boot}:{identity}" if boot else None


def in_harness_group(pid: int, pgid: int) -> bool:
    """A launcher-created group is also the initial group of a private session."""

    try:
        return os.getpgid(pid) == pgid and os.getsid(pid) == pgid
    except ProcessLookupError:
        return False


def harness_group_has_exited(pgid: int) -> bool:
    """Recognize a missing group or one held open only by unreaped processes."""

    try:
        result = subprocess.run(
            ["ps", "-e", "-o", "pgid=,stat="],
            capture_output=True,
            text=True,
            encoding="ascii",
            errors="replace",
            timeout=2,
            check=False,
        )
        if result.returncode == 0:
            states = [
                fields[1]
                for line in result.stdout.splitlines()
                if len(fields := line.split()) == 2 and fields[0] == str(pgid)
            ]
            if states and all(state.startswith(("Z", "X")) for state in states):
                return True
    except (OSError, subprocess.TimeoutExpired):
        pass

    # An empty listing alone might reflect restricted process visibility.
    # Signal 0 checks existence without affecting any group member.
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


def has_group_marker(pid: int, marker: object) -> bool:
    """Match an exact initial environment entry without exposing the environment."""

    if not isinstance(marker, str) or re.fullmatch(r"[0-9a-f]{32}", marker) is None:
        return False
    try:
        environment = (_PROC_ROOT / str(pid) / "environ").read_bytes()
    except OSError:
        return False
    return f"{HARNESS_GROUP_ENV}={marker}".encode("ascii") in environment.split(b"\0")


def signal_orphan_group(pgid: int, marker: object) -> bool:
    """Signal a leaderless group only with a live witness from the recorded launch."""

    if not isinstance(marker, str) or not _PROC_ROOT.is_dir():
        return False
    members = {
        pid: snap.identity
        for pid, snap in posix_process_table().items()
        if pid != pgid and in_harness_group(pid, pgid)
    }
    for pid, identity in members.items():
        if (
            has_group_marker(pid, marker)
            and posix_process_identity(pid) == identity
            and in_harness_group(pid, pgid)
        ):
            signal_harness_group(pgid, signal.SIGKILL)
            return wait_descendants_gone(members)
    return False


def collect_descendants(
    root_pid: int, *, table: Mapping[int, ProcessSnapshot] | None = None
) -> dict[int, str]:
    """Walk parent links from ``root_pid`` and return ``{pid: identity}`` in BFS order (#879)."""

    if os.name == "nt" or root_pid <= 0:
        return {}
    snapshot = posix_process_table() if table is None else table
    children: dict[int, list[int]] = {}
    for snap in snapshot.values():
        children.setdefault(snap.ppid, []).append(snap.pid)
    self_pid = os.getpid()
    seen = {root_pid}
    queue: deque[int] = deque([root_pid])
    result: dict[int, str] = {}
    while queue:
        parent = queue.popleft()
        for child_pid in children.get(parent, ()):
            if child_pid in seen or child_pid <= 0 or child_pid == self_pid:
                continue
            seen.add(child_pid)
            snap = snapshot.get(child_pid)
            if snap is not None:
                result[child_pid] = snap.identity
                queue.append(child_pid)
    return result


def expand_descendants(
    descendants: dict[int, str],
    *,
    root_pid: int | None = None,
    root_identity: str | None = None,
    table: Mapping[int, ProcessSnapshot] | None = None,
) -> dict[int, str]:
    """Second walk from verified roots to catch children forked before the kill (#879)."""

    if os.name == "nt":
        return descendants
    snapshot = posix_process_table() if table is None else table
    roots: list[int] = []
    if root_pid is not None and root_pid > 0:
        root_snap = snapshot.get(root_pid)
        if root_snap is not None and (root_identity is None or root_snap.identity == root_identity):
            roots.append(root_pid)
    for pid, expected in list(descendants.items()):
        snap = snapshot.get(pid)
        if snap is not None and snap.identity == expected:
            roots.append(pid)
    if not roots:
        return descendants
    children: dict[int, list[int]] = {}
    for snap in snapshot.values():
        children.setdefault(snap.ppid, []).append(snap.pid)
    self_pid = os.getpid()
    seen = set(roots) | set(descendants)
    if root_pid is not None:
        seen.add(root_pid)
    queue: deque[int] = deque(roots)
    while queue:
        parent = queue.popleft()
        for child_pid in children.get(parent, ()):
            if child_pid in seen or child_pid <= 0 or child_pid == self_pid:
                continue
            seen.add(child_pid)
            snap = snapshot.get(child_pid)
            if snap is not None:
                descendants[child_pid] = snap.identity
                queue.append(child_pid)
    return descendants


def signal_verified_descendants(descendants: Mapping[int, str], sig: int) -> list[int]:
    """Signal each collected descendant only if its live identity still matches (#879)."""

    if os.name == "nt" or not descendants:
        return []
    self_pid = os.getpid()
    signalled: list[int] = []
    for pid, expected in descendants.items():
        if pid <= 0 or pid == self_pid:
            continue
        current = posix_process_identity(pid)
        if current is None or current != expected:
            continue
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            continue
        signalled.append(pid)
    return signalled


def wait_descendants_gone(
    descendants: Mapping[int, str],
    *,
    timeout_s: float = CHILD_KILL_AFTER_S,
    poll_s: float = 0.05,
) -> bool:
    """Wait boundedly until no collected descendant still matches its identity (#879)."""

    if os.name == "nt" or not descendants:
        return True
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = [
            pid for pid, expected in descendants.items() if posix_process_identity(pid) == expected
        ]
        if not remaining:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(poll_s, max(0.0, deadline - time.monotonic())))


def terminate_descendants(
    descendants: dict[int, str],
    *,
    root_pid: int | None = None,
    root_identity: str | None = None,
    timeout_s: float = CHILD_KILL_AFTER_S,
) -> bool:
    """Expand, SIGKILL identity-verified descendants, and wait boundedly (#879)."""

    if os.name == "nt":
        return True
    expand_descendants(descendants, root_pid=root_pid, root_identity=root_identity)
    if not descendants:
        return True
    signal_verified_descendants(descendants, signal.SIGKILL)
    return wait_descendants_gone(descendants, timeout_s=timeout_s)


def _kill_if_running(child: subprocess.Popen[str]) -> None:
    if child.poll() is None:
        child.kill()


def process_identity(pid: int) -> str | None:
    """The child's process name, recorded for a later PID-reuse check (#534, #176).

    ``agent_recovery`` imports this module, so the import stays local. The name
    is the check recovery already applies; ``None`` means it was unavailable,
    which a later ``stop`` treats as unknown rather than as a match.
    """

    from agent_recovery import process_name

    name = process_name(pid)
    return None if name.startswith("unavailable") else name


def launch_recorded(path: Path, fields: Mapping[str, Any]) -> bool:
    """Whether the last launch row in a session log already records ``fields``."""

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return False
    last: dict[str, Any] | None = None
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("event") in ("start", "resume", "manual_resume"):
            last = row
    return last is not None and all(
        last.get(key) == fields.get(key) for key in ("pid", "resumes", "launcher_pid")
    )


def launch_without_exit(path: Path) -> bool:
    """Whether the last launch in a session log has no exit row after it."""

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return False
    last_launch = -1
    last_exit = -1
    for index, line in enumerate(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("event") in ("start", "resume", "manual_resume"):
            last_launch = index
        elif row.get("event") == "exit":
            last_exit = index
    return last_launch > last_exit


@contextlib.contextmanager
def interrupt_handlers(launcher: Launcher) -> Iterator[None]:
    """Make SIGTERM, and on POSIX SIGINT and SIGHUP, stop the child cleanly (#534).

    The POSIX handler stops the harness's separate process group and lets the
    loop write the join scan and exit before it stops with 130.
    Windows keeps the ``KeyboardInterrupt``
    fallback: ``os.kill`` there cannot deliver a console-safe SIGINT.
    """

    names = ("SIGTERM",) if os.name == "nt" else ("SIGTERM", "SIGINT", "SIGHUP")
    previous: list[tuple[int, Any]] = []
    for name in names:
        number = getattr(signal, name, None)
        if number is not None:
            previous.append((number, signal.signal(number, launcher.interrupt)))
    try:
        yield
    finally:
        for number, handler in reversed(previous):
            signal.signal(number, handler)


def _feed(stream: TextIO | None, text: str) -> None:
    if stream is None:
        return
    try:
        stream.write(text)
        stream.close()
    except (BrokenPipeError, OSError, ValueError):
        pass
