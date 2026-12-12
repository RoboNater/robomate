"""Shared driver and evidence checks for a fresh endurance attempt."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from time import monotonic, sleep
from typing import Any

from agent_hub.store import DEFAULT_GOAL, AgentRecord, HubStore
from agent_hub_common import AgentStatus, EventKind

logger = logging.getLogger(__name__)


ENDURANCE_QUESTION = "May I continue the endurance probe?"
MIN_CYCLES = 3
MIN_ELAPSED_S = 1800.0


class EnduranceError(RuntimeError):
    """A failed endurance check with a reportable diagnostic."""


def _long_work_action(harness: str | None, duration_s: float) -> str:
    # Claude Code 2.1.337 has no TaskOutput tool (#880), so every harness gets
    # one foreground sleep with its shell-tool timeout raised above the
    # duration. Claude Code 2.1.337 also blocks a standalone `sleep` in its
    # Bash tool ("Blocked: standalone sleep", #952), but a foreground Python
    # sleep was live-verified past 120 s on 2.1.337; Python 3 is already a
    # `robomate certify` prerequisite on every platform. Claude Code runs Bash
    # through Git Bash on Windows, where `python` works; other harnesses keep
    # `sleep` on POSIX and the PowerShell cmdlet on Windows (#880).
    if harness == "claude-code":
        python = "python" if os.name == "nt" else "python3"
        command = f'{python} -c "import time; time.sleep({duration_s:g})"'
    elif os.name == "nt":
        command = f"Start-Sleep -Seconds {duration_s:g}"
    else:
        command = f"sleep {duration_s:g}"
    return (
        f"Run exactly `{command}` as one foreground shell command, setting the "
        "shell-tool timeout higher than the sleep duration. If the shell tool returns a "
        "foreground session, wait on that same session until the command exits. Call no hub "
        "MCP tool until it finishes; the worker-mcp timer must keep you alive independently."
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
) -> dict[str, int]:
    """Prove retries did not duplicate durable assignments or mutations."""

    tasks = store.tasks()
    if {task.id for task in tasks if task.assignee == expected_agent} != set(task_ids):
        raise EnduranceError("Endurance attempt has unexpected task rows")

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
            raise EnduranceError(f"Duplicate-row check failed for cycle {cycle + 1}: {counts}")
        for key, count in counts.items():
            totals[key] += count
    return totals


def _telemetry_time(record: dict[str, Any]) -> float:
    value = record.get("timestamp")
    if not isinstance(value, str):
        raise EnduranceError("Telemetry record has no timestamp")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError as exc:
        raise EnduranceError("Telemetry record has an invalid timestamp") from exc


def require_fresh_telemetry(path: Path) -> None:
    if path.exists() or path.is_symlink():
        raise EnduranceError("Previous run telemetry exists; use a fresh telemetry path")


def read_telemetry(
    path: Path, worker_instance_id: str, *, hub_id: str | None = None
) -> list[dict[str, Any]]:
    """Read complete records for this bridge, including while it writes."""
    try:
        complete, _, _ = path.read_text(encoding="utf-8").rpartition("\n")
        decoded = [json.loads(line) for line in complete.splitlines()]
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise EnduranceError("Could not read endurance telemetry") from exc
    return [
        record
        for record in decoded
        if isinstance(record, dict)
        and record.get("worker_instance_id") == worker_instance_id
        and (hub_id is None or record.get("hub_id") == hub_id)
    ]


def tool_outcomes(records: list[dict[str, Any]], tool: str, outcome: str) -> list[dict[str, Any]]:
    return [
        record
        for record in records
        if record.get("event") == "tool_call"
        and record.get("phase") == "success"
        and record.get("tool") == tool
        and record.get("outcome") == outcome
    ]


def verify_endurance_telemetry(
    path: Path,
    long_task_id: str,
    worker_instance_id: str,
    lost_after_s: float,
    *,
    hub_id: str | None = None,
    question_task_id: str | None = None,
) -> dict[str, int | float]:
    """Check current-worker telemetry for retries and heartbeat-covered long work."""

    records = read_telemetry(path, worker_instance_id, hub_id=hub_id)
    if not records:
        raise EnduranceError(f"Telemetry has no records for worker instance {worker_instance_id!r}")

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
        record.get("tool") == "ask_orchestrator"
        and record.get("outcome") == "timeout"
        and (question_task_id is None or record.get("task_id") == question_task_id)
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
        raise EnduranceError("Telemetry has no valid heartbeat interval for the current worker")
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
        raise EnduranceError("Telemetry has no await_assignment timeout/retry evidence")
    if question_timeouts < 1:
        raise EnduranceError("Telemetry has no ask_orchestrator timeout/retry evidence")
    if question_task_id is not None and not any(
        record.get("task_id") == question_task_id
        for record in tool_outcomes(records, "ask_orchestrator", "reply")
    ):
        raise EnduranceError("Telemetry has no question retry reply for the current task")
    if long_task_heartbeats < 1:
        raise EnduranceError("Telemetry has no accepted heartbeat during the long work interval")
    if long_work_tool_gap_s <= lost_after_s:
        raise EnduranceError(
            "Telemetry has no heartbeat-covered gap between worker tool calls longer than "
            f"HUB_LOST_AFTER_S={lost_after_s:g}"
        )
    if releases < 1:
        raise EnduranceError("Telemetry has no clean release acknowledgement")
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
    last_error: EnduranceError | None = None
    while monotonic() < deadline:
        try:
            return verify_endurance_telemetry(path, long_task_id, worker_instance_id, lost_after_s)
        except EnduranceError as exc:
            last_error = exc
            sleep(0.5)
    raise last_error or RuntimeError(f"No endurance telemetry appeared at {path}")


async def drive_endurance(
    store: HubStore,
    expected_agent: str,
    *,
    expected_harness: str | None = None,
    cycles: int = MIN_CYCLES,
    min_elapsed_s: float = MIN_ELAPSED_S,
    assignment_delay_s: float = 45.0,
    cycle_gap_s: float = 480.0,
    worker_hold_s: float = 20.0,
    question_hold_s: float = 20.0,
    question_reply_delay_s: float = 30.0,
    long_work_s: float = 210.0,
    lost_after_s: float = 180.0,
    checkin_timeout_s: float = 300.0,
    announce: Callable[[], None] | None = None,
    on_join: Callable[[AgentRecord], None] | None = None,
    before_reply: Callable[[str], Awaitable[None]] | None = None,
    between_cycles: Callable[[int], Awaitable[None]] | None = None,
    on_cycle: Callable[[int, str], None] | None = None,
    extra_action: str | None = None,
    result_summary: str = "names this cycle",
    idle_hold_s: float | None = None,
    pause: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = monotonic,
) -> dict[str, Any]:
    """Drive the Step 4B multi-cycle, long-running worker scenario."""

    if cycles < MIN_CYCLES:
        raise ValueError("Endurance scenario requires at least 3 cycles")
    if assignment_delay_s <= worker_hold_s:
        raise ValueError("assignment_delay_s must exceed worker_hold_s")
    if question_reply_delay_s <= question_hold_s:
        raise ValueError("question_reply_delay_s must exceed question_hold_s")
    if long_work_s <= lost_after_s:
        raise ValueError("long_work_s must exceed lost_after_s")

    if store.agents() or store.tasks() or store.get_state()["workflow"] is not None:
        raise EnduranceError(
            "Hub contains rows from a previous run; use a fresh hub state directory"
        )
    workflow_id = store.start_workflow(DEFAULT_GOAL)
    if announce is not None:
        announce()

    logger.info("Endurance Alice waiting for worker %r to check in...", expected_agent)
    checkin_deadline = clock() + checkin_timeout_s
    agent = store.agent_by_name(expected_agent)
    while (agent is None or agent.status == AgentStatus.RELEASED) and clock() < checkin_deadline:
        await pause(0.1)
        agent = store.agent_by_name(expected_agent)
    if agent is None or agent.status == AgentStatus.RELEASED:
        raise EnduranceError(
            f"Endurance Alice: worker {expected_agent!r} did not check in within "
            f"{checkin_timeout_s:g} s"
        )
    if expected_harness is not None and agent.harness != expected_harness:
        raise ValueError(
            f"Worker {expected_agent!r} checked in with harness {agent.harness!r}, "
            f"expected {expected_harness!r}"
        )
    if not agent.worker_instance_id:
        raise EnduranceError(f"Worker {expected_agent!r} has no worker instance ID")
    worker_instance_id = agent.worker_instance_id
    if on_join is not None:
        on_join(agent)

    logger.info(
        "Worker checked in; delaying first assignment %.1fs to force an await timeout",
        assignment_delay_s,
    )
    await pause(assignment_delay_s)
    started = clock()

    task_ids: list[str] = []
    long_interval_s = 0.0
    heartbeat_before = ""
    heartbeat_after = ""
    last_delivery_id: str | None = None
    per_task_timeout_s = max(300.0, long_work_s + question_reply_delay_s + 120.0)

    def live_worker() -> AgentRecord:
        current = store.agent_by_name(expected_agent)
        if current is None or current.worker_instance_id != worker_instance_id:
            raise EnduranceError("The current worker instance changed during endurance")
        if current.status in (AgentStatus.LOST, AgentStatus.RELEASED):
            raise EnduranceError("The current worker lost liveness during endurance")
        return current

    for cycle in range(cycles):
        if cycle:
            if between_cycles is None:
                logger.info(
                    "Cycle %d complete; waiting %.1fs before the next assignment",
                    cycle,
                    cycle_gap_s,
                )
                await pause(cycle_gap_s)
            else:
                await between_cycles(cycle)
        if cycle == cycles - 1:
            remaining = min_elapsed_s - (clock() - started)
            if remaining > 0:
                await pause(remaining)
        live_worker()

        if cycle == 0:
            action = (
                f"Call ask_orchestrator for this task with question {ENDURANCE_QUESTION!r} "
                f"and timeout_s={question_hold_s}. When it times out, call ask_orchestrator again "
                "with the identical question until Alice replies."
            )
        elif cycle == 1:
            action = _long_work_action(expected_harness, long_work_s)
        else:
            action = extra_action or "Complete this cycle immediately."
        if idle_hold_s is not None and cycle < cycles - 1:
            hold_s = idle_hold_s
            # The join line tells the worker to omit timeout_s, so the idle hold
            # must name the default profile hold and not a shorter numeric value
            # the model could anchor on instead (#969).
            hold_instruction = (
                f"After completion, keep looping on await_assignment without timeout_s "
                f"(so the {hold_s:g} s default profile hold applies; do not pass a shorter "
                "timeout_s); retry every timeout until release."
            )
        else:
            hold_s = worker_hold_s
            hold_instruction = (
                f"After completion, keep looping on await_assignment(timeout_s={hold_s:g}); "
                "retry every timeout until release."
            )
        instructions = (
            f"Endurance probe cycle {cycle + 1} of {cycles}. "
            f"{action} Then call submit_result once with an ImplementerResult whose outcome is "
            f"completed, summary {result_summary if cycle == cycles - 1 else 'names this cycle'}, "
            "pr_url is "
            "https://github.com/RoboNater/robo-agents/pull/30, and head_sha is "
            "0123456789abcdef0123456789abcdef01234567. "
            f"{hold_instruction}"
        )
        task = store.assign_task(
            expected_agent,
            "implementer",
            f"Endurance cycle {cycle + 1}",
            instructions,
            lease_min=max(30.0, (long_work_s + 300.0) / 60.0),
        )
        task_ids.append(task.id)
        assigned_at = clock()
        if cycle == 1:
            heartbeat_before = live_worker().last_heartbeat
        logger.info("Assigned endurance cycle %d: %s", cycle + 1, task.id)

        replied = False
        task_deadline = clock() + per_task_timeout_s
        finished = False
        while clock() < task_deadline:
            live_worker()
            event = await store.wait_for_event(timeout_s=0.5, ack=last_delivery_id)
            last_delivery_id = None
            if event is None:
                continue
            last_delivery_id = event.delivery_id
            if event.kind == EventKind.WORKER_QUESTION and event.payload.get("task_id") == task.id:
                if cycle != 0:
                    raise EnduranceError(f"Unexpected question during cycle {cycle + 1}")
                if not replied:
                    logger.info(
                        "Holding question reply %.1fs to force ask_orchestrator timeout/retry",
                        question_reply_delay_s,
                    )
                    if before_reply is None:
                        await pause(question_reply_delay_s)
                    else:
                        await before_reply(task.id)
                    message_id = event.payload.get("message_id")
                    if not isinstance(message_id, int):
                        raise EnduranceError("worker_question event has no integer message_id")
                    applied = store.reply(
                        task.id,
                        "Approved. Continue the endurance probe.",
                        message_id=message_id,
                    )
                    if not applied:
                        raise EnduranceError("Endurance question reply was not applied")
                    replied = True
            elif (
                event.kind in (EventKind.TASK_COMPLETED, EventKind.TASK_FAILED)
                and event.payload.get("task_id") == task.id
            ):
                if event.kind is EventKind.TASK_FAILED:
                    raise EnduranceError(f"Endurance cycle {cycle + 1} failed")
                completed_task = store.get_task(task.id)
                if (
                    completed_task is None
                    or (completed_task.result or {}).get("outcome") != "completed"
                ):
                    raise EnduranceError(
                        f"Endurance cycle {cycle + 1} did not complete successfully"
                    )
                finished = True
                break
        if not finished:
            raise EnduranceError(f"Endurance cycle {cycle + 1} did not finish")
        if cycle == 0 and not replied:
            raise EnduranceError("Worker completed cycle 1 without the required question")
        if cycle == 1:
            long_interval_s = clock() - assigned_at
            heartbeat_after = live_worker().last_heartbeat
            if long_interval_s < long_work_s:
                raise EnduranceError(
                    f"Long work interval lasted {long_interval_s:.1f}s, "
                    f"expected >= {long_work_s:.1f}s"
                )
            if not heartbeat_before or heartbeat_after <= heartbeat_before:
                raise EnduranceError(
                    "Worker heartbeat did not advance during the long work interval"
                )

        if on_cycle is not None:
            on_cycle(cycle + 1, task.id)
    if last_delivery_id:
        store.ack_event(last_delivery_id)

    elapsed_s = clock() - started
    live_worker()
    store.release_agent(expected_agent)
    row_counts = _verify_endurance_rows(store, expected_agent, task_ids)
    logger.info("Endurance scenario complete; database duplicate checks passed: %s", row_counts)
    return {
        "agent": expected_agent,
        "harness": agent.harness,
        "worker_instance_id": worker_instance_id,
        "run_id": store.get_workflow(workflow_id)["run_id"],
        "elapsed_s": round(elapsed_s, 3),
        "cycles": cycles,
        "task_ids": task_ids,
        "long_work_interval_s": round(long_interval_s, 3),
        "heartbeat_advanced": heartbeat_after > heartbeat_before,
        "row_counts": row_counts,
    }
