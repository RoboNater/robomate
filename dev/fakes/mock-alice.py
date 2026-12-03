#!/usr/bin/env python3
"""Mock Alice orchestrator driving one task through a worker (spec §4.3, §7 Step 4).

Usage:
    # 1. MCP mode: connects through the orchestrator bridge to the robomate up
    # hub that --hub names (name, hub_id or checkout path), or to
    # ROBOMATE_HUB_URL with ROBOMATE_TOKEN_FILE; never to a hub it was not given:
    python dev/fakes/mock-alice.py --mcp --hub my-hub --agent bob --harness claude-code
    python dev/fakes/mock-alice.py --mcp --hub /path/to/checkout --agent charlie --harness codex

    # 2. Database mode: runs against an existing HubStore database.
    # Note: Cross-process database polling only re-evaluates holds at timeout deadlines
    # (spec §2: Alice MCP tools run in-process with the hub): a --db drive against a
    # hub in another process sees each event only when its hold slice ends, up to
    # 2 s while waiting for check-in and up to 5 s per slice while driving the task.
    # Nothing is lost, --endurance is unaffected, and --mcp gives responsive handoffs.
    python dev/fakes/mock-alice.py --db /path/to/hub.db --agent bob --harness claude-code

    # 3. Step 4B endurance mode against a separately running HTTP hub/worker.
    # Production guardrails require >=3 cycles and >=30 minutes. Point both
    # --telemetry-log here and HUB_TELEMETRY_LOG in the worker at the same file.
    python dev/fakes/mock-alice.py --db /path/to/hub.db --agent bob \
        --harness claude-code --timeout 300 --endurance \
        --telemetry-log /absolute/path/endurance-worker.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shlex
import sys
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from time import monotonic, sleep
from typing import Any, Protocol

from agent_hub.database import initialize_database
from agent_hub.merge_gate import ForgeGate, PrState
from agent_hub.store import DEFAULT_GOAL, HubStore
from agent_hub_common import (
    AgentStatus,
    ConfigurationError,
    EventKind,
    HubSettings,
    TaskRole,
    TaskState,
)
from agent_hub_common.discovery import select_hub, verify_local_hub
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

DUMMY_PR_HEAD_SHA = "0123456789abcdef0123456789abcdef01234567"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [Alice] %(levelname)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("mock-alice")


def _extract_tool_data(tool_result: Any) -> Any:
    if hasattr(tool_result, "structuredContent") and tool_result.structuredContent is not None:
        return tool_result.structuredContent
    if hasattr(tool_result, "content") and tool_result.content:
        text = tool_result.content[0].text
        try:
            return json.loads(text)
        except Exception:
            return text
    return {}


async def _call(
    session: ClientSession,
    name: str,
    arguments: dict[str, Any] | None = None,
) -> Any:
    result = await session.call_tool(name, arguments or {})
    if getattr(result, "isError", False):
        error_msg = ""
        if hasattr(result, "content") and result.content:
            error_msg = "; ".join(getattr(item, "text", str(item)) for item in result.content)
        raise RuntimeError(f"Tool {name} failed: {error_msg or result}")
    return _extract_tool_data(result)


async def _call_dict(
    session: ClientSession,
    name: str,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data = await _call(session, name, arguments)
    if not isinstance(data, dict):
        raise RuntimeError(f"Tool {name} returned {type(data).__name__}, expected an object")
    return data


class AliceCrashError(RuntimeError):
    """Raised to simulate Alice crashing."""


ENDURANCE_QUESTION = "May I continue the endurance probe?"


def _long_work_action(harness: str | None, duration_s: float) -> str:
    if harness == "claude-code":
        return (
            f"Run exactly `sleep {duration_s}` once with Bash using "
            "run_in_background=true, then immediately call TaskOutput exactly once for that "
            "task with block=true and a timeout higher than the sleep duration. Do not use "
            "`wait`, Read, a polling loop, or another sleep. Call no hub MCP tool until "
            "TaskOutput reports completion; the worker-mcp timer must keep you alive "
            "independently."
        )
    return (
        f"Run exactly `sleep {duration_s}` as one foreground shell command, setting the "
        "shell-tool timeout higher than the sleep duration. Do not background it and do not "
        "use a polling loop. Call no hub MCP tool until it finishes; the worker-mcp timer must "
        "keep you alive independently."
    )


def _part_kind(part: dict[str, Any]) -> Any:
    root = part.get("root")
    normalized = root if isinstance(root, dict) else part
    metadata = normalized.get("metadata")
    return metadata.get("hub.kind") if isinstance(metadata, dict) else None


def _verify_endurance_rows(
    store: HubStore,
    expected_agent: str,
    task_ids: list[str],
    prior_task_ids: set[str],
) -> dict[str, int]:
    """Prove retries did not duplicate durable assignments or mutations."""

    current_ids = {task.id for task in store.tasks() if task.assignee == expected_agent}
    new_ids = current_ids - prior_task_ids
    if new_ids != set(task_ids):
        raise RuntimeError(
            f"Expected exactly {len(task_ids)} new tasks, found {len(new_ids)}: {new_ids}"
        )

    totals = {"assignments": 0, "questions": 0, "replies": 0, "results": 0}
    for cycle, task_id in enumerate(task_ids):
        counts = {key: 0 for key in totals}
        for message in store.task_history(task_id):
            kinds = [_part_kind(part) for part in message.parts if isinstance(part, dict)]
            if message.direction == "from_alice" and "assignment" in kinds:
                counts["assignments"] += 1
            if message.direction == "to_alice" and "question" in kinds:
                counts["questions"] += 1
            if message.direction == "from_alice" and "reply" in kinds:
                counts["replies"] += 1
            if message.direction == "to_alice" and "result" in kinds:
                counts["results"] += 1

        expected = {
            "assignments": 1,
            "questions": 1 if cycle == 0 else 0,
            "replies": 1 if cycle == 0 else 0,
            "results": 1,
        }
        if counts != expected:
            raise RuntimeError(f"Duplicate-row check failed for cycle {cycle + 1}: {counts}")
        for key, count in counts.items():
            totals[key] += count
    return totals


def _telemetry_time(record: dict[str, Any]) -> float:
    value = record.get("timestamp")
    if not isinstance(value, str):
        raise RuntimeError("Telemetry record has no timestamp")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError as exc:
        raise RuntimeError(f"Telemetry record has invalid timestamp {value!r}") from exc


def verify_endurance_telemetry(
    path: Path,
    long_task_id: str,
    worker_instance_id: str,
    lost_after_s: float,
) -> dict[str, int | float]:
    """Check current-worker telemetry for retries and heartbeat-covered long work."""

    try:
        decoded = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not read endurance telemetry {path}: {exc}") from exc
    records = [
        record
        for record in decoded
        if isinstance(record, dict) and record.get("worker_instance_id") == worker_instance_id
    ]
    if not records:
        raise RuntimeError(f"Telemetry has no records for worker instance {worker_instance_id!r}")

    successful = [
        record
        for record in records
        if record.get("event") == "tool_call" and record.get("phase") == "success"
    ]
    assignment_timeouts = sum(
        record.get("tool") == "await_assignment" and record.get("outcome") == "timeout"
        for record in successful
    )
    question_timeouts = sum(
        record.get("tool") == "ask_orchestrator" and record.get("outcome") == "timeout"
        for record in successful
    )
    long_task_heartbeats = sum(
        record.get("event") == "heartbeat"
        and record.get("phase") == "success"
        and record.get("accepted") is True
        and record.get("current_task_id") == long_task_id
        for record in records
    )
    session_records = [record for record in records if record.get("event") == "session_started"]
    heartbeat_s = session_records[0].get("heartbeat_s") if session_records else None
    if not isinstance(heartbeat_s, (int, float)) or heartbeat_s <= 0:
        raise RuntimeError("Telemetry has no valid heartbeat interval for the current worker")
    tool_times = sorted(
        _telemetry_time(record) for record in records if record.get("event") == "tool_call"
    )
    heartbeat_times = sorted(
        _telemetry_time(record)
        for record in records
        if record.get("event") == "heartbeat"
        and record.get("phase") == "success"
        and record.get("accepted") is True
        and record.get("current_task_id") == long_task_id
    )
    long_work_tool_gap_s = 0.0
    max_heartbeat_gap_s = 0.0
    for before, after in pairwise(tool_times):
        tool_gap_s = after - before
        if tool_gap_s <= lost_after_s:
            continue
        covering = [timestamp for timestamp in heartbeat_times if before < timestamp < after]
        if len(covering) < 2:
            continue
        heartbeat_gaps = [right - left for left, right in pairwise([before, *covering, after])]
        coverage_gap_s = max(heartbeat_gaps)
        if coverage_gap_s <= heartbeat_s * 2:
            long_work_tool_gap_s = max(long_work_tool_gap_s, tool_gap_s)
            max_heartbeat_gap_s = max(max_heartbeat_gap_s, coverage_gap_s)
    releases = sum(
        record.get("tool") == "await_assignment" and record.get("outcome") == "release"
        for record in successful
    )
    if assignment_timeouts < 1:
        raise RuntimeError("Telemetry has no await_assignment timeout/retry evidence")
    if question_timeouts < 1:
        raise RuntimeError("Telemetry has no ask_orchestrator timeout/retry evidence")
    if long_task_heartbeats < 1:
        raise RuntimeError("Telemetry has no accepted heartbeat during the long work interval")
    if long_work_tool_gap_s <= lost_after_s:
        raise RuntimeError(
            "Telemetry has no heartbeat-covered gap between worker tool calls longer than "
            f"HUB_LOST_AFTER_S={lost_after_s:g}"
        )
    if releases < 1:
        raise RuntimeError("Telemetry has no clean release acknowledgement")
    return {
        "assignment_timeouts": assignment_timeouts,
        "question_timeouts": question_timeouts,
        "long_task_heartbeats": long_task_heartbeats,
        "long_work_tool_gap_s": round(long_work_tool_gap_s, 3),
        "max_heartbeat_gap_s": round(max_heartbeat_gap_s, 3),
        "releases": releases,
        "tool_errors": sum(
            record.get("event") == "tool_call" and record.get("phase") == "error"
            for record in records
        ),
        "transport_retries": sum(record.get("event") == "retry" for record in records),
    }


def wait_for_endurance_telemetry(
    path: Path,
    long_task_id: str,
    worker_instance_id: str,
    lost_after_s: float,
    timeout_s: float,
) -> dict[str, int | float]:
    """Wait for the released worker's final telemetry record, then verify it."""

    deadline = monotonic() + timeout_s
    last_error: RuntimeError | None = None
    while monotonic() < deadline:
        try:
            return verify_endurance_telemetry(path, long_task_id, worker_instance_id, lost_after_s)
        except RuntimeError as exc:
            last_error = exc
            sleep(0.5)
    raise last_error or RuntimeError(f"No endurance telemetry appeared at {path}")


