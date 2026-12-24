#!/usr/bin/env python3
"""Deterministic M6 multi-round byte replay (Step 1b).

Drives a real in-process ``agent_hub`` HTTP hub (``HUB_CALL_ACCOUNTING=1``)
and three real ``robomate mcp`` stdio bridges (Alice the orchestrator, Bob the
implementer, Charlie the reviewer) through a fixed multi-round workflow:

    join -> paged orchestrator guide -> implement -> changes_requested ->
    address -> re-review approved -> closeout -> done -> release

No LLM or external network is used. The hub serves only on loopback; its merge
gate is a local deterministic stub, and the worker profiles are fixed. Each
bridge runs in ``<run_dir>/bridge-cwd``, a non-git directory inside the replay's
temporary run directory, never in the repository checkout, and imports staged
copies of the bridge packages under ``<run_dir>/pkg``. Clone-lane identity files
therefore cannot refuse a join, and neither the reported ``workspace_path`` nor
the bridge source identity depends on the checkout path. Their byte lengths
follow the host temp root's length (``TMPDIR`` / ``TEMP``); back-to-back runs
with the same temp root stay byte-identical, and the output ``notes`` field
records this residual path dependence.

Every blocking wait is satisfied by an event already queued by the scripted
actor, not by elapsed time. The one zero-timeout ``wait_for_event`` probe
records the deterministic ``{"event": null}`` shape without a timer. Worker
timer heartbeats are disabled (``HUB_HEARTBEAT_S=86400``); any heartbeat or
timeout rows that are recorded (the bridges' shutdown detach heartbeat, the
zero-timeout probe) are reported separately and excluded from the replay's
deterministic per-tool figures. The raw hub-report per-role totals include
those rows and are labelled as such.

The hub store uses a frozen replay clock. The script advances it before setting
the workflow to done so hub-report's run window still contains the bridges'
real telemetry timestamps. Values vary between runs (UUIDs, run_id, port), but
all are fixed-width and all tool-result byte lengths are identical, making the
per-role and non-heartbeat/non-timeout per-tool byte counts reproducible.

Step 1's ``scripts/hub-report.py`` is invoked for the new run with
``--run-id`` in both JSON and Markdown form; the output is built from that
report, never hand-typed:

    uv run --locked python dev/replay-m6-bytes.py
    uv run --locked python dev/replay-m6-bytes.py --format json
    uv run --locked python dev/replay-m6-bytes.py --format md
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import random
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import uvicorn
from agent_hub import create_app
from agent_hub.merge_gate import (
    Check,
    CiStatus,
    GateReport,
    Mergeable,
    PrState,
)
from agent_hub_common import HubSettings
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
HUB_REPORT = ROOT / "scripts/hub-report.py"
TOKEN = "replay-m6-token"
# Fixed-width deterministic identifiers for the scripted forge evidence.
PR_URL = "https://github.com/example/robomate-replay/pull/1056"
REVIEW_URL = "https://github.com/example/robomate-replay/pull/1056#pullrequestreview-1"
HEAD1 = "1" * 40
HEAD2 = "2" * 40
MERGED_SHA = "3" * 40
STATEMENT = "Replay the M6 multi-round workflow."
WAIT_TIMEOUT_S = 300.0
# A generous hang guard for one local scripted replay (well inside one test
# file run); blocking waits normally return as soon as their queued event is
# consumed. This is not a hub deadline: the hub's own holds use the bridge
# default, and this bound never defines expected pacing.
REPLAY_BUDGET_S = 300.0
# Alice's get_state calls: initial, once after each of the four task rounds,
# and once after done. The wait below uses the last one as the accounting
# flush marker.
ALICE_STATE_CALLS = 6
WORKER_HARNESSES = {"alice": "claude-code", "bob": "claude-code", "charlie": "codex"}

IMPLEMENT_INSTRUCTIONS = "Implement the replay change and submit the typed implementer result."
REVIEW_INSTRUCTIONS = "Review the replay change at the assigned head and submit the typed result."
ADDRESS_INSTRUCTIONS = "Address the blocking finding from the review and submit the typed result."
REVIEW_AGAIN_INSTRUCTIONS = "Review the updated replay head and submit the typed result."
CLOSEOUT_INSTRUCTIONS = "Record the closeout dispositions and submit the typed CloseoutResult."
PROGRESS_NOTE = "Replay step ready."
CLOSEOUT_NOTE = "Closeout dispositions ready."

IMPLEMENT_RESULT = {
    "outcome": "completed",
    "pr_url": PR_URL,
    "head_sha": HEAD1,
    "commits": [HEAD1],
    "tests": [{"command": "uv run --locked pytest", "status": "passed"}],
    "summary": "Implemented the replay change.",
}
REVIEW_RESULT = {
    "verdict": "changes_requested",
    "pr_url": PR_URL,
    "review_url": REVIEW_URL,
    "reviewed_head_sha": HEAD1,
    "blocking_findings": [{"id": "r1-1", "text": "Clarify the replay summary."}],
    "nonblocking_findings": [],
    "tests": [{"command": "uv run --locked pytest", "status": "passed"}],
    "summary": "One blocking finding.",
}
ADDRESS_RESULT = {
    "outcome": "completed",
    "pr_url": PR_URL,
    "head_sha": HEAD2,
    "commits": [HEAD2],
    "tests": [{"command": "uv run --locked pytest", "status": "passed"}],
    "resolved_finding_ids": ["r1-1"],
    "summary": "Addressed r1-1.",
}
APPROVE_RESULT = {
    "verdict": "approved",
    "pr_url": PR_URL,
    "review_url": REVIEW_URL,
    "reviewed_head_sha": HEAD2,
    "blocking_findings": [],
    "nonblocking_findings": [],
    "tests": [{"command": "uv run --locked pytest", "status": "passed"}],
    "summary": "Approved the updated replay head.",
}
CLOSEOUT_RESULT = {
    "outcome": "completed",
    "items": [],
    "steps": [],
    "summary": "Closeout dispositions recorded.",
}
WORKER_CLOSEOUT_REPORT = {
    "summary": "Replay worker retrospective.",
    "outstanding_items": [],
    "lessons": [],
    "claims": [],
}
ALICE_CLOSEOUT_REPORT = {
    "summary": "Replay orchestrator retrospective.",
    "outstanding_items": [],
    "lessons": [],
    "claims": [],
}
WORKFLOW_DONE_SUMMARY = "Replay workflow completed and merged."


class ReplayClock:
    """A frozen hub clock so response ages and timestamps never vary."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


