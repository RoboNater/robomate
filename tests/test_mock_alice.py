import asyncio
import importlib.util
import json
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import pytest
from agent_hub import create_app
from agent_hub.database import database, initialize_database
from agent_hub.mcp import create_mcp
from agent_hub.store import EventRecord, HubStore, TaskRecord
from agent_hub_common import AgentProfile, EventKind, HubSettings, TaskState, WorkflowStatus
from agent_hub_common.discovery import DiscoveryError, local_hub
from conftest import BASE_URL, TOKEN, closed_port_url, record_local_hub
from mcp import ClientSession
from robomate import endurance
from timing import LIVENESS_S, FrozenClock, wait_until
from worker_mcp import client as worker_client
from worker_mcp.client import WorkerHubClient
from worker_mcp.config import WorkerSettings

script_path = Path(__file__).resolve().parents[1] / "dev/fakes" / "mock-alice.py"
spec = importlib.util.spec_from_file_location("mock_alice", script_path)
assert spec is not None and spec.loader is not None
mock_alice = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mock_alice)


@asynccontextmanager
async def alice_backend(kind: str, store: HubStore) -> AsyncIterator[Any]:
    """Yield either adapter while keeping the MCP transport lifecycle out of tests."""

    if kind == "direct":
        yield mock_alice.DirectStoreBackend(store)
        return

    mcp_server = create_mcp(store)
    client_send, server_receive = anyio.create_memory_object_stream(10)
    server_send, client_receive = anyio.create_memory_object_stream(10)
    async with anyio.create_task_group() as task_group:
        task_group.start_soon(
            mcp_server._mcp_server.run,
            server_receive,
            server_send,
            mcp_server._mcp_server.create_initialization_options(),
        )
        async with ClientSession(client_receive, client_send) as session:
            await session.initialize()
            yield mock_alice.McpBackend(session)
        task_group.cancel_scope.cancel()