async def drive_endurance(
    store: HubStore,
    expected_agent: str,
    *,
    expected_harness: str | None = None,
    cycles: int = 3,
    min_elapsed_s: float = 1800.0,
    assignment_delay_s: float = 45.0,
    cycle_gap_s: float = 480.0,
    worker_hold_s: float = 20.0,
    question_hold_s: float = 20.0,
    question_reply_delay_s: float = 30.0,
    long_work_s: float = 210.0,
    lost_after_s: float = 180.0,
    checkin_timeout_s: float = 300.0,
) -> dict[str, Any]:
    """Drive the Step 4B multi-cycle, long-running worker scenario."""

    if cycles < 3:
        raise ValueError("Endurance scenario requires at least 3 cycles")
    if assignment_delay_s <= worker_hold_s:
        raise ValueError("assignment_delay_s must exceed worker_hold_s")
    if question_reply_delay_s <= question_hold_s:
        raise ValueError("question_reply_delay_s must exceed question_hold_s")
    if long_work_s <= lost_after_s:
        raise ValueError("long_work_s must exceed lost_after_s")

    workflow = store.get_state()["workflow"]
    if workflow is None or workflow["status"] in ("done", "abandoned"):
        store.start_workflow(DEFAULT_GOAL)

    logger.info("Endurance Alice waiting for worker %r to check in...", expected_agent)
    checkin_deadline = monotonic() + checkin_timeout_s
    agent = store.agent_by_name(expected_agent)
    while (
        agent is None or agent.status == AgentStatus.RELEASED
    ) and monotonic() < checkin_deadline:
        await asyncio.sleep(0.1)
        agent = store.agent_by_name(expected_agent)
    if agent is None or agent.status == AgentStatus.RELEASED:
        raise TimeoutError(
            f"Endurance Alice: worker {expected_agent!r} did not check in within "
            f"{checkin_timeout_s:g} s"
        )
    if expected_harness is not None and agent.harness != expected_harness:
        raise ValueError(
            f"Worker {expected_agent!r} checked in with harness {agent.harness!r}, "
            f"expected {expected_harness!r}"
        )
    if not agent.worker_instance_id:
        raise RuntimeError(f"Worker {expected_agent!r} has no worker instance ID")
    worker_instance_id = agent.worker_instance_id

    started = monotonic()
    prior_task_ids = {task.id for task in store.tasks() if task.assignee == expected_agent}
    logger.info(
        "Worker checked in; delaying first assignment %.1fs to force an await timeout",
        assignment_delay_s,
    )
    await asyncio.sleep(assignment_delay_s)

    task_ids: list[str] = []
    long_interval_s = 0.0
    heartbeat_before = ""
    heartbeat_after = ""
    last_delivery_id: str | None = None
    per_task_timeout_s = max(300.0, long_work_s + question_reply_delay_s + 120.0)

    for cycle in range(cycles):
        if cycle:
            logger.info(
                "Cycle %d complete; waiting %.1fs before the next assignment", cycle, cycle_gap_s
            )
            await asyncio.sleep(cycle_gap_s)

        if cycle == 0:
            action = (
                f"Call ask_orchestrator for this task with question {ENDURANCE_QUESTION!r} "
                f"and timeout_s={question_hold_s}. When it times out, call ask_orchestrator again "
                "with the identical question until Alice replies."
            )
        elif cycle == 1:
            action = _long_work_action(expected_harness, long_work_s)
        else:
            action = "Complete this cycle immediately."
        instructions = (
            f"Endurance probe cycle {cycle + 1} of {cycles}. Do not edit repository files. "
            f"{action} Then call submit_result once with an ImplementerResult whose outcome is "
            "completed, summary names this cycle, pr_url is "
            "https://github.com/RoboNater/robo-agents/pull/30, and head_sha is "
            "0123456789abcdef0123456789abcdef01234567. After completion, keep looping on "
            f"await_assignment(timeout_s={worker_hold_s}); retry every timeout until release."
        )
        task = store.assign_task(
            expected_agent,
            "implementer",
            f"Endurance cycle {cycle + 1}",
            instructions,
            lease_min=max(30.0, (long_work_s + 300.0) / 60.0),
        )
        task_ids.append(task.id)
        assigned_at = monotonic()
        if cycle == 1:
            current = store.agent_by_name(expected_agent)
            heartbeat_before = current.last_heartbeat if current is not None else ""
        logger.info("Assigned endurance cycle %d: %s", cycle + 1, task.id)

        replied = False
        task_deadline = monotonic() + per_task_timeout_s
        finished = False
        while monotonic() < task_deadline:
            event = await store.wait_for_event(timeout_s=0.5, ack=last_delivery_id)
            last_delivery_id = None
            if event is None:
                continue
            last_delivery_id = event.delivery_id
            if event.kind == EventKind.WORKER_QUESTION and event.payload.get("task_id") == task.id:
                if cycle != 0:
                    raise RuntimeError(f"Unexpected question during cycle {cycle + 1}")
                if not replied:
                    logger.info(
                        "Holding question reply %.1fs to force ask_orchestrator timeout/retry",
                        question_reply_delay_s,
                    )
                    await asyncio.sleep(question_reply_delay_s)
                    message_id = event.payload.get("message_id")
                    if not isinstance(message_id, int):
                        raise RuntimeError("worker_question event has no integer message_id")
                    applied = store.reply(
                        task.id,
                        "Approved. Continue the endurance probe.",
                        message_id=message_id,
                    )
                    if not applied:
                        raise RuntimeError("Endurance question reply was not applied")
                    replied = True
            elif (
                event.kind in (EventKind.TASK_COMPLETED, EventKind.TASK_FAILED)
                and event.payload.get("task_id") == task.id
            ):
                if event.kind is EventKind.TASK_FAILED:
                    raise RuntimeError(f"Endurance cycle {cycle + 1} failed: {event.payload}")
                finished = True
                break
        if not finished:
            raise TimeoutError(f"Endurance cycle {cycle + 1} did not finish")
        if cycle == 0 and not replied:
            raise RuntimeError("Worker completed cycle 1 without the required question")
        if cycle == 1:
            long_interval_s = monotonic() - assigned_at
            current = store.agent_by_name(expected_agent)
            heartbeat_after = current.last_heartbeat if current is not None else ""
            if long_interval_s < long_work_s:
                raise RuntimeError(
                    f"Long work interval lasted {long_interval_s:.1f}s, "
                    f"expected >= {long_work_s:.1f}s"
                )
            if not heartbeat_before or heartbeat_after <= heartbeat_before:
                raise RuntimeError("Worker heartbeat did not advance during the long work interval")

    remaining = min_elapsed_s - (monotonic() - started)
    if remaining > 0:
        logger.info("Holding release %.1fs so the run reaches its minimum duration", remaining)
        await asyncio.sleep(remaining)
    if last_delivery_id:
        store.ack_event(last_delivery_id)

    elapsed_s = monotonic() - started
    store.release_agent(expected_agent)
    row_counts = _verify_endurance_rows(store, expected_agent, task_ids, prior_task_ids)
    logger.info("Endurance scenario complete; database duplicate checks passed: %s", row_counts)
    return {
        "agent": expected_agent,
        "harness": agent.harness,
        "worker_instance_id": worker_instance_id,
        "elapsed_s": round(elapsed_s, 3),
        "cycles": cycles,
        "task_ids": task_ids,
        "long_work_interval_s": round(long_interval_s, 3),
        "heartbeat_advanced": heartbeat_after > heartbeat_before,
        "row_counts": row_counts,
    }