class ReplayGate:
    """A deterministic merge gate: the approved head is merged."""

    async def check(self, pr_url: str, expected_head_sha: str, *, wait: bool = True) -> GateReport:
        return GateReport(
            pr_url=pr_url,
            pr_state=PrState.MERGED,
            expected_head_sha=expected_head_sha,
            current_head_sha=expected_head_sha,
            head_matches=True,
            ci=CiStatus.PASS,
            checks=[Check(name="replay", bucket="pass", link="")],
            base_ref="main",
            base_sha=expected_head_sha,
            main_sha=expected_head_sha,
            base_behind_main=False,
            mergeable=Mergeable.CLEAN,
            merge_state_status="clean",
            elapsed_s=0.0,
            merged_sha=MERGED_SHA,
        )


_FIVE_DIGIT_PORT_MIN = 10000
_FIVE_DIGIT_PORT_MAX = 65535
_PORT_PROBE_ATTEMPTS = 100


def _free_port() -> int:
    """A five-digit loopback port so the URL length is fixed across runs.

    Draws explicit random ports in 10000-65535 (via ``SystemRandom``) and
    probe-binds each instead of calling ``bind(0)``: on Windows hosts whose
    dynamic port range starts below 10000, ``bind(0)`` hands out sequential
    four-digit ports until the allocator wraps (#1106). Any ``OSError`` from an
    in-use or Windows-excluded port rejects that candidate and tries another.
    """

    draw = random.SystemRandom()
    for _ in range(_PORT_PROBE_ATTEMPTS):
        port = draw.randint(_FIVE_DIGIT_PORT_MIN, _FIVE_DIGIT_PORT_MAX)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise RuntimeError("could not allocate a five-digit loopback port")


@contextmanager
def _isolated_environment(run_dir: Path) -> Iterator[None]:
    """Keep config layers and hub launcher env off the replay's paths."""

    values = {
        "XDG_STATE_HOME": str(run_dir / "xdg-state"),
        "XDG_CONFIG_HOME": str(run_dir / "xdg-config"),
        "LOCALAPPDATA": str(run_dir / "localappdata"),
        "APPDATA": str(run_dir / "appdata"),
    }
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


_BRIDGE_PACKAGE_ROOTS = (
    "packages/cli/src",
    "packages/common/src",
    "packages/worker_mcp/src",
)
_BRIDGE_MODULE_DIRS = {
    "agent_hub_common": "packages/common/src/agent_hub_common",
    "robomate": "packages/cli/src/robomate",
    "worker_mcp": "packages/worker_mcp/src/worker_mcp",
}


def _stage_bridge_sources(run_dir: Path) -> None:
    """Stage the bridge packages under run_dir so their path is not the checkout."""

    root = run_dir / "pkg"
    root.mkdir()
    (root / "uv.lock").write_text("", encoding="utf-8")
    for module, relative in _BRIDGE_MODULE_DIRS.items():
        spec = importlib.util.find_spec(module)
        if spec is None or spec.origin is None:
            raise RuntimeError(f"cannot locate {module} source for the replay bridges")
        source = Path(spec.origin).resolve().parent
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            source,
            destination,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )


def _bridge_environment(name: str, url: str, run_dir: Path) -> dict[str, str]:
    """A clean child environment with only the replay's bridge settings."""

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("HUB_", "ROBOMATE_", "AGENT_"))
        and key not in ("OPENCODE_CONFIG_CONTENT", "ROBOMATE_AGENT_NAME")
    }
    staged = [str(run_dir / "pkg" / relative) for relative in _BRIDGE_PACKAGE_ROOTS]
    existing_pythonpath = env.get("PYTHONPATH")
    if existing_pythonpath:
        staged.append(existing_pythonpath)
    env.update(
        {
            "ROBOMATE_HUB_URL": url,
            "ROBOMATE_TOKEN": TOKEN,
            "AGENT_NAME": name,
            "HUB_HARNESS": WORKER_HARNESSES[name],
            "HUB_HEARTBEAT_S": "86400",
            "XDG_STATE_HOME": str(run_dir / "xdg-state"),
            "XDG_CONFIG_HOME": str(run_dir / "xdg-config"),
            "LOCALAPPDATA": str(run_dir / "localappdata"),
            "APPDATA": str(run_dir / "appdata"),
            "GIT_CEILING_DIRECTORIES": str(run_dir),
            "PYTHONPATH": os.pathsep.join(staged),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    if name != "alice":
        env["HUB_TELEMETRY_LOG"] = str(run_dir / f"{name}-telemetry.jsonl")
    return env


async def _wait_until(condition: Any, what: str, timeout_s: float) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not condition():
        if asyncio.get_running_loop().time() >= deadline:
            raise RuntimeError(f"timed out after {timeout_s:g} s waiting until {what}")
        await asyncio.sleep(0.01)


@asynccontextmanager
async def _hub(run_dir: Path, clock: ReplayClock) -> AsyncIterator[str]:
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    state_dir = run_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    settings = HubSettings(
        host="127.0.0.1",
        port=port,
        public_url=url,
        state_dir=state_dir,
        database_path=state_dir / "hub.db",
        token=TOKEN,
        token_file=state_dir / "token",
        guides_dir=ROOT / "guides",
        guides_source="editable",
        default_wait_s=120.0,
        max_wait_s=1800.0,
        lost_after_s=60.0,
        sweep_interval_s=3600.0,
        event_lease_s=60.0,
        call_accounting=True,
        detect_host_pauses=False,
        log_level="ERROR",
    )
    hub_info = {
        "hub_id": "0123456789abcdef0123456789abcdef",
        "name": "replay",
        "checkout": "/replay/checkout",
        "repo_root": "/replay/checkout",
        "origin": "https://github.com/example/robomate-replay",
        "forge": "github",
        "url": url,
        "port": port,
        "default_branch": "main",
    }
    app = create_app(settings, hub_info=hub_info)
    app.state.store.clock = clock
    app.state.orchestrator.gate = ReplayGate()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=settings.host,
            port=port,
            log_level="error",
            access_log=False,
            log_config=None,
            timeout_graceful_shutdown=2,
        )
    )
    task = asyncio.create_task(server.serve())
    try:
        await _wait_until(
            lambda: server.started or task.done(),
            "the replay hub starts serving",
            REPLAY_BUDGET_S,
        )
        if task.done():
            await task
            raise RuntimeError("the replay hub stopped before startup")
        yield url
    finally:
        server.should_exit = True
        app.state.store.begin_shutdown()
        await asyncio.gather(task, return_exceptions=True)


def _tool_value(result: Any) -> Any:
    if result.isError:
        texts = [getattr(item, "text", "") for item in (result.content or [])]
        raise RuntimeError(f"MCP tool error: {''.join(texts)[:500]}")
    if result.structuredContent is not None:
        return result.structuredContent
    texts = [getattr(item, "text", "") for item in (result.content or [])]
    text = "".join(texts)
    try:
        return json.loads(text)
    except ValueError:
        return text


async def _call(session: ClientSession, name: str, arguments: dict[str, Any] | None = None) -> Any:
    result = await session.call_tool(name, arguments or {})
    return _tool_value(result)


async def _open_bridge(stack: AsyncExitStack, name: str, url: str, run_dir: Path) -> ClientSession:
    # A non-git directory inside the temporary run directory: never the
    # checkout (whose .git can carry a clone-lane identity), and a path length
    # that is stable across back-to-back runs sharing a temp root.
    bridge_cwd = run_dir / "bridge-cwd"
    bridge_cwd.mkdir(exist_ok=True)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "robomate.cli", "mcp"],
        env=_bridge_environment(name, url, run_dir),
        cwd=str(bridge_cwd),
        encoding="utf-8",
        encoding_error_handler="replace",
    )
    log_file = (run_dir / f"{name}-bridge.log").open("a", encoding="utf-8")
    stack.callback(log_file.close)
    read, write = await stack.enter_async_context(stdio_client(params, errlog=log_file))
    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    await session.list_tools()
    return session


def _guide_text(value: Any) -> str:
    if isinstance(value, dict) and set(value) == {"result"} and isinstance(value["result"], str):
        return value["result"]
    if isinstance(value, str):
        return value
    raise RuntimeError(f"get_role_guide returned an unexpected value: {value!r}")


async def _alice_event(
    alice: ClientSession,
    *,
    ack: str | None,
    timeout_s: float = WAIT_TIMEOUT_S,
) -> dict[str, Any]:
    arguments: dict[str, Any] = {"timeout_s": timeout_s}
    if ack is not None:
        arguments["ack"] = ack
    result = await _call(alice, "wait_for_event", arguments)
    event = result.get("event") if isinstance(result, dict) else None
    if not isinstance(event, dict):
        raise RuntimeError(f"wait_for_event returned no event: {result!r}")
    return event