def test_verify_endurance_telemetry_requires_timeouts_heartbeat_and_release(
    tmp_path: Path,
) -> None:
    path = tmp_path / "worker.jsonl"
    records = [
        {
            "timestamp": "2026-09-12T00:00:00Z",
            "event": "session_started",
            "heartbeat_s": 30,
            "worker_instance_id": "current-worker",
        },
        {
            "timestamp": "2026-09-12T00:00:01Z",
            "event": "tool_call",
            "phase": "success",
            "tool": "await_assignment",
            "outcome": "timeout",
            "worker_instance_id": "current-worker",
        },
        {
            "timestamp": "2026-09-12T00:00:02Z",
            "event": "tool_call",
            "phase": "success",
            "tool": "ask_orchestrator",
            "outcome": "timeout",
            "worker_instance_id": "current-worker",
        },
        {
            "timestamp": "2026-09-12T00:00:10Z",
            "event": "tool_call",
            "phase": "success",
            "tool": "await_assignment",
            "outcome": "assignment",
            "worker_instance_id": "current-worker",
        },
        *[
            {
                "timestamp": f"2026-09-12T00:{stamp}Z",
                "event": "heartbeat",
                "phase": "success",
                "accepted": True,
                "current_task_id": "long-task",
                "worker_instance_id": "current-worker",
            }
            for stamp in ("00:40", "01:10", "01:40", "02:10", "02:40", "03:10", "03:40")
        ],
        {
            "timestamp": "2026-09-12T00:04:10Z",
            "event": "tool_call",
            "phase": "start",
            "tool": "submit_result",
            "worker_instance_id": "current-worker",
        },
        {
            "timestamp": "2026-09-12T00:04:11Z",
            "event": "tool_call",
            "phase": "success",
            "tool": "await_assignment",
            "outcome": "release",
            "worker_instance_id": "current-worker",
        },
        {
            "timestamp": "2026-09-11T23:00:00Z",
            "event": "heartbeat",
            "phase": "success",
            "accepted": True,
            "current_task_id": "long-task",
            "worker_instance_id": "stale-worker",
        },
        {
            "timestamp": "2026-09-11T23:00:01Z",
            "event": "tool_call",
            "phase": "success",
            "tool": "await_assignment",
            "outcome": "release",
            "worker_instance_id": "stale-worker",
        },
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

    result = endurance.verify_endurance_telemetry(
        path, "long-task", "current-worker", lost_after_s=180
    )

    assert result["assignment_timeouts"] == 1
    assert result["question_timeouts"] == 1
    assert result["long_task_heartbeats"] == 7
    assert result["long_work_tool_gap_s"] == 240
    assert result["max_heartbeat_gap_s"] == 30
    assert result["releases"] == 1


def test_verify_endurance_telemetry_rejects_stale_worker_evidence(tmp_path: Path) -> None:
    path = tmp_path / "worker.jsonl"
    records = [
        {
            "timestamp": "2026-09-12T00:00:00Z",
            "event": "session_started",
            "heartbeat_s": 30,
            "worker_instance_id": "current-worker",
        },
        *[
            {
                "timestamp": f"2026-09-12T00:{stamp}Z",
                "event": "heartbeat",
                "phase": "success",
                "accepted": True,
                "current_task_id": "long-task",
                "worker_instance_id": "current-worker",
            }
            for stamp in ("00:30", "01:00", "01:30", "02:00", "02:30", "03:00", "03:30")
        ],
        {
            "timestamp": "2026-09-12T00:00:10Z",
            "event": "tool_call",
            "phase": "success",
            "tool": "await_assignment",
            "outcome": "assignment",
            "worker_instance_id": "current-worker",
        },
        {
            "timestamp": "2026-09-12T00:04:00Z",
            "event": "tool_call",
            "phase": "start",
            "tool": "submit_result",
            "worker_instance_id": "current-worker",
        },
        *[
            {
                "timestamp": f"2026-09-11T23:00:0{index}Z",
                "event": "tool_call",
                "phase": "success",
                "tool": tool,
                "outcome": outcome,
                "worker_instance_id": "stale-worker",
            }
            for index, (tool, outcome) in enumerate(
                (
                    ("await_assignment", "timeout"),
                    ("ask_orchestrator", "timeout"),
                    ("await_assignment", "release"),
                )
            )
        ],
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

    with pytest.raises(RuntimeError, match="no await_assignment timeout"):
        endurance.verify_endurance_telemetry(path, "long-task", "current-worker", lost_after_s=180)


def test_verify_endurance_telemetry_rejects_only_approximate_long_work(
    tmp_path: Path,
) -> None:
    path = tmp_path / "worker.jsonl"
    base = {
        "worker_instance_id": "current-worker",
        "event": "tool_call",
        "phase": "success",
    }
    records = [
        {
            "timestamp": "2026-09-12T00:00:00Z",
            "event": "session_started",
            "heartbeat_s": 30,
            "worker_instance_id": "current-worker",
        },
        {
            **base,
            "timestamp": "2026-09-12T00:00:01Z",
            "tool": "await_assignment",
            "outcome": "timeout",
        },
        {
            **base,
            "timestamp": "2026-09-12T00:00:02Z",
            "tool": "ask_orchestrator",
            "outcome": "timeout",
        },
        {
            "timestamp": "2026-09-12T00:00:30Z",
            "event": "heartbeat",
            "phase": "success",
            "accepted": True,
            "current_task_id": "long-task",
            "worker_instance_id": "current-worker",
        },
        *[
            {
                **base,
                "timestamp": f"2026-09-12T00:0{minute}:00Z",
                "tool": "await_assignment",
                "outcome": "timeout",
            }
            for minute in range(1, 4)
        ],
        {
            **base,
            "timestamp": "2026-09-12T00:04:00Z",
            "tool": "await_assignment",
            "outcome": "release",
        },
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

    with pytest.raises(RuntimeError, match="no heartbeat-covered gap"):
        endurance.verify_endurance_telemetry(path, "long-task", "current-worker", lost_after_s=180)


# Generous upper bound for one full task; a healthy run takes well under a second.
FULL_TASK_TIMEOUT_S = LIVENESS_S


@pytest.mark.parametrize(
    ("backend_kind", "agent_name", "harness", "assign_delay_s"),
    [
        *(
            (backend_kind, agent_name, harness, 0.0)
            for backend_kind in ("direct", "mcp")
            for agent_name, harness in (("bob", "claude-code"), ("charlie", "codex"))
        ),
        # Alice slower than max_wait_s: the worker's first hold times out (#110).
        ("direct", "bob", "claude-code", 1.5),
    ],
)
async def test_mock_alice_drives_worker_through_full_task(
    backend_kind: str,
    agent_name: str,
    harness: str,
    assign_delay_s: float,
    tmp_path: Path,
) -> None:
    db_path = tmp_path / f"hub_{agent_name}.db"
    initialize_database(db_path)
    settings = HubSettings(
        host="127.0.0.1",
        port=8420,
        public_url="http://hub.example:8420",
        state_dir=tmp_path,
        database_path=db_path,
        token=TOKEN,
        token_file=tmp_path / "token",
        guides_dir=script_path.parents[2] / "guides",
        default_wait_s=0.5,
        max_wait_s=1.0,
        lost_after_s=60.0,
        sweep_interval_s=3600.0,
        detect_host_pauses=False,
    )
    app = create_app(settings)
    store = app.state.store

    worker_settings = WorkerSettings(
        hub_url=BASE_URL,
        token=TOKEN,
        agent_name=agent_name,
        profile=AgentProfile(harness=harness),
        default_wait_s=0.5,
        max_retries=2,
        backoff_factor_s=0.01,
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http_client,
    ):
        worker = WorkerHubClient(worker_settings, http_client=http_client)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + FULL_TASK_TIMEOUT_S

        async def until_answered(wait: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
            # A hold ends in a timeout whenever mock Alice is slower than
            # max_wait_s, as on a loaded Windows runner; the worker protocol
            # retries it (#110).
            while (response := await wait()).get("timeout") and loop.time() < deadline:
                pass
            return response

        async def run_worker() -> None:
            # 1. Check in
            await worker.join(worker.settings.agent_name, "worker", capabilities=["python"])

            # 2. Wait for assignment
            assignment = await until_answered(lambda: worker.await_assignment(timeout_s=LIVENESS_S))
            assert assignment.get("task_id")
            task_id = assignment["task_id"]
            assert assignment["role"] == "implementer"

            # 3. Report progress
            prog = await worker.report_progress(task_id, "Working on it...")
            assert prog["ok"] is True

            # 4. Ask a question and receive answer
            q_res = await until_answered(
                lambda: worker.ask_orchestrator(task_id, "Confirm design?", timeout_s=LIVENESS_S)
            )
            assert "Approved" in q_res.get("reply", "")

            # 5. Submit result
            res = await worker.submit_result(
                task_id,
                "completed",
                "Feature implemented and tested",
                artifacts=[{"name": "pr", "url": "https://github.com/repo/pull/1"}],
            )
            assert res["status"] == "completed"

            # 6. Await assignment again -> should receive release
            rel = await until_answered(lambda: worker.await_assignment(timeout_s=LIVENESS_S))
            assert rel == {"release": True}

        async with alice_backend(backend_kind, store) as backend:
            assign_task = backend.assign_task

            async def delayed_assign_task(*args: Any) -> Any:
                await asyncio.sleep(assign_delay_s)
                return await assign_task(*args)

            backend.assign_task = delayed_assign_task
            alice_task = asyncio.create_task(
                mock_alice.drive_one_task_with_backend(
                    backend=backend,
                    expected_agent=agent_name,
                    role="implementer",
                    title="Test Issue",
                    instructions="Please fix the issue.",
                    timeout_s=FULL_TASK_TIMEOUT_S,
                    expected_harness=harness,
                    policy={"max_task_lease_min": 45},
                )
            )
            worker_task = asyncio.create_task(run_worker())

            alice_res, _ = await asyncio.gather(alice_task, worker_task)

        assert alice_res["task_id"] is not None
        assert store.get_state()["workflow"]["status"] == WorkflowStatus.ACTIVE.value
        assert store.get_state()["workflow"]["policy"] == {"max_task_lease_min": 45}
        with database(store.path) as connection:
            decisions = connection.execute("SELECT * FROM decision ORDER BY id").fetchall()
            assert any("Assigned task" in d["summary"] for d in decisions)


# Virtual seconds: one work interval outlives lost-after while the real worker
# heartbeat loop keeps it live. Host latency never consumes the loss window.
ENDURANCE_HEARTBEAT_S = 0.5
ENDURANCE_LOST_AFTER_S = 2.0
ENDURANCE_LONG_WORK_S = 2.5


async def test_mock_alice_drives_scaled_endurance_scenario(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, frozen_clock: FrozenClock
) -> None:
    # This base made the old (start + elapsed) subtraction round short.
    frozen_clock.monotonic_start = 1.9817403483677638
    assert (
        frozen_clock.monotonic_start + ENDURANCE_LONG_WORK_S - frozen_clock.monotonic_start
        < ENDURANCE_LONG_WORK_S
    )
    assert ENDURANCE_LONG_WORK_S > ENDURANCE_LOST_AFTER_S > ENDURANCE_HEARTBEAT_S
    db_path = tmp_path / "endurance.db"
    initialize_database(db_path)
    settings = HubSettings(
        host="127.0.0.1",
        port=8420,
        public_url=BASE_URL,
        state_dir=tmp_path,
        database_path=db_path,
        token=TOKEN,
        token_file=tmp_path / "token",
        guides_dir=script_path.parents[2] / "guides",
        max_wait_s=LIVENESS_S,
        lost_after_s=ENDURANCE_LOST_AFTER_S,
        # The long-work path sweeps at each frozen-clock step below. Keep the
        # periodic loop parked so it adds no incidental transactions to the
        # scenario's LIVENESS_S hang guard under the slow-host probe (#412).
        sweep_interval_s=LIVENESS_S,
        detect_host_pauses=True,
    )
    app = create_app(settings)
    store: HubStore = app.state.store
    frozen_clock.install(store)

    heartbeat_waiting = asyncio.Event()
    heartbeat_tick = asyncio.Event()

    async def heartbeat_sleep(delay: float) -> None:
        # Patch only the worker module's asyncio reference. The hub's sweeper
        # and hold timeouts keep their ordinary event-loop scheduling.
        # The hook recognises the heartbeat only by its delay. Safe because no
        # retry backoff in worker_mcp.client can equal ENDURANCE_HEARTBEAT_S
        # with this test's backoff_factor_s and max_retries. If those settings
        # change so that one could, that retry sleep would park waiting for a
        # heartbeat tick and the test would hang until LIVENESS_S — never a
        # false pass.
        if delay != ENDURANCE_HEARTBEAT_S:
            await asyncio.sleep(delay)
            return
        heartbeat_waiting.set()
        await heartbeat_tick.wait()
        heartbeat_tick.clear()

    monkeypatch.setattr(
        worker_client, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": heartbeat_sleep})
    )
    worker_settings = WorkerSettings(
        hub_url=BASE_URL,
        token=TOKEN,
        agent_name="bob",
        profile=AgentProfile(harness="codex"),
        heartbeat_s=ENDURANCE_HEARTBEAT_S,
        max_retries=2,
        backoff_factor_s=0.01,
    )
    cycles = 0
    instructions: list[str] = []
    launch_worker = asyncio.Event()
    assignment_timed_out = asyncio.Event()
    question_timed_out = asyncio.Event()
    wait_for_event = HubStore.wait_for_event

    async def pause(_delay: float) -> None:
        await assignment_timed_out.wait()

    async def wait_for_endurance_event(
        self: HubStore, timeout_s: float, ack: str | None = None, lease_s: float | None = None
    ) -> EventRecord | None:
        if self is not store:
            return await wait_for_event(self, timeout_s, ack=ack, lease_s=lease_s)
        # The short inbox poll in drive_endurance can exhaust its timeout in
        # synchronous SQLite reads, then retry without yielding to the worker.
        event = await wait_for_event(self, LIVENESS_S, ack=ack, lease_s=lease_s)
        if event is not None and event.kind is EventKind.WORKER_QUESTION:
            # Alice observes the question only after the worker has received
            # the timeout response (#264 r1-1).
            await question_timed_out.wait()
        return event

    monkeypatch.setattr(HubStore, "wait_for_event", wait_for_endurance_event)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http_client,
    ):

        async def run_worker() -> None:
            nonlocal cycles
            await launch_worker.wait()
            async with WorkerHubClient(worker_settings, http_client=http_client) as worker:
                await worker.join(worker.settings.agent_name, "worker")
                # The first hold times out before the driver assigns work.
                assert await worker.await_assignment(timeout_s=0) == {"timeout": True}
                assignment_timed_out.set()
                while True:
                    assignment = await worker.await_assignment(timeout_s=LIVENESS_S)
                    if assignment.get("release"):
                        return

                    assert assignment.get("task_id"), assignment
                    cycles += 1
                    task_id = assignment["task_id"]
                    instructions.append(assignment["instructions"])
                    if cycles == 1:
                        assert await worker.ask_orchestrator(
                            task_id, endurance.ENDURANCE_QUESTION, timeout_s=0
                        ) == {"timeout": True}
                        question_timed_out.set()
                        reply = await worker.ask_orchestrator(
                            task_id, endurance.ENDURANCE_QUESTION, timeout_s=LIVENESS_S
                        )
                        assert "Approved" in reply.get("reply", "")
                    elif cycles == 2:
                        # Establish a sweep baseline, then cross the loss
                        # deadline in small steps without triggering pause
                        # grace. A missing heartbeat must lose the worker.
                        assert store.sweep(ENDURANCE_LOST_AFTER_S) == []
                        until = frozen_clock.elapsed + ENDURANCE_LONG_WORK_S
                        while frozen_clock.elapsed < until:
                            await wait_until(heartbeat_waiting.is_set, "heartbeat timer is parked")
                            heartbeat_waiting.clear()
                            frozen_clock.advance(ENDURANCE_HEARTBEAT_S)
                            heartbeat_tick.set()
                            # The next sleep starts only after the heartbeat
                            # request has finished, even on a loaded host.
                            await wait_until(
                                heartbeat_waiting.is_set, "heartbeat tick has finished"
                            )
                            assert store.sweep(ENDURANCE_LOST_AFTER_S) == []

                    await worker.submit_result(
                        task_id,
                        {
                            "outcome": "completed",
                            "summary": f"Completed cycle {cycles}",
                            "pr_url": "https://github.com/RoboNater/robo-agents/pull/30",
                            "head_sha": "0123456789abcdef0123456789abcdef01234567",
                        },
                    )

        # The worker starts after the freshness check and empties its first hold
        # before Alice can assign cycle 1.
        async with asyncio.timeout(LIVENESS_S):
            async with asyncio.TaskGroup() as group:
                group.create_task(run_worker())
                alice_task = group.create_task(
                    endurance.drive_endurance(
                        store,
                        "bob",
                        expected_harness="codex",
                        clock=lambda: frozen_clock.elapsed,
                        announce=launch_worker.set,
                        pause=pause,
                        cycles=3,
                        min_elapsed_s=1.5,
                        # Keep the script's pacing delays. The events above
                        # determine when the first assignment and reply can run.
                        assignment_delay_s=0.2,
                        cycle_gap_s=0.1,
                        worker_hold_s=0,
                        question_hold_s=0,
                        question_reply_delay_s=0.2,
                        long_work_s=ENDURANCE_LONG_WORK_S,
                        lost_after_s=ENDURANCE_LOST_AFTER_S,
                        # Bounds only the wait for check-in, which a healthy run
                        # passes at once; a fixed 2 s failed nothing yet but is the
                        # same short-budget pattern as #231 and #260.
                        checkin_timeout_s=FULL_TASK_TIMEOUT_S,
                    )
                )
        result = alice_task.result()

    assert result["cycles"] == 3
    assert result["elapsed_s"] >= 1.5
    assert result["long_work_interval_s"] >= ENDURANCE_LONG_WORK_S
    assert result["heartbeat_advanced"] is True
    assert result["row_counts"] == {
        "assignments": 3,
        "questions": 1,
        "replies": 1,
        "results": 3,
    }
    assert cycles == 3
    # A non-certify caller (idle_hold_s is None) keeps naming the numeric
    # worker hold in every cycle (#969).
    assert len(instructions) == 3
    for text in instructions:
        assert (
            "After completion, keep looping on await_assignment(timeout_s=0); "
            "retry every timeout until release."
        ) in text


def test_endurance_gives_claude_code_a_foreground_python_sleep_on_posix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Claude Code 2.1.337 blocks a standalone `sleep` in its Bash tool (#952),
    # but a foreground Python sleep ran past 120 s live on 2.1.337 (#880).
    monkeypatch.setattr(endurance, "os", SimpleNamespace(name="posix"))

    action = endurance._long_work_action("claude-code", 210.0)

    assert "one foreground shell command" in action
    assert "shell-tool timeout higher than the sleep duration" in action
    assert '`python3 -c "import time; time.sleep(210)"`' in action
    assert "`sleep 210`" not in action
    assert "Start-Sleep" not in action
    assert "TaskOutput" not in action
    assert "run_in_background" not in action


def test_endurance_keeps_sleep_for_other_harnesses_on_posix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(endurance, "os", SimpleNamespace(name="posix"))

    for harness in (None, "codex", "opencode", "antigravity"):
        action = endurance._long_work_action(harness, 210.0)
        assert "`sleep 210`" in action
        assert "python" not in action
        assert "Start-Sleep" not in action


def test_endurance_windows_commands_per_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Claude Code runs Bash through Git Bash on Windows, where a PowerShell
    # cmdlet fails, so it gets `python`; other harnesses keep the PowerShell
    # sleep (#880, #952).
    monkeypatch.setattr(endurance, "os", SimpleNamespace(name="nt"))

    claude = endurance._long_work_action("claude-code", 210.0)
    codex = endurance._long_work_action("codex", 210.0)

    assert '`python -c "import time; time.sleep(210)"`' in claude
    assert "`sleep 210`" not in claude
    assert "Start-Sleep" not in claude
    assert "`Start-Sleep -Seconds 210`" in codex
    assert "`sleep 210`" not in codex
    assert "python" not in codex


async def test_mock_alice_rejects_unexpected_harness(tmp_path: Path) -> None:
    db_path = tmp_path / "hub_mismatch.db"
    initialize_database(db_path)
    store = HubStore(db_path)

    # Bob checks in as claude-code
    store.register_worker("bob", AgentProfile(harness="claude-code"))

    # Mock Alice expects codex
    match_msg = "Worker 'bob' checked in with harness 'claude-code', expected 'codex'"
    with pytest.raises(ValueError, match=match_msg):
        await mock_alice.drive_one_task(
            store=store,
            expected_agent="bob",
            # The mismatch is found as soon as the check-in is read; the budget
            # only bounds that read, so a slow one is not reported as a timeout.
            timeout_s=FULL_TASK_TIMEOUT_S,
            expected_harness="codex",
        )


def test_mock_alice_main_cli_parses_arguments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = tmp_path / "cli_test.db"
    initialize_database(db_path)

    called = False

    async def fake_drive_one_task(
        store: object, expected_agent: str, **kwargs: object
    ) -> dict[str, str]:
        nonlocal called
        called = True
        assert expected_agent == "charlie"
        assert kwargs.get("expected_harness") == "codex"
        return {"status": "ok"}

    monkeypatch.setattr(mock_alice, "drive_one_task", fake_drive_one_task)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mock-alice.py",
            "--db",
            str(db_path),
            "--agent",
            "charlie",
            "--runtime",
            "codex",
            "--timeout",
            "10",
        ],
    )

    mock_alice.main()
    assert called is True


def test_endurance_cli_requires_a_telemetry_log(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["mock-alice.py", "--endurance"])

    with pytest.raises(SystemExit, match="2"):
        mock_alice.main()

    assert "--telemetry-log is required for an endurance run" in capsys.readouterr().err


@pytest.mark.parametrize("backend_kind", ["direct", "mcp"])
async def test_mock_alice_agent_already_checked_in_event_consumed(
    backend_kind: str, tmp_path: Path
) -> None:
    db_path = tmp_path / "already_checked_in.db"
    initialize_database(db_path)
    store = HubStore(db_path)

    # Bob checks in as codex
    bob = store.register_worker("bob", AgentProfile(harness="codex"))

    # Consume the join_worker event so wait_for_event returns None
    event = await store.wait_for_event(timeout_s=0.01)
    assert event is not None and event.kind.value == "agent_checked_in"

    # Worker completes task once assigned. It holds for the assignment as a
    # worker does, as long as the drive may take, and names the stage that
    # stalled: a fixed ~1 s poll ended silently under load and surfaced only
    # as the driver's timeout (#260).
    async def finish_task() -> None:
        task = await store.await_assignment(bob.context_id, timeout_s=FULL_TASK_TIMEOUT_S)
        if not isinstance(task, TaskRecord):
            pytest.fail(f"worker: no task assigned to bob within {FULL_TASK_TIMEOUT_S:g} s")
        store.submit_result(
            task_id=task.id,
            agent="bob",
            status=TaskState.COMPLETED,
            summary="Done",
        )

    async with alice_backend(backend_kind, store) as backend:
        drive_fut = asyncio.create_task(
            mock_alice.drive_one_task_with_backend(
                backend=backend,
                expected_agent="bob",
                timeout_s=FULL_TASK_TIMEOUT_S,
                expected_harness="codex",
            )
        )
        finish_fut = asyncio.create_task(finish_task())
        res, _ = await asyncio.gather(drive_fut, finish_fut)
    assert res.get("summary") == "Done"


async def test_mock_alice_agent_already_checked_in_mismatch(tmp_path: Path) -> None:
    db_path = tmp_path / "already_mismatch.db"
    initialize_database(db_path)
    store = HubStore(db_path)

    # Bob checks in as codex
    store.register_worker("bob", AgentProfile(harness="codex"))

    # Consume the join_worker event
    await store.wait_for_event(timeout_s=0.01)

    match_msg = "Worker 'bob' checked in with harness 'codex', expected 'claude-code'"
    with pytest.raises(ValueError, match=match_msg):
        await mock_alice.drive_one_task(
            store=store,
            expected_agent="bob",
            timeout_s=FULL_TASK_TIMEOUT_S,
            expected_harness="claude-code",
        )


async def test_mock_alice_call_helper_error_handling() -> None:
    from unittest.mock import AsyncMock, MagicMock

    session = MagicMock()

    # Success call
    mock_success = MagicMock()
    mock_success.isError = False
    mock_success.structuredContent = {"ok": True}
    mock_success.content = None
    session.call_tool = AsyncMock(return_value=mock_success)

    data = await mock_alice._call(session, "get_state")
    assert data == {"ok": True}

    # Error call
    mock_error = MagicMock()
    mock_error.isError = True
    text_content = MagicMock()
    text_content.text = "Field required: summary"
    mock_error.content = [text_content]
    session.call_tool = AsyncMock(return_value=mock_error)

    with pytest.raises(RuntimeError, match="Tool log_decision failed: Field required: summary"):
        await mock_alice._call(session, "log_decision", {"decision": "wrong"})


def test_mock_alice_parse_cmd(monkeypatch: pytest.MonkeyPatch) -> None:
    # On Windows: parses paths with spaces inside quotes without stripping backslashes
    monkeypatch.setattr(sys, "platform", "win32")
    cmd_win = r'"C:\Program Files\Python312\python.exe" -m agent_hub.main'
    parts = mock_alice._parse_cmd(cmd_win)
    assert parts == [r"C:\Program Files\Python312\python.exe", "-m", "agent_hub.main"]

    # On POSIX: standard shlex.split
    monkeypatch.setattr(sys, "platform", "linux")
    cmd_posix = "/usr/bin/python3 -m agent_hub.main"
    assert mock_alice._parse_cmd(cmd_posix) == ["/usr/bin/python3", "-m", "agent_hub.main"]


def test_mock_alice_main_cli_mcp_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROBOMATE_HUB_URL", "http://127.0.0.1:9")
    called_mcp = False

    def fake_run(coro: object) -> dict[str, str]:
        nonlocal called_mcp
        called_mcp = True
        if hasattr(coro, "close"):
            coro.close()
        return {"status": "ok"}

    monkeypatch.setattr(mock_alice.asyncio, "run", fake_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mock-alice.py",
            "--mcp",
            "--agent",
            "bob",
            "--harness",
            "claude-code",
        ],
    )
    mock_alice.main()
    assert called_mcp is True


def test_mock_alice_mcp_names_its_hub(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#147: --mcp never relies on the bridge finding a hub by itself."""

    monkeypatch.delenv("ROBOMATE_HUB_URL", raising=False)
    monkeypatch.setattr(sys, "argv", ["mock-alice.py", "--mcp"])
    with pytest.raises(SystemExit):
        mock_alice.main()
    assert "--mcp needs --hub" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("answers", "error"),
    [
        ("expected-hub", None),
        ("different-hub", "answers as hub different-hub, not expected-hub"),
        (None, "is not running"),
    ],
)
def test_mock_alice_checks_the_hub_it_names(
    tmp_path: Path,
    healthz: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
    answers: str | None,
    error: str | None,
) -> None:
    """#147 r1-1: --hub is verified, and the bridge starts in its checkout, not by URL."""

    url = healthz(answers) if answers else closed_port_url()
    checkout = record_local_hub(tmp_path / "wt", url, "expected-hub")
    monkeypatch.setattr(mock_alice, "select_hub", lambda _selector: local_hub(checkout))
    # An inherited explicit URL would bypass the bridge's own identity check.
    monkeypatch.setenv("ROBOMATE_HUB_URL", url)
    monkeypatch.setenv("ROBOMATE_TOKEN", "inherited")
    monkeypatch.setenv("ROBOMATE_TOKEN_FILE", "inherited")
    if error is not None:
        with pytest.raises(DiscoveryError, match=error):
            mock_alice.bridge_launch("wt")
        return
    env, cwd = mock_alice.bridge_launch("wt")
    assert cwd == checkout
    assert not {"ROBOMATE_HUB_URL", "ROBOMATE_TOKEN", "ROBOMATE_TOKEN_FILE"} & set(env)
    assert mock_alice.bridge_launch(None) == (dict(os.environ), None)


@pytest.mark.parametrize(
    ("backend_kind", "crash_at", "match"),
    [
        (backend_kind, crash_at, match)
        for backend_kind in ("direct", "mcp")
        for crash_at, match in (
            ("delivery", "crash at delivery"),
            ("after_action", "crash after action"),
            ("before_ack", "crash before ack"),
            ("after_reply", "crash after reply"),
        )
    ],
)
async def test_mock_alice_backends_recover_from_every_crash_point(
    backend_kind: str, crash_at: str, match: str, tmp_path: Path
) -> None:
    db_path = tmp_path / f"hub_crash_{backend_kind}_{crash_at}.db"
    initialize_database(db_path)
    clock = FrozenClock()
    event_lease_s = 60.0
    store = HubStore(
        db_path,
        clock=clock,
        monotonic_clock=clock.monotonic,
        default_event_lease_s=event_lease_s,
        detect_host_pauses=False,
    )
    # Each drive bounds a whole task, from check-in to release: the shared
    # full-task budget, not a fixed 5 s, which timed out on a loaded Windows
    # runner (#231). Each worker hold below can span the rest of the crashed
    # drive and all of the recovery drive, in real time: _wait_for does not
    # read the test clock (#207). All of them end as soon as their event
    # arrives, so the budgets only bound a hang.
    drive_timeout_s = FULL_TASK_TIMEOUT_S
    worker_hold_s = 2 * drive_timeout_s

    async def run_worker() -> None:
        bob = store.register_worker("bob", AgentProfile(harness="claude-code"))
        task = await store.await_assignment(bob.context_id, timeout_s=worker_hold_s)
        if not isinstance(task, TaskRecord):
            pytest.fail(f"worker: no task assigned within {worker_hold_s:g} s")
        question_id = store.open_question(task.id, "bob", "Proceed?", "q-1")
        reply = await store.await_reply(task.id, question_id, timeout_s=worker_hold_s)
        if reply is None:
            pytest.fail(f"worker: no reply to its question within {worker_hold_s:g} s")
        store.submit_result(
            task.id,
            "bob",
            TaskState.COMPLETED,
            "Recovered and finished",
        )
        release = await store.await_assignment(bob.context_id, timeout_s=worker_hold_s)
        if release is None:
            pytest.fail(f"worker: release wait expired after {worker_hold_s:g} s")

    async with alice_backend(backend_kind, store) as backend:
        worker_fut = asyncio.create_task(run_worker())
        try:
            with pytest.raises(mock_alice.AliceCrashError, match=match):
                await mock_alice.drive_one_task_with_backend(
                    backend=backend,
                    expected_agent="bob",
                    role="implementer",
                    timeout_s=drive_timeout_s,
                    expected_harness="claude-code",
                    crash_at=crash_at,
                )
            # Every crash leaves a delivery unacked. Expire its lease explicitly
            # so recovery does not depend on a short wall-clock sleep.
            clock.advance(event_lease_s + 1)
            result = await mock_alice.drive_one_task_with_backend(
                backend=backend,
                expected_agent="bob",
                role="implementer",
                timeout_s=drive_timeout_s,
                expected_harness="claude-code",
            )
            await worker_fut
        finally:
            if not worker_fut.done():
                worker_fut.cancel()

    assert result.get("summary") == "Recovered and finished"
    assert len(store.tasks()) == 1
    assert store.get_state()["workflow"]["status"] == WorkflowStatus.ACTIVE.value
    with database(store.path) as connection:
        assert connection.execute("SELECT MAX(delivery_attempts) FROM event").fetchone()[0] >= 2


def test_mock_alice_takeover_requires_join(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["mock-alice.py", "--takeover"])
    with pytest.raises(SystemExit, match="2"):
        mock_alice.main()
    assert "--takeover requires --join" in capsys.readouterr().err


def test_mock_alice_join_result_is_printable_on_cp1252_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#239 CI repair: a served guide can contain characters outside cp1252."""
    import ast
    from io import BytesIO, TextIOWrapper

    result = {"guide": "approved ∧ head_matches — résumé", "guide_sha256": "abc"}

    def fake_run(coro: Any) -> dict[str, str]:
        coro.close()
        return result

    monkeypatch.setattr(mock_alice.asyncio, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["mock-alice.py", "--join"])
    with TextIOWrapper(BytesIO(), encoding="cp1252", errors="strict") as stdout:
        with monkeypatch.context() as output_patch:
            output_patch.setattr(sys, "stdout", stdout)
            mock_alice.main()
        stdout.flush()
        stdout.seek(0)
        printed = stdout.read()
    assert printed.isascii()
    assert ast.literal_eval(printed.removeprefix("SUCCESS: ").strip()) == result


@pytest.mark.parametrize("backend_kind", ["direct", "mcp"])
@pytest.mark.parametrize("role", ["reviewer", "rebase"])
async def test_mock_alice_supplies_pr_head_sha_for_reviewer_and_rebase(
    backend_kind: str, role: str, tmp_path: Path
) -> None:
    db_path = tmp_path / f"role_{role}_{backend_kind}.db"
    initialize_database(db_path)
    store = HubStore(db_path)
    bob = store.register_worker("bob", AgentProfile(harness="codex"))

    async def finish_task() -> None:
        task = await store.await_assignment(bob.context_id, timeout_s=FULL_TASK_TIMEOUT_S)
        if not isinstance(task, TaskRecord):
            pytest.fail(f"worker: no task assigned to bob within {FULL_TASK_TIMEOUT_S:g} s")
        assert task.role == role
        assert task.pr_head_sha == mock_alice.DUMMY_PR_HEAD_SHA
        store.submit_result(
            task_id=task.id,
            agent="bob",
            status=TaskState.COMPLETED,
            summary="Done",
        )

    async with alice_backend(backend_kind, store) as backend:
        drive_fut = asyncio.create_task(
            mock_alice.drive_one_task_with_backend(
                backend=backend,
                expected_agent="bob",
                role=role,
                timeout_s=FULL_TASK_TIMEOUT_S,
                expected_harness="codex",
            )
        )
        finish_fut = asyncio.create_task(finish_task())
        res, _ = await asyncio.gather(drive_fut, finish_fut)
    assert res.get("summary") == "Done"