class AliceBackend(Protocol):
    """The small Alice tool surface used by the reference lifecycle."""

    label: str

    async def start_workflow(self, goal: str, policy: dict[str, Any]) -> dict[str, Any]: ...

    async def get_state(self) -> dict[str, Any]: ...

    async def wait_for_event(self, timeout_s: float, ack: str | None = None) -> dict[str, Any]: ...

    async def assign_task(
        self,
        agent: str,
        role: str,
        title: str,
        instructions: str,
        event_id: int,
        pr_head_sha: str | None = None,
    ) -> dict[str, Any]: ...

    async def reply(self, task_id: str, text: str, message_id: int) -> dict[str, Any]: ...

    async def release_agent(self, agent: str) -> dict[str, Any]: ...

    async def request_closeout_reports(self, run_id: str) -> dict[str, Any]: ...

    async def get_closeout_reports(self, run_id: str) -> dict[str, Any]: ...

    async def submit_closeout_report(
        self, run_id: str, report: dict[str, Any]
    ) -> dict[str, Any]: ...

    async def log_decision(
        self, summary: str, rationale: str, key: str | None
    ) -> dict[str, Any]: ...


class DirectStoreBackend:
    """Alice backend using direct HubStore calls."""

    label = "direct store"

    def __init__(self, store: HubStore) -> None:
        self.store = store

    async def start_workflow(self, goal: str, policy: dict[str, Any]) -> dict[str, Any]:
        workflow_id = self.store.start_workflow(goal, policy)
        workflow = self.store.get_state()["workflow"]
        return {"id": workflow_id, "goal": workflow["goal"], "policy": workflow["policy"]}

    async def get_state(self) -> dict[str, Any]:
        return self.store.get_state()

    async def wait_for_event(self, timeout_s: float, ack: str | None = None) -> dict[str, Any]:
        event = await self.store.wait_for_event(timeout_s=timeout_s, ack=ack)
        return {"event": None if event is None else asdict(event)}

    async def assign_task(
        self,
        agent: str,
        role: str,
        title: str,
        instructions: str,
        event_id: int,
        pr_head_sha: str | None = None,
    ) -> dict[str, Any]:
        task = asdict(
            self.store.assign_task(
                agent,
                role,
                title,
                instructions,
                pr_head_sha=pr_head_sha,
                source_event_id=event_id,
            )
        )
        await asyncio.sleep(0)
        return task

    async def reply(self, task_id: str, text: str, message_id: int) -> dict[str, Any]:
        applied = self.store.reply(task_id, text, message_id)
        await asyncio.sleep(0)
        return {"ok": True, "applied": applied}

    async def release_agent(self, agent: str) -> dict[str, Any]:
        released = asdict(self.store.release_agent(agent))
        await asyncio.sleep(0)
        return released

    async def request_closeout_reports(self, run_id: str) -> dict[str, Any]:
        return self.store.request_closeout_reports(run_id, "mock-alice", "mock-session", 100)

    async def get_closeout_reports(self, run_id: str) -> dict[str, Any]:
        return self.store.get_closeout_reports(run_id)

    async def submit_closeout_report(self, run_id: str, report: dict[str, Any]) -> dict[str, Any]:
        return self.store.submit_closeout_report(
            run_id, "mock-alice", "mock-session", "orchestrator", report
        )

    async def log_decision(self, summary: str, rationale: str, key: str | None) -> dict[str, Any]:
        return {
            "id": self.store.log_decision(
                summary, rationale, key=key, actor="mock-alice", session=None
            )
        }