async def _assign(
    alice: ClientSession,
    *,
    agent: str,
    role: str,
    title: str,
    instructions: str,
    event_id: int,
    pr_head_sha: str | None = None,
) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "agent": agent,
        "role": role,
        "title": title,
        "instructions": instructions,
        "event_id": event_id,
    }
    if pr_head_sha is not None:
        arguments["pr_head_sha"] = pr_head_sha
    result = await _call(alice, "assign_task", arguments)
    if not isinstance(result, dict) or not isinstance(result.get("id"), str):
        raise RuntimeError(f"assign_task returned no task: {result!r}")
    return result


async def _drive(sessions: dict[str, ClientSession], clock: ReplayClock) -> str:
    alice, bob, charlie = sessions["alice"], sessions["bob"], sessions["charlie"]

    await _call(alice, "join", {"name": "alice", "role": "orchestrator"})
    created = await _call(alice, "start_workflow", {"statement": STATEMENT})
    if not isinstance(created, dict) or not isinstance(created.get("run_id"), str):
        raise RuntimeError(f"start_workflow returned no run_id: {created!r}")
    run_id = created["run_id"]
    # Start the run before the paged guide so the hub attributes Alice's guide
    # GETs to this run, as it does in a live queued-statement run.
    page = 1
    while True:
        text = _guide_text(
            await _call(alice, "get_role_guide", {"role": "orchestrator", "page": page})
        )
        if page == 1:
            match = re.match(r"Page 1/(\d+)\n", text)
            if match is None:
                raise RuntimeError("orchestrator guide page 1 did not report its page count")
            pages = int(match.group(1))
        if page >= pages:
            break
        page += 1
    await _call(
        alice,
        "log_decision",
        {
            "summary": "Replay plan",
            "rationale": "M6 Step 1b fixed multi-round replay sequence.",
            "key": "plan:replay",
        },
    )
    # A zero-timeout inbox probe before any task or PR binding exists returns a
    # deterministic null event without wall-clock waiting.
    probe = await _call(alice, "wait_for_event", {"timeout_s": 0})
    if not isinstance(probe, dict) or probe.get("event") is not None:
        raise RuntimeError(f"expected a null-event probe, got {probe!r}")
    await _call(alice, "get_state", {})

    await _call(bob, "join", {"name": "bob", "role": "implementer"})
    await _call(charlie, "join", {"name": "charlie", "role": "reviewer"})
    bob_checkin = await _alice_event(alice, ack=None)
    if (
        bob_checkin.get("kind") != "agent_checked_in"
        or bob_checkin["payload"].get("agent") != "bob"
    ):
        raise RuntimeError(f"expected bob's check-in event, got {bob_checkin!r}")
    charlie_checkin = await _alice_event(alice, ack=bob_checkin["delivery_id"])
    if (
        charlie_checkin.get("kind") != "agent_checked_in"
        or charlie_checkin["payload"].get("agent") != "charlie"
    ):
        raise RuntimeError(f"expected charlie's check-in event, got {charlie_checkin!r}")
    last_delivery = charlie_checkin["delivery_id"]

    # Implementer round 1.
    implement = await _assign(
        alice,
        agent="bob",
        role="implementer",
        title="IMPLEMENT for #1056",
        instructions=IMPLEMENT_INSTRUCTIONS,
        event_id=int(bob_checkin["id"]),
    )
    assigned = await _call(bob, "await_assignment", {})
    if assigned.get("task_id") != implement["id"]:
        raise RuntimeError(f"bob received the wrong assignment: {assigned!r}")
    await _call(bob, "get_role_guide", {"role": "implementer"})
    await _call(bob, "report_progress", {"task_id": implement["id"], "note": PROGRESS_NOTE})
    await _call(
        bob,
        "submit_result",
        {"task_id": implement["id"], "result": IMPLEMENT_RESULT},
    )
    progress = await _alice_event(alice, ack=last_delivery)
    if progress.get("kind") != "task_progress":
        raise RuntimeError(f"expected task_progress, got {progress!r}")
    completed = await _alice_event(alice, ack=progress["delivery_id"])
    if completed.get("kind") != "task_completed":
        raise RuntimeError(f"expected task_completed, got {completed!r}")
    last_delivery = completed["delivery_id"]
    await _call(alice, "get_state", {})

    # Reviewer round 1: changes requested.
    review = await _assign(
        alice,
        agent="charlie",
        role="reviewer",
        title="REVIEW for #1056",
        instructions=REVIEW_INSTRUCTIONS,
        event_id=int(completed["id"]),
        pr_head_sha=HEAD1,
    )
    assigned = await _call(charlie, "await_assignment", {})
    if assigned.get("task_id") != review["id"]:
        raise RuntimeError(f"charlie received the wrong assignment: {assigned!r}")
    await _call(charlie, "get_role_guide", {"role": "reviewer"})
    await _call(charlie, "report_progress", {"task_id": review["id"], "note": PROGRESS_NOTE})
    await _call(
        charlie,
        "submit_result",
        {"task_id": review["id"], "result": REVIEW_RESULT},
    )
    progress = await _alice_event(alice, ack=last_delivery)
    completed = await _alice_event(alice, ack=progress["delivery_id"])
    if progress.get("kind") != "task_progress" or completed.get("kind") != "task_completed":
        raise RuntimeError(f"unexpected review events: {progress!r}, {completed!r}")
    last_delivery = completed["delivery_id"]
    await _call(alice, "get_state", {})

    # Implementer round 2: address the finding.
    address = await _assign(
        alice,
        agent="bob",
        role="implementer",
        title="ADDRESS for #1056",
        instructions=ADDRESS_INSTRUCTIONS,
        event_id=int(completed["id"]),
    )
    assigned = await _call(bob, "await_assignment", {})
    if assigned.get("task_id") != address["id"]:
        raise RuntimeError(f"bob received the wrong address assignment: {assigned!r}")
    await _call(bob, "get_role_guide", {"role": "implementer"})
    await _call(bob, "report_progress", {"task_id": address["id"], "note": PROGRESS_NOTE})
    await _call(
        bob,
        "submit_result",
        {"task_id": address["id"], "result": ADDRESS_RESULT},
    )
    progress = await _alice_event(alice, ack=last_delivery)
    completed = await _alice_event(alice, ack=progress["delivery_id"])
    if progress.get("kind") != "task_progress" or completed.get("kind") != "task_completed":
        raise RuntimeError(f"unexpected address events: {progress!r}, {completed!r}")
    last_delivery = completed["delivery_id"]
    await _call(alice, "get_state", {})

    # Reviewer round 2: re-review approved.
    re_review = await _assign(
        alice,
        agent="charlie",
        role="reviewer",
        title="RE-REVIEW for #1056",
        instructions=REVIEW_AGAIN_INSTRUCTIONS,
        event_id=int(completed["id"]),
        pr_head_sha=HEAD2,
    )
    assigned = await _call(charlie, "await_assignment", {})
    if assigned.get("task_id") != re_review["id"]:
        raise RuntimeError(f"charlie received the wrong re-review assignment: {assigned!r}")
    await _call(charlie, "get_role_guide", {"role": "reviewer"})
    await _call(charlie, "report_progress", {"task_id": re_review["id"], "note": PROGRESS_NOTE})
    await _call(
        charlie,
        "submit_result",
        {"task_id": re_review["id"], "result": APPROVE_RESULT},
    )
    progress = await _alice_event(alice, ack=last_delivery)
    completed = await _alice_event(alice, ack=progress["delivery_id"])
    if progress.get("kind") != "task_progress" or completed.get("kind") != "task_completed":
        raise RuntimeError(f"unexpected re-review events: {progress!r}, {completed!r}")
    last_delivery = completed["delivery_id"]
    await _call(alice, "get_state", {})

    # Closeout collection and disposition task.
    await _call(alice, "request_closeout_reports", {"run_id": run_id})
    requested = await _call(bob, "await_assignment", {})
    if not isinstance(requested, dict) or requested.get("closeout_requested") is not True:
        raise RuntimeError(f"bob did not receive the closeout request: {requested!r}")
    await _call(
        bob,
        "submit_closeout_report",
        {"run_id": run_id, "report": WORKER_CLOSEOUT_REPORT},
    )
    requested = await _call(charlie, "await_assignment", {})
    if not isinstance(requested, dict) or requested.get("closeout_requested") is not True:
        raise RuntimeError(f"charlie did not receive the closeout request: {requested!r}")
    await _call(
        charlie,
        "submit_closeout_report",
        {"run_id": run_id, "report": WORKER_CLOSEOUT_REPORT},
    )
    report_event = await _alice_event(alice, ack=last_delivery)
    if report_event.get("kind") != "closeout_report_submitted":
        raise RuntimeError(f"expected closeout_report_submitted, got {report_event!r}")
    second_report_event = await _alice_event(alice, ack=report_event["delivery_id"])
    if second_report_event.get("kind") != "closeout_report_submitted":
        raise RuntimeError(
            f"expected second closeout_report_submitted, got {second_report_event!r}"
        )
    last_delivery = second_report_event["delivery_id"]
    await _call(alice, "get_closeout_reports", {"run_id": run_id})

    closeout = await _assign(
        alice,
        agent="bob",
        role="closeout",
        title="CLOSE OUT for #1056",
        instructions=CLOSEOUT_INSTRUCTIONS,
        event_id=int(second_report_event["id"]),
    )
    assigned = await _call(bob, "await_assignment", {})
    if assigned.get("task_id") != closeout["id"] or assigned.get("role") != "closeout":
        raise RuntimeError(f"bob received the wrong closeout assignment: {assigned!r}")
    await _call(bob, "get_role_guide", {"role": "closeout"})
    await _call(bob, "report_progress", {"task_id": closeout["id"], "note": CLOSEOUT_NOTE})
    await _call(
        bob,
        "submit_result",
        {"task_id": closeout["id"], "result": CLOSEOUT_RESULT},
    )
    progress = await _alice_event(alice, ack=last_delivery)
    completed = await _alice_event(alice, ack=progress["delivery_id"])
    if progress.get("kind") != "task_progress" or completed.get("kind") != "task_completed":
        raise RuntimeError(f"unexpected closeout events: {progress!r}, {completed!r}")
    last_delivery = completed["delivery_id"]
    await _call(
        alice,
        "submit_closeout_report",
        {"run_id": run_id, "report": ALICE_CLOSEOUT_REPORT},
    )
    await _call(
        alice,
        "log_decision",
        {
            "summary": "Replay merge",
            "rationale": "The replay gate reported the approved head merged.",
            "key": "merge:replay",
        },
    )
    # Advance the frozen clock only for the terminal write so hub-report's
    # [created, finish] window still spans the bridges' real telemetry times.
    clock.now = clock.now + timedelta(days=1)
    await _call(
        alice,
        "set_workflow_status",
        {"status": "done", "summary": WORKFLOW_DONE_SUMMARY, "run_id": run_id},
    )
    released = await _call(bob, "await_assignment", {})
    if not isinstance(released, dict) or released.get("release") is not True:
        raise RuntimeError(f"bob did not receive the release marker: {released!r}")
    released = await _call(charlie, "await_assignment", {})
    if not isinstance(released, dict) or released.get("release") is not True:
        raise RuntimeError(f"charlie did not receive the release marker: {released!r}")
    await _call(alice, "get_state", {})
    return run_id


def _run_hub_report(state_dir: Path, run_id: str, fmt: str) -> str:
    command = [
        sys.executable,
        str(HUB_REPORT),
        "--state-dir",
        str(state_dir),
        "--run-id",
        run_id,
        "--format",
        fmt,
    ]
    result = subprocess.run(
        command,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"hub-report.py --format {fmt} exited {result.returncode}: "
            f"{result.stderr.strip()[:500]}"
        )
    return result.stdout


def _exclusion_summary(
    state_dir: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[tuple[str, str, str], dict[str, int]]]:
    """Heartbeat and timeout rows, plus what to subtract from hub-report rows."""

    heartbeat: dict[tuple[str, str, str, str, str], dict[str, int]] = defaultdict(
        lambda: {"calls": 0, "bytes_in": 0, "bytes_out": 0, "content_bytes": 0, "repeat_bytes": 0}
    )
    timeout: dict[tuple[str, str, str, str, str], dict[str, int]] = defaultdict(
        lambda: {"calls": 0, "bytes_in": 0, "bytes_out": 0, "content_bytes": 0, "repeat_bytes": 0}
    )
    subtract: dict[tuple[str, str, str], dict[str, int]] = defaultdict(
        lambda: {"calls": 0, "bytes_in": 0, "bytes_out": 0, "content_bytes": 0, "repeat_bytes": 0}
    )
    database_path = state_dir / "hub.db"
    mcp_call_log_actors: set[str] = set()
    with closing(sqlite3.connect(database_path)) as connection:
        connection.row_factory = sqlite3.Row
        rows = [dict(row) for row in connection.execute("SELECT * FROM call_log ORDER BY id")]
    for row in rows:
        boundary = str(row["boundary"])
        actor = str(row["actor"])
        tool = str(row["tool"])
        outcome = str(row["outcome"])
        if boundary == "mcp":
            mcp_call_log_actors.add(actor)
        values = {
            "calls": 1,
            "bytes_in": int(row["bytes_in"] or 0),
            "bytes_out": int(row["bytes_out"] or 0),
            "content_bytes": int(row["content_bytes"] or 0),
            "repeat_bytes": int(row["repeat_bytes"] or 0),
        }
        if tool == "heartbeat":
            bucket = heartbeat[("call_log", boundary, actor, tool, outcome)]
            for key, value in values.items():
                bucket[key] += value
            continue
        if outcome in ("timeout", "null_event"):
            bucket = timeout[("call_log", boundary, actor, tool, outcome)]
            for key, value in values.items():
                bucket[key] += value
            target = subtract[(boundary, actor, tool)]
            for key, value in values.items():
                target[key] += value

    for path in sorted(state_dir.parent.glob("*-telemetry.jsonl")):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            agent = record.get("agent")
            if record.get("event") == "heartbeat":
                if isinstance(agent, str):
                    bucket = heartbeat[("telemetry", "telemetry", agent, "heartbeat", "event")]
                    bucket["calls"] += 1
                continue
            if record.get("event") != "tool_call" or record.get("phase") == "start":
                continue
            tool = str(record.get("tool", "unknown"))
            actor = str(agent or "unknown")
            outcome = (
                "error"
                if record.get("phase") == "error"
                else str(record.get("outcome") or "success")
            )
            values = {
                "calls": 1,
                "bytes_in": int(record.get("mcp_request_bytes") or 0),
                "bytes_out": int(record.get("mcp_result_bytes") or 0),
                "content_bytes": int(record.get("mcp_result_bytes") or 0),
                "repeat_bytes": int(record.get("repeat_bytes") or 0),
            }
            if tool == "heartbeat":
                bucket = heartbeat[("telemetry", "mcp", actor, tool, outcome)]
                for key, value in values.items():
                    bucket[key] += value
                continue
            if outcome in ("timeout", "null_event") and actor not in mcp_call_log_actors:
                bucket = timeout[("telemetry", "mcp", actor, tool, outcome)]
                for key, value in values.items():
                    bucket[key] += value
                target = subtract[("mcp", actor, tool)]
                for key, value in values.items():
                    target[key] += value

    def rows_out(
        source: dict[tuple[str, str, str, str, str], dict[str, int]],
    ) -> list[dict[str, Any]]:
        return [
            {
                "source": key[0],
                "boundary": key[1],
                "actor": key[2],
                "tool": key[3],
                "outcome": key[4],
                **values,
            }
            for key, values in sorted(source.items())
        ]

    return rows_out(heartbeat), rows_out(timeout), subtract