class McpBackend:
    """Alice backend using the public MCP tools."""

    label = "MCP"

    def __init__(self, session: ClientSession) -> None:
        self.session = session

    async def start_workflow(self, goal: str, policy: dict[str, Any]) -> dict[str, Any]:
        return await _call_dict(
            self.session, "start_workflow", {"statement": goal, "policy": policy}
        )

    async def get_state(self) -> dict[str, Any]:
        return await _call_dict(self.session, "get_state")

    async def wait_for_event(self, timeout_s: float, ack: str | None = None) -> dict[str, Any]:
        arguments: dict[str, Any] = {"timeout_s": timeout_s}
        if ack is not None:
            arguments["ack"] = ack
        return await _call_dict(self.session, "wait_for_event", arguments)

    async def assign_task(
        self,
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
        return await _call_dict(self.session, "assign_task", arguments)

    async def reply(self, task_id: str, text: str, message_id: int) -> dict[str, Any]:
        return await _call_dict(
            self.session,
            "reply",
            {"task_id": task_id, "text": text, "message_id": message_id},
        )

    async def release_agent(self, agent: str) -> dict[str, Any]:
        return await _call_dict(self.session, "release_agent", {"agent": agent})

    async def request_closeout_reports(self, run_id: str) -> dict[str, Any]:
        return await _call_dict(
            self.session, "request_closeout_reports", {"run_id": run_id, "timeout_s": 100}
        )

    async def get_closeout_reports(self, run_id: str) -> dict[str, Any]:
        return await _call_dict(self.session, "get_closeout_reports", {"run_id": run_id})

    async def submit_closeout_report(self, run_id: str, report: dict[str, Any]) -> dict[str, Any]:
        return await _call_dict(
            self.session, "submit_closeout_report", {"run_id": run_id, "report": report}
        )

    async def log_decision(self, summary: str, rationale: str, key: str | None) -> dict[str, Any]:
        return await _call_dict(
            self.session,
            "log_decision",
            {"summary": summary, "rationale": rationale, "key": key},
        )


def _find_agent(state: dict[str, Any], name: str) -> dict[str, Any] | None:
    return next(
        (
            agent
            for agent in state.get("agents") or []
            if isinstance(agent, dict)
            and agent.get("name") == name
            and agent.get("status") != AgentStatus.RELEASED.value
        ),
        None,
    )


def _find_task(state: dict[str, Any], assignee: str) -> dict[str, Any] | None:
    active_states = {
        TaskState.WORKING.value,
        TaskState.SUBMITTED.value,
        TaskState.INPUT_REQUIRED.value,
        TaskState.COMPLETED.value,
        TaskState.FAILED.value,
    }
    return next(
        (
            task
            for task in state.get("tasks") or []
            if isinstance(task, dict)
            and task.get("assignee") == assignee
            and task.get("state") in active_states
        ),
        None,
    )


def _check_harness(agent_name: str, checked_in_harness: Any, expected_harness: str | None) -> None:
    if expected_harness is not None and checked_in_harness != expected_harness:
        raise ValueError(
            f"Worker {agent_name!r} checked in with harness {checked_in_harness!r}, "
            f"expected {expected_harness!r}"
        )
    if expected_harness is not None:
        logger.info("Worker %r harness verified: %s", agent_name, checked_in_harness)


async def drive_one_task_with_backend(
    backend: AliceBackend,
    expected_agent: str,
    role: str = "implementer",
    title: str = "Fix issue #1",
    instructions: str = "Implement the requested changes and add tests.",
    timeout_s: float = 60.0,
    expected_harness: str | None = None,
    crash_at: str | None = None,
    workflow_goal: str = DEFAULT_GOAL,
    policy: dict[str, Any] | None = None,
    collect_closeout: bool = False,
) -> dict[str, Any]:
    """Drive the lifecycle once over either Alice backend, including recovery."""

    state = await backend.get_state()
    workflow = state["workflow"]
    if workflow is None or workflow["status"] in ("done", "abandoned"):
        await backend.start_workflow(workflow_goal, dict(policy or {}))
    elif workflow["goal"] != workflow_goal or workflow["policy"] != dict(policy or {}):
        raise RuntimeError("The live workflow differs from the requested mock goal or policy.")
    logger.info(
        "Alice (%s) is ready. Waiting for worker %r to check in...",
        backend.label,
        expected_agent,
    )
    deadline = asyncio.get_running_loop().time() + timeout_s
    last_delivery_id: str | None = None
    state = await backend.get_state()
    existing_task = _find_task(state, expected_agent)
    known_agent = _find_agent(state, expected_agent)
    agent_name: str | None
    task_finished = False
    result_data: dict[str, Any] = {}

    if existing_task is not None:
        agent_name = expected_agent
        task_id = str(existing_task.get("id") or "")
        _check_harness(
            agent_name,
            None if known_agent is None else known_agent.get("harness"),
            expected_harness,
        )
        logger.info(
            "Worker %r already has task %s (state=%s), resuming...",
            agent_name,
            task_id,
            existing_task.get("state"),
        )
        if existing_task.get("state") in (TaskState.COMPLETED.value, TaskState.FAILED.value):
            result_data = existing_task.get("result") or {}
    else:
        agent_name = None
        checked_in_harness: Any = None
        checkin_event_id: Any = None
        while agent_name is None and asyncio.get_running_loop().time() < deadline:
            if crash_at == "before_ack" and last_delivery_id:
                raise AliceCrashError("Simulated Alice crash before ack")

            state = await backend.get_state()
            known_agent = _find_agent(state, expected_agent)
            timeout_to_use = (
                0.05
                if known_agent is not None and last_delivery_id is None
                else max(0.05, min(2.0, deadline - asyncio.get_running_loop().time()))
            )
            delivered = await backend.wait_for_event(timeout_to_use, last_delivery_id)
            event = delivered.get("event") if isinstance(delivered, dict) else None
            if not isinstance(event, dict):
                if known_agent is not None:
                    unacked = state.get("unacked_delivered") or []
                    source = next(
                        (
                            item
                            for item in unacked
                            if item.get("kind") == EventKind.AGENT_CHECKED_IN.value
                            and (item.get("payload") or {}).get("agent") == expected_agent
                        ),
                        None,
                    )
                    if isinstance(source, dict) and isinstance(source.get("id"), int):
                        agent_name = expected_agent
                        checked_in_harness = known_agent.get("harness")
                        checkin_event_id = source["id"]
                continue

            last_delivery_id = event.get("delivery_id")
            crash_after_delivery(crash_at)
            payload = event.get("payload") or {}
            if event.get("kind") == EventKind.AGENT_CHECKED_IN.value and (
                isinstance(payload, dict) and payload.get("agent") == expected_agent
            ):
                agent_name = expected_agent
                checked_in_harness = payload.get("harness")
                checkin_event_id = event.get("id")

        if agent_name is None:
            raise TimeoutError(
                f"Mock Alice drive: worker {expected_agent!r} did not check in within "
                f"the drive's {timeout_s:g} s budget"
            )
        _check_harness(agent_name, checked_in_harness, expected_harness)

        checkpoint_source = (
            f"event:{checkin_event_id}" if checkin_event_id is not None else f"agent:{agent_name}"
        )
        await backend.log_decision(
            f"Assigned task to {agent_name} for role {role}",
            f"Initial assignment for role {role}",
            f"{checkpoint_source}:assign",
        )
        if not isinstance(checkin_event_id, int):
            raise RuntimeError("Initial assignment has no durable check-in event id")
        pr_head_sha = DUMMY_PR_HEAD_SHA if role in (TaskRole.REVIEWER, TaskRole.REBASE) else None
        task = (
            await backend.assign_task(agent_name, role, title, instructions, checkin_event_id)
            if pr_head_sha is None
            else await backend.assign_task(
                agent_name, role, title, instructions, checkin_event_id, pr_head_sha
            )
        )
        task_id = str(task.get("id") or "")
        logger.info("Task assigned: id=%s title=%r", task_id, title)
        if crash_at == "after_action":
            raise AliceCrashError("Simulated Alice crash after action")

    while not task_finished and asyncio.get_running_loop().time() < deadline:
        if crash_at == "before_ack" and last_delivery_id:
            raise AliceCrashError("Simulated Alice crash before ack")

        terminal_recovery = existing_task is not None and existing_task.get("state") in (
            TaskState.COMPLETED.value,
            TaskState.FAILED.value,
        )
        # Each hold stops at the drive's deadline, so the drive's own budget
        # bounds it, and a timeout below reports that budget truthfully.
        remaining = deadline - asyncio.get_running_loop().time()
        delivered = await backend.wait_for_event(
            0.05 if terminal_recovery else max(0.05, min(5.0, remaining)),
            last_delivery_id,
        )
        event = delivered.get("event") if isinstance(delivered, dict) else None
        if not isinstance(event, dict):
            current = _find_task(await backend.get_state(), expected_agent)
            if (
                current is not None
                and current.get("id") == task_id
                and current.get("state")
                in (
                    TaskState.COMPLETED.value,
                    TaskState.FAILED.value,
                )
            ):
                task_finished = True
                result_data = current.get("result") or {}
            continue

        last_delivery_id = event.get("delivery_id")
        crash_after_delivery(crash_at)

        kind = event.get("kind")
        payload = event.get("payload") or {}
        logger.info("Observed event: %s", kind)
        if kind == EventKind.TASK_PROGRESS.value:
            logger.info("Progress reported: %s", payload.get("note"))
        elif kind == EventKind.WORKER_QUESTION.value:
            question_task_id = str(payload.get("task_id") or "")
            message_id = payload.get("message_id")
            logger.info(
                "Worker asked question on %s: %r",
                question_task_id,
                payload.get("question"),
            )
            if not isinstance(message_id, int):
                raise RuntimeError("worker_question event has no integer message_id")
            await backend.reply(
                question_task_id,
                "Approved. Proceed with the proposed design.",
                message_id,
            )
            logger.info("Alice replied to question on %s", question_task_id)
            if crash_at in ("after_action", "after_reply"):
                raise AliceCrashError("Simulated Alice crash after reply")
        elif kind in (EventKind.TASK_COMPLETED.value, EventKind.TASK_FAILED.value) and (
            payload.get("task_id") == task_id
        ):
            task_finished = True
            result_data = payload
            typed_result = payload.get("result") if isinstance(payload, dict) else None
            typed_result = typed_result if isinstance(typed_result, dict) else {}
            logger.info(
                "Typed result: outcome=%s verdict=%s head_sha=%s",
                typed_result.get("outcome"),
                typed_result.get("verdict"),
                typed_result.get("head_sha") or typed_result.get("reviewed_head_sha"),
            )
            logger.info(
                "Task %s reached terminal state: %s (summary=%r)",
                task_id,
                kind,
                payload.get("summary"),
            )

    if not task_finished:
        # Says "drive", so a driver timeout is never mistaken for a worker's
        # own wait (assignment, reply or release) running out (#231).
        raise TimeoutError(
            f"Mock Alice drive: task {task_id} did not finish within the drive's "
            f"{timeout_s:g} s budget"
        )
    if last_delivery_id:
        await backend.wait_for_event(0.05, last_delivery_id)

    if collect_closeout:
        state = await backend.get_state()
        run_id = state["workflow"]["run_id"]
        worker_names = {a["name"] for a in state["agents"] if a["standing_role"] != "orchestrator"}
        await backend.request_closeout_reports(run_id)
        logger.info("Closeout collection requested for %s", run_id)
        closeout_deadline = asyncio.get_running_loop().time() + timeout_s
        ack = None
        while True:
            reports = await backend.get_closeout_reports(run_id)
            if reports["finalized"]:
                logger.info("Closeout collection finalized externally for %s", run_id)
                result_data["closeout"] = reports
                return result_data
            if not any(
                m["author"] in worker_names and m["reason"] == "awaiting_report"
                for m in reports["missing"]
            ):
                break
            if asyncio.get_running_loop().time() >= closeout_deadline:
                raise TimeoutError(
                    "Mock Alice closeout: workers did not report within drive budget"
                )
            delivery = await backend.wait_for_event(1.0, ack)
            event = delivery.get("event")
            ack = event.get("delivery_id") if event else None
        await backend.submit_closeout_report(
            run_id,
            {
                "summary": "Orchestrated the scripted task and collected worker retrospectives.",
                "outstanding_items": [],
                "lessons": [],
                "claims": [],
            },
        )
        result_data["closeout"] = await backend.get_closeout_reports(run_id)
        for agent in (await backend.get_state())["agents"]:
            if agent["name"] in worker_names and agent["status"] in ("idle", "busy"):
                await backend.release_agent(agent["name"])
    else:
        logger.info("Releasing worker %r...", agent_name)
        await backend.release_agent(agent_name)
    logger.info("Mock Alice session complete.")
    return result_data


def crash_after_delivery(crash_at: str | None) -> None:
    if crash_at == "delivery":
        raise AliceCrashError("Simulated Alice crash at delivery")


async def reconcile_delivery(
    call: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    forge: ForgeGate,
    source: dict[str, Any],
    *,
    implementer: str,
    reviewer: str,
    crash_at: str | None = None,
) -> dict[str, Any]:
    """Drive the scripted PR-delivery cases over the same tools as mock Alice."""
    crash_after_delivery(crash_at)
    state = await call("get_state", {})
    workflow = state["workflow"]
    approved = workflow["approved_sha"]
    pr = await forge.check(workflow["pr_url"], approved)
    reason = (
        f"Run {workflow['run_id']} approved {approved}; forge reports {pr.pr_state} "
        f"at {pr.current_head_sha}, base {pr.base_ref}, merge {pr.merged_sha}."
    )
    await call("log_decision", {"summary": "Reconcile delivery after restart", "rationale": reason})

    if pr.pr_state == PrState.OPEN and pr.current_head_sha and pr.current_head_sha != approved:
        return await call(
            "assign_task",
            {
                "agent": reviewer,
                "role": "reviewer",
                "title": "RE-REVIEW",
                "instructions": "Review the verified current PR head.",
                "event_id": source["id"],
                "pr_head_sha": pr.current_head_sha,
            },
        )
    if pr.pr_state == PrState.MERGED and pr.current_head_sha == approved and pr.merged_sha:
        for task in state["tasks"]:
            if task["role"] == "closeout" and task["state"] != TaskState.CANCELED:
                return task
        return await call(
            "assign_task",
            {
                "agent": implementer,
                "role": "closeout",
                "title": "CLOSE-OUT",
                "instructions": "Resolve the recorded follow-up obligations.",
                "event_id": source["id"],
            },
        )
    return await call("ask_user", {"question": f"{reason} How should this run proceed?"})


async def drive_one_task_mcp(
    session: ClientSession,
    expected_agent: str,
    role: str = "implementer",
    title: str = "Fix issue #1",
    instructions: str = "Implement the requested changes and add tests.",
    timeout_s: float = 60.0,
    expected_harness: str | None = None,
    crash_at: str | None = None,
    collect_closeout: bool = False,
) -> dict[str, Any]:
    """Compatibility wrapper for the shared lifecycle over MCP."""

    return await drive_one_task_with_backend(
        McpBackend(session),
        expected_agent,
        role,
        title,
        instructions,
        timeout_s,
        expected_harness,
        crash_at,
        collect_closeout=collect_closeout,
    )


async def drive_one_task(
    store: HubStore,
    expected_agent: str,
    role: str = "implementer",
    title: str = "Fix issue #1",
    instructions: str = "Implement the requested changes and add tests.",
    timeout_s: float = 60.0,
    expected_harness: str | None = None,
    crash_at: str | None = None,
    collect_closeout: bool = False,
) -> dict[str, Any]:
    """Compatibility wrapper for the shared lifecycle over the direct store."""

    return await drive_one_task_with_backend(
        DirectStoreBackend(store),
        expected_agent,
        role,
        title,
        instructions,
        timeout_s,
        expected_harness,
        crash_at,
        collect_closeout=collect_closeout,
    )


def _parse_cmd(cmd: str) -> list[str]:
    """Parse a shell command string into arguments, supporting Windows paths with spaces."""
    if sys.platform == "win32":
        return [part.strip("\"'") for part in shlex.split(cmd, posix=False)]
    return shlex.split(cmd)


def bridge_launch(selector: str | None) -> tuple[dict[str, str], Path | None]:
    """The bridge's environment and working directory for the hub `selector` names.

    `robomate mcp` attaches only to an explicit URL or the hub of its working
    directory's checkout (#147). A selected hub is checked here, then the
    bridge starts in its checkout, without an explicit URL, so the bridge's
    own discovery checks that hub's identity again before connecting.
    """

    env = dict(os.environ)
    if not selector:
        return env, None
    hub = select_hub(selector)
    verify_local_hub(hub)
    for key in ("ROBOMATE_HUB_URL", "ROBOMATE_TOKEN", "ROBOMATE_TOKEN_FILE"):
        env.pop(key, None)
    return env, hub.checkout


def main() -> None:
    parser = argparse.ArgumentParser(description="Mock Alice orchestrator")
    try:
        default_db = str(HubSettings.from_env().database_path)
    except ConfigurationError:
        default_db = "hub.db"
    parser.add_argument(
        "--db",
        default=default_db,
        help=(
            "Path to SQLite database file (direct DB mode only; --mcp connects "
            "to an existing robomate up hub)"
        ),
    )
    parser.add_argument(
        "--join",
        action="store_true",
        help="Join as orchestrator through MCP, print the response and exit (no workflow changes)",
    )
    parser.add_argument("--takeover", action="store_true", help="With --join: replace Alice")
    parser.add_argument("--agent", default="bob", help="Expected worker agent name")
    parser.add_argument("--role", default="implementer", help="Task role to assign")
    parser.add_argument(
        "--harness",
        "--runtime",
        dest="harness",
        default="claude-code",
        help="Expected worker harness (claude-code, codex, etc.); --runtime is the Step 4 name",
    )
    parser.add_argument(
        "--closeout",
        action="store_true",
        help="Collect worker retrospectives and submit Alice's report before done",
    )
    parser.add_argument("--timeout", type=float, default=60.0, help="Hold timeout in seconds")
    parser.add_argument(
        "--crash-at",
        choices=["delivery", "after_action", "before_ack", "after_reply"],
        default=None,
        help="Simulate crash point for Alice",
    )
    parser.add_argument(
        "--mcp",
        action="store_true",
        help="Drive Alice through robomate mcp against an existing robomate up hub",
    )
    parser.add_argument(
        "--hub",
        metavar="NAME|HUB_ID|CHECKOUT",
        help="With --mcp: the hub to drive; required unless ROBOMATE_HUB_URL is set",
    )
    parser.add_argument(
        "--bridge-cmd",
        "--hub-cmd",
        default=None,
        help="Orchestrator bridge command for --mcp (parsed quote-aware)",
    )
    parser.add_argument(
        "--endurance",
        action="store_true",
        help="Run the Step 4B multi-cycle scenario (direct database mode only)",
    )
    parser.add_argument("--cycles", type=int, default=3, help="Endurance assignment cycles")
    parser.add_argument(
        "--min-elapsed-s", type=float, default=1800.0, help="Minimum endurance run duration"
    )
    parser.add_argument(
        "--assignment-delay-s",
        type=float,
        default=45.0,
        help="Delay before cycle 1; must exceed the worker hold timeout",
    )
    parser.add_argument(
        "--cycle-gap-s", type=float, default=480.0, help="Delay between completed cycles"
    )
    parser.add_argument(
        "--worker-hold-s", type=float, default=20.0, help="Hold requested by worker instructions"
    )
    parser.add_argument(
        "--question-hold-s", type=float, default=20.0, help="Question hold in cycle 1"
    )
    parser.add_argument(
        "--question-reply-delay-s",
        type=float,
        default=30.0,
        help="Alice reply delay; must exceed the question hold",
    )
    parser.add_argument(
        "--long-work-s",
        type=float,
        default=None,
        help="No-tool work interval; defaults to HUB_LOST_AFTER_S + 30",
    )
    parser.add_argument(
        "--telemetry-log",
        type=Path,
        default=None,
        help="Worker JSONL telemetry to verify after an endurance run",
    )

    args = parser.parse_args()
    if args.join:
        args.mcp = True
    if args.takeover and not args.join:
        parser.error("--takeover requires --join")
    if args.hub and not args.mcp:
        parser.error("--hub goes with --mcp")
    if (
        args.mcp
        and not args.join
        and not args.hub
        and not os.environ.get("ROBOMATE_HUB_URL", "").strip()
    ):
        parser.error(
            "--mcp needs --hub <name | hub_id | checkout path>, or ROBOMATE_HUB_URL "
            "with ROBOMATE_TOKEN_FILE"
        )

    try:
        if args.endurance:
            if args.mcp:
                parser.error("--endurance cannot be combined with --mcp")
            if args.cycles < 3:
                parser.error("--cycles must be at least 3")
            if args.min_elapsed_s < 1800:
                parser.error("--min-elapsed-s must be at least 1800 for an endurance run")
            if args.telemetry_log is None:
                parser.error("--telemetry-log is required for an endurance run")
            if not args.telemetry_log.is_absolute():
                parser.error("--telemetry-log must be an absolute path")
            db_path = Path(args.db).resolve()
            initialize_database(db_path)
            store = HubStore(db_path)
            lost_after_s = HubSettings.from_env().lost_after_s
            long_work_s = lost_after_s + 30.0 if args.long_work_s is None else args.long_work_s
            result = asyncio.run(
                drive_endurance(
                    store,
                    args.agent,
                    expected_harness=args.harness,
                    cycles=args.cycles,
                    min_elapsed_s=args.min_elapsed_s,
                    assignment_delay_s=args.assignment_delay_s,
                    cycle_gap_s=args.cycle_gap_s,
                    worker_hold_s=args.worker_hold_s,
                    question_hold_s=args.question_hold_s,
                    question_reply_delay_s=args.question_reply_delay_s,
                    long_work_s=long_work_s,
                    lost_after_s=lost_after_s,
                    checkin_timeout_s=args.timeout,
                )
            )
            telemetry = wait_for_endurance_telemetry(
                args.telemetry_log.resolve(),
                result["task_ids"][1],
                result["worker_instance_id"],
                lost_after_s,
                args.worker_hold_s + 30.0,
            )
            result["telemetry"] = telemetry
        elif args.mcp:
            bridge_cmd = args.bridge_cmd or (f'"{Path(sys.executable).with_name("robomate")}" mcp')
            cmd_parts = _parse_cmd(bridge_cmd)
            env, cwd = bridge_launch(args.hub)
            params = StdioServerParameters(
                command=cmd_parts[0], args=cmd_parts[1:], env=env, cwd=cwd
            )

            async def run_mcp_session() -> dict[str, Any]:
                async with (
                    stdio_client(params) as (read, write),
                    ClientSession(read, write) as session,
                ):
                    await session.initialize()
                    joined = await _call(
                        session,
                        "join",
                        {"name": "alice", "role": "orchestrator", "takeover": args.takeover},
                    )
                    if args.join:
                        return joined
                    return await drive_one_task_mcp(
                        session=session,
                        expected_agent=args.agent,
                        role=args.role,
                        timeout_s=args.timeout,
                        expected_harness=args.harness,
                        crash_at=args.crash_at,
                        collect_closeout=args.closeout,
                    )

            result = asyncio.run(run_mcp_session())
        else:
            db_path = Path(args.db).resolve()
            initialize_database(db_path)
            store = HubStore(db_path)
            result = asyncio.run(
                drive_one_task(
                    store=store,
                    expected_agent=args.agent,
                    role=args.role,
                    timeout_s=args.timeout,
                    expected_harness=args.harness,
                    crash_at=args.crash_at,
                    collect_closeout=args.closeout,
                )
            )
        # The join guide contains Unicode; keep the diagnostic result printable
        # on Windows consoles such as cp1252 while preserving its Python literal.
        print(f"SUCCESS: {ascii(result)}")
    except Exception as exc:
        logger.exception("Mock Alice failed: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