def _deterministic_per_tool(
    report_per_tool: list[dict[str, Any]],
    subtract: dict[tuple[str, str, str], dict[str, int]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in report_per_tool:
        key = (str(row["boundary"]), str(row["actor"]), str(row["tool"]))
        sub = subtract.get(key)
        item = dict(row)
        if sub is not None:
            for field in ("calls", "bytes_in", "bytes_out", "content_bytes", "repeat_bytes"):
                item[field] = int(item[field]) - sub[field]
            item["empty_outcomes"] = max(0, int(item["empty_outcomes"]) - sub["calls"])
        calls = int(item["calls"])
        if calls <= 0:
            continue
        item["out_per_call"] = round(int(item["bytes_out"]) / calls, 1)
        item["empty_outcome_share"] = round(int(item["empty_outcomes"]) / calls, 3)
        rows.append(item)
    return rows


async def _wait_for_alice_accounting(database_path: Path) -> None:
    """Wait until the bridge has shipped Alice's final MCP accounting rows.

    The stdio bridge writes a tool result before it observes and queues that
    result's accounting row. Closing the bridge immediately can race the last
    row, so wait for the last tool's row in ``call_log`` before closing the
    session; the hub stays up. This waits on state, not on pacing.
    """

    uri = database_path.resolve().as_uri() + "?mode=ro"
    deadline = asyncio.get_running_loop().time() + REPLAY_BUDGET_S

    def shipped() -> bool:
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
                row = connection.execute(
                    "SELECT COUNT(*) FROM call_log"
                    " WHERE boundary = 'mcp' AND actor = 'alice' AND tool = 'get_state'"
                ).fetchone()
        except sqlite3.OperationalError:
            return False
        return row is not None and int(row[0]) >= ALICE_STATE_CALLS

    while not shipped():
        if asyncio.get_running_loop().time() >= deadline:
            raise RuntimeError("timed out waiting for Alice's MCP accounting flush")
        await asyncio.sleep(0.01)


async def _collect(state_dir: Path, run_id: str) -> dict[str, Any]:
    report_json = _run_hub_report(state_dir, run_id, "json")
    report_markdown = _run_hub_report(state_dir, run_id, "md")
    report = json.loads(report_json)
    heartbeat_rows, timeout_rows, subtract = _exclusion_summary(state_dir)
    per_tool = _deterministic_per_tool(report.get("per_tool", []), subtract)
    return {
        "kind": "m6-replay: scripted deterministic multi-round byte replay",
        "run_id": run_id,
        "roles": report.get("roles", []),
        "per_tool": per_tool,
        "heartbeat_rows": heartbeat_rows,
        "timeout_rows": timeout_rows,
        "hub_report": report,
        "hub_report_markdown": report_markdown,
        "notes": [
            "Bridge cwd is <run_dir>/bridge-cwd and staged bridge sources are "
            "under <run_dir>/pkg, never the checkout; reported workspace_path "
            "and source identity therefore depend only on the temp-root path "
            "length, so back-to-back runs sharing a temp root are byte-identical.",
            "Raw per-role bytes include heartbeat and timeout/null-event rows; "
            "per_tool excludes both and they are listed separately.",
        ],
    }


async def replay() -> dict[str, Any]:
    """Run one fresh deterministic replay and return its measurements."""

    # Windows can briefly refuse to unlink a just-closed SQLite file; cleanup
    # must not turn a successful replay into a failed command.
    with tempfile.TemporaryDirectory(
        prefix="robomate-m6-replay-", ignore_cleanup_errors=True
    ) as temporary:
        run_dir = Path(temporary)
        clock = ReplayClock(datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=1))
        with _isolated_environment(run_dir):
            state_dir = run_dir / "state"
            _stage_bridge_sources(run_dir)
            async with _hub(run_dir, clock) as url, AsyncExitStack() as stack:
                sessions = {
                    name: await _open_bridge(stack, name, url, run_dir)
                    for name in ("alice", "bob", "charlie")
                }
                async with asyncio.timeout(REPLAY_BUDGET_S):
                    run_id = await _drive(sessions, clock)
                await _wait_for_alice_accounting(state_dir / "hub.db")
            # The hub is stopped now, so its lifespan flushed all buffered
            # call_log rows (including the bridges' shutdown detach heartbeats)
            # before hub-report reads the database.
            return await _collect(state_dir, run_id)


def _table(headers: list[str], rows: list[list[str]]) -> list[str]:
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "---|" * len(headers),
    ]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return lines


def _role_markdown(roles: list[dict[str, Any]]) -> list[str]:
    return _table(
        [
            "actor",
            "role",
            "tasks",
            "rounds",
            "calls",
            "heartbeats",
            "mcp_in",
            "mcp_out",
            "content",
            "repeat",
            "a2a_in",
            "a2a_out",
        ],
        [
            [
                str(item["actor"]),
                str(item["role"]),
                str(item["tasks"]),
                str(item["rounds"]),
                str(item["calls"]),
                str(item["heartbeats"]),
                str(item["bytes"]["mcp_bytes_in"]),
                str(item["bytes"]["mcp_bytes_out"]),
                str(item["bytes"]["mcp_content_bytes"]),
                str(item["bytes"]["mcp_repeat_bytes"]),
                str(item["bytes"]["a2a_bytes_in"]),
                str(item["bytes"]["a2a_bytes_out"]),
            ]
            for item in roles
        ],
    )


def _tool_markdown(rows: list[dict[str, Any]]) -> list[str]:
    return _table(
        [
            "boundary",
            "actor",
            "tool",
            "calls",
            "bytes_in",
            "bytes_out",
            "content_bytes",
            "repeat_bytes",
            "empty_outcomes",
        ],
        [
            [
                str(item["boundary"]),
                str(item["actor"]),
                str(item["tool"]),
                str(item["calls"]),
                str(item["bytes_in"]),
                str(item["bytes_out"]),
                str(item["content_bytes"]),
                str(item["repeat_bytes"]),
                str(item["empty_outcomes"]),
            ]
            for item in rows
        ],
    )


def _excluded_markdown(rows: list[dict[str, Any]]) -> list[str]:
    if not rows:
        return ["None recorded."]
    return _table(
        [
            "source",
            "boundary",
            "actor",
            "tool",
            "outcome",
            "calls",
            "bytes_in",
            "bytes_out",
            "content_bytes",
            "repeat_bytes",
        ],
        [
            [
                str(item["source"]),
                str(item["boundary"]),
                str(item["actor"]),
                str(item["tool"]),
                str(item["outcome"]),
                str(item["calls"]),
                str(item["bytes_in"]),
                str(item["bytes_out"]),
                str(item["content_bytes"]),
                str(item["repeat_bytes"]),
            ]
            for item in rows
        ],
    )


def render_markdown(data: dict[str, Any]) -> str:
    lines = [
        "# M6 Step 1b deterministic multi-round replay",
        "",
        "Scripted substitute (no LLM, no external network). A real in-process hub with",
        "call accounting and three real `robomate mcp` bridges ran the fixed workflow.",
        "Per-role and per-tool figures come from `scripts/hub-report.py --run-id`.",
        "",
        "## Per-role bytes (raw; includes heartbeat and timeout/null-event rows)",
        "",
        "These role totals are hub-report's unfiltered figures: they include the",
        "heartbeat and timeout/null-event rows listed after the per-tool table.",
        "",
        *_role_markdown(data["roles"]),
        "",
        "## Deterministic non-heartbeat, non-timeout per-tool bytes",
        "",
        *_tool_markdown(data["per_tool"]),
        "",
        "## Heartbeat rows (excluded from per-tool)",
        "",
        *_excluded_markdown(data["heartbeat_rows"]),
        "",
        "## Timeout/null-event rows (excluded from per-tool)",
        "",
        *_excluded_markdown(data["timeout_rows"]),
        "",
        "Notes:",
        *(f"- {note}" for note in data.get("notes", [])),
        "",
        "## Full hub-report Markdown for this run",
        "",
        data["hub_report_markdown"].rstrip(),
        "",
    ]
    return "\n".join(lines)


def render_text(data: dict[str, Any]) -> str:
    lines = [
        "M6 Step 1b deterministic replay",
        f"run_id: {data['run_id']}",
        "",
        "per-role bytes (raw hub-report totals; include heartbeat and timeout/null-event rows):",
        *(
            f"  {item['actor']} ({item['role']}): "
            f"mcp_in={item['bytes']['mcp_bytes_in']} "
            f"mcp_out={item['bytes']['mcp_bytes_out']} "
            f"content={item['bytes']['mcp_content_bytes']} "
            f"repeat={item['bytes']['mcp_repeat_bytes']} "
            f"a2a_in={item['bytes']['a2a_bytes_in']} "
            f"a2a_out={item['bytes']['a2a_bytes_out']}"
            for item in data["roles"]
        ),
        "",
        "non-heartbeat, non-timeout per-tool bytes:",
        *(f"  {item}" for item in data["per_tool"]),
        "",
        "heartbeat rows (excluded):",
        *(f"  {item}" for item in data["heartbeat_rows"]),
        "",
        "timeout/null-event rows (excluded):",
        *(f"  {item}" for item in data["timeout_rows"]),
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--format", choices=("text", "json", "md"), default="text")
    args = parser.parse_args(argv)
    data = asyncio.run(replay())
    if args.format == "json":
        sys.stdout.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
    elif args.format == "md":
        sys.stdout.write(render_markdown(data))
    else:
        sys.stdout.write(render_text(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
