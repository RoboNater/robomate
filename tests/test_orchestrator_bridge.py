"""The bridge preserves tool schemas and survives an orchestrator restart."""

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from importlib.metadata import requires
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest
from agent_hub.database import database
from agent_hub.signals import EVENT_KEY
from agent_hub.store import HubStore
from agent_hub_common import AgentProfile, TaskRole, TaskState
from agent_hub_common.accounting import CallRecord
from agent_hub_common.discovery import DiscoveryError, HubEndpoint, NoHubError
from conftest import BASE_URL, TOKEN, closed_port_url, record_local_hub, reserve_port_block, rpc
from fastapi import FastAPI
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError
from packaging.requirements import Requirement
from timing import LIVENESS_S, FrozenClock, wait_until, wait_until_sync
from worker_mcp.client import WorkerHubClient
from worker_mcp.config import WorkerSettings
from worker_mcp.orchestrator import (
    OrchestratorBridge,
    create_orchestrator_mcp,
)
from worker_mcp.tools import create_worker_mcp


def _mcp_row() -> CallRecord:
    return CallRecord(
        boundary="mcp",
        actor="alice",
        tool="get_state",
        outcome="ok",
        bytes_in=10,
        bytes_out=20,
        started="2026-01-01T00:00:00Z",
        finished="2026-01-01T00:00:01Z",
        content_bytes=5,
        repeat_bytes=0,
    )


async def test_disabled_hub_stops_bridge_accounting_without_drop_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    requests = 0

    def disabled(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "x",
                "result": {
                    "recorded": 0,
                    "rejected": 0,
                    "disabled": True,
                },
            },
        )

    bridge = OrchestratorBridge()
    bridge._endpoint = cast(Any, object())
    bridge._client = httpx.AsyncClient(transport=httpx.MockTransport(disabled), base_url=BASE_URL)
    bridge.record_call(_mcp_row())
    await bridge.flush_accounting()
    bridge.record_call(_mcp_row())
    await bridge.close()
    assert requests == 1 and bridge.dropped_calls == 0
    assert "MCP accounting dropped" not in caplog.text


async def test_cancelled_flush_counts_rows_it_cannot_requeue() -> None:
    bridge = OrchestratorBridge()
    bridge._endpoint = cast(Any, object())
    bridge._calls = asyncio.Queue(maxsize=1)
    entered = asyncio.Event()

    async def pending(_method: str, _params: dict[str, Any]) -> dict[str, Any]:
        entered.set()
        await asyncio.Event().wait()
        return {"recorded": 1}

    bridge.call = pending  # type: ignore[assignment]
    bridge.record_call(_mcp_row())
    task = asyncio.create_task(bridge.flush_accounting())
    await entered.wait()
    bridge.record_call(_mcp_row())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert bridge.dropped_calls == 1 and bridge._calls.qsize() == 1


async def _call(server: Any, tool_name: str, **arguments: Any) -> dict[str, Any]:
    result = await server.call_tool(tool_name, arguments)
    assert isinstance(result, tuple)
    return cast(dict[str, Any], result[1])


async def test_bridge_records_only_acknowledged_workflow_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "alice-bridge.jsonl"
    monkeypatch.setenv("HUB_TELEMETRY_LOG", str(path))

    def hub(request: httpx.Request) -> httpx.Response:
        rpc = json.loads(request.content)
        if rpc["method"] == "join":
            return httpx.Response(200, json={"result": {"hub": {"hub_id": "test-hub"}}})
        if rpc["params"].get("run_id") == "rejected-run":
            return httpx.Response(200, json={"error": {"message": "run is unfinished"}})
        return httpx.Response(200, json={"result": {"ok": True}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(hub), base_url=BASE_URL) as client:
        bridge = OrchestratorBridge(http_client=client)
        try:
            await bridge.register(AgentProfile())
            await bridge.call("set_workflow_status", {"status": "active", "summary": "working"})
            with pytest.raises(RuntimeError, match="run is unfinished"):
                await bridge.call(
                    "set_workflow_status",
                    {"status": "done", "summary": "premature", "run_id": "rejected-run"},
                )
            await bridge.call(
                "set_workflow_status",
                {"status": "done", "summary": "private summary", "run_id": "finished-run"},
            )
        finally:
            await bridge.close()

    text = path.read_text(encoding="utf-8")
    completions = [
        (row["agent"], row["hub_id"], row["run_id"])
        for row in map(json.loads, text.splitlines())
        if row["event"] == "workflow_done"
    ]
    assert completions == [("alice", "test-hub", "finished-run")]
    assert "private summary" not in text


async def test_tool_list_matches_legacy_fixture() -> None:
    bridge = OrchestratorBridge()
    tools = await create_orchestrator_mcp(bridge).list_tools()
    actual = [
        tool.model_dump(exclude_none=True, by_alias=True)
        for tool in tools
        if tool.name not in {"join", "get_role_guide"}
    ]
    fixture = Path(__file__).parent / "fixtures/orchestrator-tools.json"
    assert actual == json.loads(fixture.read_text(encoding="utf-8"))
    assert bridge._client is None  # Listing tools does not discover or connect.


async def test_assign_task_description_names_every_task_role() -> None:
    """#551: the assign_task description must name every TaskRole, so a future
    role cannot be left out the way closeout was."""
    bridge = OrchestratorBridge()
    tools = await create_orchestrator_mcp(bridge).list_tools()
    description = next(tool.description for tool in tools if tool.name == "assign_task")
    assert description is not None
    missing = [role.value for role in TaskRole if role.value not in description]
    assert missing == []


def test_worker_mcp_does_not_import_the_hub() -> None:
    """#47: a worker-only install needs neither the agent-hub package nor its server."""

    names = {Requirement(line).name for line in requires("worker-mcp") or []}
    assert "agent-hub-common" in names and "agent-hub" not in names
    script = (
        "import sys, worker_mcp.main, worker_mcp.orchestrator, worker_mcp.tools\n"
        "print(sorted(m for m in sys.modules if m.partition('.')[0] == 'agent_hub'))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True, timeout=60
    )
    assert result.stdout.strip() == "[]"


async def test_discovery_failure_is_a_tool_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(_cwd: Path) -> None:
        raise DiscoveryError("cannot choose a hub; Registered hubs: repo-a, repo-b")

    monkeypatch.setattr("worker_mcp.orchestrator.discover", missing)
    server = create_orchestrator_mcp(OrchestratorBridge())
    await server.list_tools()
    with pytest.raises(ToolError, match="Registered hubs: repo-a, repo-b"):
        await _call(server, "get_state")


async def test_bridge_checks_the_local_hub_identity_before_connecting(
    tmp_path: Path, healthz: Callable[[str], str]
) -> None:
    """#147 r1-1: no bearer call reaches an address that answers as another hub."""

    matching = healthz("expected-hub")
    bridge = OrchestratorBridge(cwd=record_local_hub(tmp_path / "ok", matching, "expected-hub"))
    try:
        assert str(bridge._http().base_url).rstrip("/") == matching
    finally:
        await bridge.close()
    for checkout, url, error in (
        (tmp_path / "taken", healthz("different-hub"), "answers as hub different-hub"),
        (tmp_path / "stopped", closed_port_url(), "is not running"),
    ):
        bridge = OrchestratorBridge(cwd=record_local_hub(checkout, url, "expected-hub"))
        server = create_orchestrator_mcp(bridge)
        with pytest.raises(ToolError, match=error):
            await _call(server, "get_state")
        assert bridge._client is None
        await bridge.close()


async def test_orchestrator_bridge_names_recovery_when_requested_hub_differs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = OrchestratorBridge()
    bridge._endpoint = HubEndpoint(BASE_URL, TOKEN)
    other_hub = HubEndpoint("http://other.test", "other-test-token")
    monkeypatch.setattr("worker_mcp.orchestrator.discover", lambda *args, **kwargs: other_hub)
    with pytest.raises(ToolError, match="use the configured hub"):
        await _call(
            create_orchestrator_mcp(bridge),
            "join",
            name="alice",
            role="orchestrator",
            hub="other",
        )


@pytest.mark.parametrize("key", [None, "decision-key"])
@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
async def test_log_decision_retries_connection_failure(
    key: str | None, error: type[httpx.TransportError], app: FastAPI, hub_store: HubStore
) -> None:
    class FailFirstTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.requests = 0
            self.inner = httpx.ASGITransport(app=app)

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.requests += 1
            if self.requests == 1:
                raise error("connection lost", request=request)
            return await self.inner.handle_async_request(request)

        async def aclose(self) -> None:
            await self.inner.aclose()

    transport = FailFirstTransport()
    bridge = OrchestratorBridge()
    bridge._client = httpx.AsyncClient(
        transport=transport, base_url=BASE_URL, headers={"Authorization": f"Bearer {TOKEN}"}
    )
    try:
        async with app.router.lifespan_context(app):
            await bridge.call("log_decision", {"summary": "s", "rationale": "r", "key": key})
            assert transport.requests == 2
            with database(hub_store.path) as connection:
                assert (
                    connection.execute(
                        "SELECT COUNT(*) FROM decision WHERE summary = 's'"
                    ).fetchone()[0]
                    == 1
                )
    finally:
        await bridge.close()


async def test_orchestrator_calls_declare_the_launch_mode() -> None:
    """#775: the bridge sends the launch mode so status can judge a fallback."""

    captured: list[str | None] = []

    def respond(request: httpx.Request) -> httpx.Response:
        captured.append(request.headers.get("x-robomate-harness-mode"))
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})

    bridge = OrchestratorBridge()
    bridge.harness_mode = "print"
    bridge._client = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url=BASE_URL)
    try:
        assert await bridge.call("hub.heartbeat", {"detach": True}) == {"ok": True}
        assert captured == ["print"]
    finally:
        await bridge.close()


async def test_empty_read_error_is_reported_and_logged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "telemetry.jsonl"
    monkeypatch.setenv("HUB_TELEMETRY_LOG", str(path))
    requests = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        raise httpx.ReadError("", request=request)

    bridge = OrchestratorBridge()
    bridge._client = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url=BASE_URL)
    try:
        server = create_orchestrator_mcp(bridge)
        with pytest.raises(ToolError, match="ReadError"):
            await _call(server, "log_decision", summary="s", rationale="r")
        assert requests == 1  # An unkeyed write may already have been dispatched.
        events = [json.loads(line) for line in path.read_text().splitlines()]
        assert any(e.get("phase") == "error" and e.get("error_type") == "ReadError" for e in events)
    finally:
        await bridge.close()


@pytest.mark.parametrize("message", ["", "private transport detail"])
async def test_read_timeout_explains_how_to_recover(message: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(message, request=request)

    bridge = OrchestratorBridge()
    bridge._client = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url=BASE_URL)
    try:
        with pytest.raises(httpx.ReadTimeout) as exc:
            await bridge.call("log_decision", {"summary": "s", "rationale": "r"})
        assert "ReadTimeout" in str(exc.value)
        assert "read get_state on reconnection" in str(exc.value)
        assert "private transport detail" not in str(exc.value)
    finally:
        await bridge.close()


async def test_idle_connections_expire_before_hub_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_hub_common.discovery import HubEndpoint

    connections = 0

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        try:
            while await reader.readuntil(b"\r\n\r\n"):
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    endpoint = cast(
        HubEndpoint, type("Endpoint", (), {"url": f"http://127.0.0.1:{port}", "token": TOKEN})()
    )
    monkeypatch.setattr("worker_mcp.orchestrator.discover", lambda *args, **kwargs: endpoint)
    bridge = OrchestratorBridge()
    try:
        client = bridge._http()
        pool = client._transport._pool  # type: ignore[attr-defined]
        assert pool._keepalive_expiry < 5.0
        await client.get("/")
        assert connections == 1
        # Simulate an idle age over the hub's five-second timeout without sleeping.
        connection = pool._connections[0]._connection
        connection._expire_at -= 6
        await client.get("/")
        assert connections == 2
    finally:
        await bridge.close()
        server.close()
        await server.wait_closed()


async def test_superseded_heartbeat_stops_without_repeating_error_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = OrchestratorBridge()
    requests = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "x",
                "error": {"code": -32002, "message": "superseded by a newer orchestrator session"},
            },
        )

    bridge._client = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url=BASE_URL)
    monkeypatch.setattr("worker_mcp.orchestrator.asyncio.sleep", AsyncMock())
    try:
        await bridge._heartbeat_loop()
        assert requests == 1
    finally:
        await bridge.close()


@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)
async def test_bridge_close_detaches_its_held_wait(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore, frozen_clock: FrozenClock
) -> None:
    app.state.rpc.guides_dir = Path(__file__).resolve().parents[1] / "guides"
    app.state.rpc.hub_info = {
        "repo_root": "/repo",
        "origin": "git@github.com:example/repo.git",
        "forge": "github",
        "url": BASE_URL,
        "default_branch": "main",
    }
    bridge = OrchestratorBridge(http_client=client)
    await bridge.call("hub.heartbeat", {})
    held = asyncio.create_task(bridge.call("wait_for_event", {"timeout_s": LIVENESS_S}))
    try:
        await wait_until(lambda: hub_store.signals.waiting(EVENT_KEY), "Alice's wait to park")
        last_call_at = hub_store.status_summary()["orchestrator_activity"]["last_call_at"]
        frozen_clock.advance(30)
        await bridge.close()
        status = await client.post("/rpc", json=rpc("hub.status", {}))
        activity = status.json()["result"]["orchestrator_activity"]
        assert activity["session"] == bridge.session
        assert activity["heartbeat_age_s"] is None
        assert activity["holding"] is None
        assert activity["bridge"] == "disconnected"
        assert activity["last_call_at"] == last_call_at
        assert hub_store.signals.waiting(EVENT_KEY) == 0
        assert hub_store.get_state()["unacked_delivered"] == []
        with pytest.raises(RuntimeError, match="orchestrator call cancelled"):
            await asyncio.wait_for(held, LIVENESS_S)
        late = await client.post(
            "/rpc", json=rpc("hub.heartbeat", {}), headers={"X-Robomate-Session": bridge.session}
        )
        assert "ask the operator to resume" in late.json()["error"]["message"]

        successor = OrchestratorBridge(http_client=client)
        try:
            with pytest.raises(RuntimeError, match="join with takeover=true"):
                await successor.call("get_state", {})
            await successor.call("join", {"name": "alice", "takeover": True})
            hub_store.register_worker("bob")
            result = await successor.call("wait_for_event", {"timeout_s": 0})
            assert result["event"]["payload"]["agent"] == "bob"
            assert result["event"]["delivery_attempts"] == 1
        finally:
            await successor.close()
    finally:
        held.cancel()
        await asyncio.gather(held, return_exceptions=True)
        await bridge.close()


@pytest.mark.hub_settings(
    max_wait_s=LIVENESS_S, guides_dir=Path(__file__).resolve().parents[1] / "guides"
)
async def test_worker_task_survives_orchestrator_session_restart(
    app: FastAPI, hub_store: HubStore, tmp_path: Path
) -> None:
    app.state.rpc.guides_dir = Path(__file__).resolve().parents[1] / "guides"
    async with app.router.lifespan_context(app):

        async def orchestrator() -> tuple[OrchestratorBridge, Any]:
            bridge = OrchestratorBridge(cwd=tmp_path)
            bridge._client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=BASE_URL,
                headers={
                    "Authorization": f"Bearer {TOKEN}",
                    "X-Robomate-Actor": "alice",
                    "X-Robomate-Session": bridge.session,
                },
            )
            return bridge, create_orchestrator_mcp(bridge)

        old_bridge, old = await orchestrator()
        worker_http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        worker_client = WorkerHubClient(
            WorkerSettings(hub_url=BASE_URL, token=TOKEN, agent_name="bob"), worker_http
        )
        async with worker_client:
            worker = create_worker_mcp(worker_client, server_name="robomate")
            try:
                assert (await _call(old, "get_state"))["workflow"] is not None
                await _call(worker, "join", name="bob", role="implementer")
                checked_in = (await _call(old, "wait_for_event", timeout_s=0))["event"]
                assert checked_in["kind"] == "agent_checked_in"
                task = await _call(
                    old,
                    "assign_task",
                    agent="bob",
                    role="implementer",
                    title="Fix",
                    instructions="Do it",
                    event_id=checked_in["id"],
                )
                assigned = await _call(worker, "await_assignment", timeout_s=0)
                assert assigned["task_id"] == task["id"]
                assert await worker_client.heartbeat()
                pending = asyncio.create_task(
                    _call(
                        worker,
                        "ask_orchestrator",
                        task_id=task["id"],
                        question="Which?",
                        timeout_s=0.05,
                    )
                )
                question = (
                    await _call(
                        old,
                        "wait_for_event",
                        timeout_s=LIVENESS_S,
                        ack=checked_in["delivery_id"],
                    )
                )["event"]
                assert question["kind"] == "worker_question"
                before = hub_store.get_task(task["id"])
                assert before is not None

                new_bridge, new = await orchestrator()
                try:
                    await _call(new, "join", name="alice", takeover=True)
                    redelivered = (await _call(new, "wait_for_event", timeout_s=0))["event"]
                    assert redelivered["id"] == question["id"]
                    assert redelivered["delivery_attempts"] == 2
                    assert redelivered["delivery_id"] != question["delivery_id"]
                    with pytest.raises(ToolError, match="superseded by a newer orchestrator"):
                        await _call(old, "get_state")
                    after = hub_store.get_task(task["id"])
                    assert after is not None and after.state == before.state
                    assert after.lease_expires == before.lease_expires
                    assert await worker_client.heartbeat()
                    # The first hold can expire while Alice is being restarted.
                    # Retrying the same question keeps its original message ID.
                    assert (await pending) == {"timeout": True}
                    pending = asyncio.create_task(
                        _call(
                            worker,
                            "ask_orchestrator",
                            task_id=task["id"],
                            question="Which?",
                            timeout_s=LIVENESS_S,
                        )
                    )
                    await _call(
                        new,
                        "reply",
                        task_id=task["id"],
                        text="This one",
                        message_id=question["payload"]["message_id"],
                    )
                    assert (await pending)["reply"] == "This one"
                    with database(hub_store.path) as connection:
                        kinds = [row[0] for row in connection.execute("SELECT kind FROM event")]
                    assert "agent_lost" not in kinds and "lease_expired" not in kinds
                finally:
                    await new_bridge.close()
            finally:
                await old_bridge.close()


async def test_stdio_bridges_drive_one_task_against_a_live_hub(tmp_path: Path) -> None:
    from test_cli import _hub_stderr, _hub_stdout, await_hub, hub_state, hub_token, start, stop

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:example/repo.git"],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        cwd=repo,
        check=True,
    )
    # A commit and origin/main, so worktree creation at join (M2 Step 7a #244)
    # has something to check out.
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", "commit"]
        + ["--allow-empty", "-m", "start"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    command = str(Path(sys.executable).with_name("robomate"))
    env = {
        **os.environ,
        "XDG_STATE_HOME": str(tmp_path / "xdg"),
        # The registry and operator credential live under %LOCALAPPDATA% on
        # Windows: isolate them, as tests/test_cli.py does.
        "LOCALAPPDATA": str(tmp_path / "localappdata"),
        # Scan this test's own block, not 842x (#204).
        "ROBOMATE_BASE_PORT": str(reserve_port_block()),
        "PYTHONIOENCODING": "utf-8",
    }
    # #264 r1-1: the same startup/cleanup budgets and file-backed diagnostics
    # as the other live CLI tests; 10 s is shorter than loaded Windows startup.
    hub = start(repo, env)
    try:
        info = await asyncio.to_thread(await_hub, repo, hub)
        bridge_env = {
            **env,
            "ROBOMATE_HUB_URL": str(info["url"]),
            "ROBOMATE_TOKEN_FILE": str(hub_token(repo)),
        }
        orchestrator = StdioServerParameters(
            command=command,
            args=["mcp"],
            env=bridge_env,
            cwd=repo,
        )
        worker = StdioServerParameters(
            command=command,
            args=["mcp"],
            env=bridge_env,
            cwd=repo,
        )
        async with (
            stdio_client(orchestrator) as (alice_read, alice_write),
            ClientSession(alice_read, alice_write) as alice,
            stdio_client(worker) as (bob_read, bob_write),
            ClientSession(bob_read, bob_write) as bob,
        ):
            await alice.initialize()
            await bob.initialize()
            assert {tool.name for tool in (await alice.list_tools()).tools} == {
                tool.name for tool in (await bob.list_tools()).tools
            }
            joined = await alice.call_tool("join", {"name": "alice", "role": "orchestrator"})
            assert not joined.isError
            assert joined.structuredContent is not None
            alice_workspace = Path(joined.structuredContent["workspace_path"])
            created = await alice.call_tool("start_workflow", {"statement": "One task"})
            assert created.structuredContent is not None
            checked = await bob.call_tool("join", {"name": "bob", "role": "implementer"})
            assert checked.structuredContent is not None
            event = await alice.call_tool("wait_for_event", {"timeout_s": 0})
            assert event.structuredContent is not None
            checkin = event.structuredContent["event"]
            assigned = await alice.call_tool(
                "assign_task",
                {
                    "agent": "bob",
                    "role": "implementer",
                    "title": "Fix",
                    "instructions": "Do it",
                    "event_id": checkin["id"],
                },
            )
            assert assigned.structuredContent is not None
            received = await bob.call_tool("await_assignment", {"timeout_s": 0})
            assert received.structuredContent is not None
            assert received.structuredContent["task_id"] == assigned.structuredContent["id"]
            pending = asyncio.create_task(
                bob.call_tool(
                    "ask_orchestrator",
                    {
                        "task_id": assigned.structuredContent["id"],
                        "question": "Which?",
                        # Covers starting a second bridge and replying through
                        # it on a loaded runner; a reply returns early (#207).
                        "timeout_s": 60,
                    },
                )
            )
            question = await alice.call_tool(
                "wait_for_event",
                {
                    "timeout_s": LIVENESS_S,
                    "ack": checkin["delivery_id"],
                },
            )
            assert question.structuredContent is not None
            first_delivery = question.structuredContent["event"]
            assert first_delivery["kind"] == "worker_question"
            # Resume from Alice's worktree while the old bridge still has the event lease.
            replacement = orchestrator.model_copy(update={"cwd": alice_workspace})
            async with (
                stdio_client(replacement) as (new_read, new_write),
                ClientSession(new_read, new_write) as resumed,
            ):
                await resumed.initialize()
                joined = await resumed.call_tool(
                    "join", {"name": "alice", "role": "orchestrator", "takeover": True}
                )
                assert not joined.isError
                repeated = await resumed.call_tool("wait_for_event", {"timeout_s": 0})
                assert repeated.structuredContent is not None
                second_delivery = repeated.structuredContent["event"]
                assert second_delivery["id"] == first_delivery["id"]
                assert second_delivery["delivery_attempts"] == 2
                assert (await alice.call_tool("get_state")).isError
                answered = await resumed.call_tool(
                    "reply",
                    {
                        "task_id": assigned.structuredContent["id"],
                        "text": "This one",
                        "message_id": first_delivery["payload"]["message_id"],
                    },
                )
                assert not answered.isError
            reply = await pending
            assert reply.structuredContent is not None
            assert reply.structuredContent["reply"] == "This one"
        # Exercise the public smoke entry point through the static MCP bridge,
        # replacing the session from the preceding prepared-run scenario.
        joined_cli = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[1] / "dev/fakes/mock-alice.py"),
                "--join",
                "--takeover",
            ],
            cwd=alice_workspace,
            env=bridge_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=LIVENESS_S,
        )
        assert joined_cli.returncode == 0, (
            f"{joined_cli.stderr}\n"
            f"robomate up launcher pid {hub.pid}, return code {hub.poll()}\n"
            f"--- hub stdout ---\n{_hub_stdout(hub)}\n"
            f"--- hub stderr ---\n{_hub_stderr(hub)}"
        )
        assert "'guide_sha256':" in joined_cli.stdout
        assert "'role': 'orchestrator'" in joined_cli.stdout

        def flushed_rows() -> list[tuple[str, int | None]]:
            with sqlite3.connect(hub_state(repo) / "hub.db") as connection:
                return [
                    (tool, content_bytes)
                    for tool, content_bytes in connection.execute(
                        "SELECT tool, content_bytes FROM call_log "
                        "WHERE boundary = 'mcp' AND actor = 'alice'"
                    ).fetchall()
                ]

        def rows_ready() -> list[tuple[str, int | None]]:
            rows = flushed_rows()
            if any(
                tool == "join" and (content_bytes or 0) > 0 for tool, content_bytes in rows
            ) and any(
                tool == "start_workflow" and (content_bytes or 0) > 0
                for tool, content_bytes in rows
            ):
                return rows
            return []

        rows = wait_until_sync(rows_ready, "smoke CLI call_log rows to flush")
        assert rows
    finally:
        stop(repo, env, hub)


@pytest.mark.hub_settings(
    max_wait_s=LIVENESS_S, guides_dir=Path(__file__).resolve().parents[1] / "guides"
)
async def test_an_operator_question_reaches_the_orchestrator_and_the_worker(
    app: FastAPI, hub_store: HubStore
) -> None:
    """#129/#130: ask_user, the operator's hub.answer, user_answered, then the worker's read."""

    async with app.router.lifespan_context(app):
        app.state.rpc.operator_token = "operator-secret"
        bridge = OrchestratorBridge()
        bridge._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-Robomate-Actor": "alice",
                "X-Robomate-Session": bridge.session,
            },
        )
        alice = create_orchestrator_mcp(bridge)
        worker_client = WorkerHubClient(
            WorkerSettings(hub_url=BASE_URL, token=TOKEN, agent_name="bob"),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=BASE_URL,
                headers={"Authorization": f"Bearer {TOKEN}"},
            ),
        )
        async with worker_client:
            worker = create_worker_mcp(worker_client, server_name="robomate")
            try:
                await _call(worker, "join", name="bob", role="worker")
                registration = (await _call(alice, "wait_for_event", timeout_s=0))["event"]
                assert registration["kind"] == "agent_checked_in"
                asked = await _call(alice, "ask_user", question="Merge?", options=["yes", "no"])
                question_id = asked["question_id"]
                assert hub_store.get_state()["workflow"]["status"] == "escalated"
                unanswered = await _call(worker, "get_operator_answer", question_id=question_id)
                assert unanswered["status"] == "unanswered" and unanswered["answer"] is None

                # Alice is already holding when the operator answers.
                waiting = asyncio.create_task(
                    _call(
                        alice,
                        "wait_for_event",
                        timeout_s=LIVENESS_S,
                        ack=registration["delivery_id"],
                    )
                )
                await wait_until(
                    lambda: hub_store.signals.waiting(EVENT_KEY) > 0,
                    "Alice to hold on wait_for_event",
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url=BASE_URL
                ) as operator:
                    response = await operator.post(
                        "/rpc",
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "hub.answer",
                            "params": {"question_id": question_id, "answer": "yes"},
                        },
                        headers={
                            "Authorization": f"Bearer {TOKEN}",
                            "X-Robomate-Operator": "operator-secret",
                        },
                    )
                assert "result" in response.json(), response.json()
                event = (await waiting)["event"]
                assert event["kind"] == "user_answered"
                assert event["payload"] == {"question_id": question_id, "answer": "yes"}
                answered = await _call(worker, "get_operator_answer", question_id=question_id)
                assert answered["status"] == "answered" and answered["answer"] == "yes"

                with pytest.raises(ToolError, match="unknown operator question: 99"):
                    await _call(worker, "get_operator_answer", question_id=99)

                await _call(alice, "set_workflow_status", status="active", summary="Answered")
                task = hub_store.assign_task("bob", "implementer", "Fix", "Do it")
                bound = await _call(
                    alice, "ask_user", question="Wait or reassign?", waiting_on_task_id=task.id
                )
                hub_store.submit_result(task.id, "bob", TaskState.COMPLETED, "Done")
                with database(hub_store.path) as connection:
                    event_id = connection.execute("SELECT MAX(id) FROM event").fetchone()[0]
                await _call(
                    alice,
                    "withdraw_question",
                    question_id=bound["question_id"],
                    reason="Task completed",
                    event_id=event_id,
                )
                withdrawn = await _call(
                    worker, "get_operator_answer", question_id=bound["question_id"]
                )
                assert withdrawn["status"] == "withdrawn" and withdrawn["answer"] is None
                await _call(alice, "set_workflow_status", status="active", summary="Review result")
            finally:
                await bridge.close()


async def test_static_bridge_joins_as_orchestrator_and_fences_worker_tools(
    settings: Any,
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from agent_hub.app import create_app

    hub = create_app(replace(settings, guides_dir=Path(__file__).resolve().parents[1] / "guides"))
    async with (
        hub.router.lifespan_context(hub),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hub),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
    ):
        client = WorkerHubClient(WorkerSettings.unjoined(cwd=tmp_path, environ={}), http)
        server = create_worker_mcp(client, include_orchestrator=True)
        try:
            with pytest.raises(ToolError, match="join"):
                await _call(server, "get_state")
            first = await _call(
                server, "join", name="alice", role="orchestrator", model="test-model"
            )
            assert first["guide_sha256"] and first["hub"]["forge"] == "github"
            for phrase in ("get_state", "start_workflow()", "Do not end your turn"):
                assert phrase in first["guide"]
            assert first["resume_procedure"] is None
            assert (await _call(server, "get_state"))["workflow"] is None
            again = await _call(server, "join", name="alice", role="orchestrator")
            assert again["guide"].startswith("unchanged (")
            for phrase in ("get_state", "start_workflow()", "Do not end your turn"):
                assert phrase in again["guide"]
            assert (await _call(server, "whoami"))["standing_role"] == "orchestrator"
            with pytest.raises(ToolError, match="as orchestrator use wait_for_event"):
                await _call(server, "await_assignment", timeout_s=0)
            for role, page in (("worker", 1), ("orchestrator", None)):
                with pytest.raises(
                    ToolError, match=r'get_role_guide\(role="orchestrator", page=1\)'
                ):
                    await _call(server, "get_role_guide", role=role, page=page)
            with pytest.raises(ToolError, match="start at page=1"):
                await _call(server, "get_role_guide", role="orchestrator", page=0)
            run = await _call(server, "start_workflow", statement="Closeout static bridge")
            await _call(server, "request_closeout_reports", run_id=run["run_id"])
            receipt = await _call(
                server,
                "submit_closeout_report",
                run_id=run["run_id"],
                report={
                    "summary": "Orchestrated.",
                    "outstanding_items": [],
                    "lessons": [],
                    "claims": [],
                },
            )
            assert receipt["author"] == "alice"
        finally:
            await client.close()


ORCHESTRATOR_ONLY_ARGS: dict[str, dict[str, Any]] = {
    "get_state": {},
    "request_closeout_reports": {"run_id": "20261121_00000000"},
    "get_closeout_reports": {"run_id": "20261121_00000000"},
    "start_workflow": {},
    "wait_for_event": {},
    "assign_task": {
        "agent": "bob",
        "role": "implementer",
        "title": "Title",
        "instructions": "Do it",
        "event_id": 1,
    },
    "check_merge_gate": {
        "pr_url": "https://github.com/org/repo/pull/1",
        "expected_head_sha": "a" * 40,
    },
    "reply": {"task_id": "0123456789abcdef0123456789abcdef", "text": "ok", "message_id": 1},
    "set_task_state": {
        "task_id": "0123456789abcdef0123456789abcdef",
        "state": "canceled",
        "note": "stop",
    },
    "release_agent": {"agent": "bob"},
    "set_workflow_status": {"status": "active", "summary": "Working"},
    "log_decision": {"summary": "Decision", "rationale": "Because"},
    "ask_user": {"question": "Merge?"},
    "withdraw_question": {"question_id": 1, "reason": "answered", "event_id": 1},
}


@pytest.mark.hub_settings(guides_dir=Path(__file__).resolve().parents[1] / "guides")
async def test_worker_joined_bridge_gets_the_orchestrator_only_message(
    app: FastAPI, tmp_path: Path
) -> None:
    """#594: a joined worker is told the tool is orchestrator-only, never to re-join as one."""

    from agent_hub_common.orchestrator_tools import OPERATIONS

    shared = {"submit_closeout_report", "get_statement"}
    assert set(ORCHESTRATOR_ONLY_ARGS) == set(OPERATIONS) - shared
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
    ):
        client = WorkerHubClient(WorkerSettings.unjoined(cwd=tmp_path, environ={}), http)
        server = create_worker_mcp(client, include_orchestrator=True)
        try:
            with pytest.raises(ToolError) as unjoined:
                await _call(server, "get_state")
            assert "call join(name=..., role='orchestrator') first" in str(unjoined.value)

            await _call(server, "join", name="bob", role="implementer")
            for tool, arguments in ORCHESTRATOR_ONLY_ARGS.items():
                with pytest.raises(ToolError) as refused:
                    await _call(server, tool, **arguments)
                message = str(refused.value)
                assert f"{tool} is orchestrator-only" in message
                assert "forge" in message
                assert "await_assignment(include_instructions=true)" in message
                assert "join(name=..., role='orchestrator')" not in message
        finally:
            await client.close()


async def test_unjoined_whoami_fails_closed_without_listing_hubs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """#511: an unbound bridge never leaks hub names or suggests hub= to an agent."""

    def missing(*args: Any, **kwargs: Any) -> None:
        # The genuinely unbound case is the one error the bridge rewrites (#511).
        raise NoHubError("outside a checkout; Registered and live hubs: repo-a, repo-b; use hub=")

    monkeypatch.setattr("worker_mcp.client.discover", missing)
    client = WorkerHubClient(WorkerSettings.unjoined(cwd=tmp_path, environ={}))
    server = create_worker_mcp(client)
    try:
        who = await _call(server, "whoami")
        assert who["joined"] is False and who["hub"] is None
        error = who["discovery_error"]
        assert "this robomate bridge has no hub" in error
        assert "report blocked" in error
        assert "repo-a, repo-b" not in error
        assert "hub=" not in error
    finally:
        await client.close()


@pytest.mark.parametrize("explicit", [None, 45.0])
async def test_bridge_uses_profile_default_and_http_margin(
    monkeypatch: pytest.MonkeyPatch, explicit: float | None
) -> None:
    monkeypatch.setenv("HUB_HARNESS", "codex")
    monkeypatch.setenv("HUB_MCP_TIMEOUT_S", "1900")
    monkeypatch.delenv("HUB_DEFAULT_WAIT_S", raising=False)
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"result": {"event": None}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url=BASE_URL
    ) as client:
        bridge = OrchestratorBridge(http_client=client)
        try:
            assert await bridge.call("wait_for_event", {"timeout_s": explicit}) == {"event": None}
            request = seen[0]
            assert json.loads(request.content)["params"]["timeout_s"] == (explicit or 1800)
            assert request.extensions["timeout"]["read"] == (explicit or 1800) + 15
        finally:
            await bridge.close()


async def test_prepared_bridge_pages_guide(settings: Any, tmp_path: Path) -> None:
    from dataclasses import replace

    from agent_hub.app import create_app

    hub = create_app(replace(settings, guides_dir=Path(__file__).resolve().parents[1] / "guides"))
    async with (
        hub.router.lifespan_context(hub),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hub),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
    ):
        bridge = OrchestratorBridge(cwd=tmp_path, http_client=http)
        try:
            server = create_orchestrator_mcp(bridge)
            with pytest.raises(ToolError, match="operator-assigned name and role"):
                await _call(server, "get_role_guide", role="orchestrator", page=1)
            with pytest.raises(ToolError, match="ask the operator for the worker bridge"):
                await _call(server, "join", name="bob", role="worker")
            joined = await _call(server, "join", name="alice", role="orchestrator")
            with pytest.raises(ToolError, match="use the configured orchestrator name"):
                await _call(server, "join", name="other", role="orchestrator")
            with pytest.raises(ToolError, match=r'get_role_guide\(role="orchestrator", page=1\)'):
                await _call(server, "get_role_guide", role="orchestrator")
            with pytest.raises(ToolError, match="start at page=1"):
                await _call(server, "get_role_guide", role="orchestrator", page=0)
            assert len(json.dumps(joined).encode()) < 40000
            assert "get_role_guide" in joined["guide"]
            for phrase in ("get_state", "start_workflow()", "Do not end your turn"):
                assert phrase in joined["guide"]
            full = (await http.get("/guides/orchestrator.md")).text
            parts = []
            for page in range(1, 100):
                result = await _call(server, "get_role_guide", role="orchestrator", page=page)
                header, content = result["result"].split("\n", 1)
                parts.append(content)
                if page == int(header.split("/")[1]):
                    break
            assert "".join(parts) == full
            with pytest.raises(ToolError, match=r'get_role_guide\(role="orchestrator", page=1\)'):
                await _call(server, "get_role_guide", role="worker", page=1)
        finally:
            await bridge.close()


class _CountingTransport(httpx.AsyncBaseTransport):
    """Record guide GETs (path, If-None-Match, status, body bytes) through an ASGI app."""

    def __init__(self, app: FastAPI) -> None:
        self._inner = httpx.ASGITransport(app=app)
        self.requests: list[tuple[str, str | None, int, int]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        await response.aread()
        self.requests.append(
            (
                request.url.path,
                request.headers.get("if-none-match"),
                response.status_code,
                len(response.content),
            )
        )
        return response


async def test_orchestrator_bridge_pages_make_one_guide_download(
    settings: Any, tmp_path: Path
) -> None:
    """#22 Step 4: paging 1..N downloads the guide once; repeat page 1 is a 304."""

    from dataclasses import replace

    from agent_hub.app import create_app

    hub = create_app(replace(settings, guides_dir=Path(__file__).resolve().parents[1] / "guides"))
    counting = _CountingTransport(hub)
    async with (
        hub.router.lifespan_context(hub),
        httpx.AsyncClient(
            transport=counting,
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
    ):
        bridge = OrchestratorBridge(cwd=tmp_path, http_client=http)
        try:
            server = create_orchestrator_mcp(bridge)
            await _call(server, "join", name="alice", role="orchestrator")
            page = 1
            pages = None
            while pages is None or page <= pages:
                result = await _call(server, "get_role_guide", role="orchestrator", page=page)
                header = result["result"].split("\n", 1)[0]
                pages = int(header.split("/")[1])
                page += 1
            guide_gets = [r for r in counting.requests if r[0] == "/guides/orchestrator.md"]
            assert len(guide_gets) == 1
            assert guide_gets[0][1] is None
            assert guide_gets[0][2] == 200
            assert guide_gets[0][3] > 0

            await _call(server, "get_role_guide", role="orchestrator", page=1)
            guide_gets = [r for r in counting.requests if r[0] == "/guides/orchestrator.md"]
            assert len(guide_gets) == 2
            assert guide_gets[1][1] is not None
            assert guide_gets[1][2:] == (304, 0)

            await _call(server, "get_role_guide", role="orchestrator", page=1, force=True)
            guide_gets = [r for r in counting.requests if r[0] == "/guides/orchestrator.md"]
            assert len(guide_gets) == 3
            assert guide_gets[2][1] is None
            assert guide_gets[2][2] == 200
            assert guide_gets[2][3] == guide_gets[0][3]
        finally:
            await bridge.close()


@pytest.mark.hub_settings(guides_dir=Path(__file__).resolve().parents[1] / "guides")
async def test_orchestrator_bridge_guide_telemetry_names_role_and_page(
    app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#927: orchestrator page fetches and failures name the role and page."""

    from agent_hub.guides import guide_response

    guides = Path(__file__).resolve().parents[1] / "guides"
    telemetry_path = tmp_path / "alice-bridge.jsonl"
    monkeypatch.setenv("HUB_TELEMETRY_LOG", str(telemetry_path))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
    ):
        bridge = OrchestratorBridge(cwd=tmp_path, http_client=http)
        server = create_orchestrator_mcp(bridge)
        try:
            await _call(server, "join", name="alice", role="orchestrator")
            pages = 0
            while True:
                pages += 1
                result = await _call(server, "get_role_guide", role="orchestrator", page=pages)
                header = result["result"].split("\n", 1)[0]
                if pages >= int(header.split("/")[1]):
                    break
            with pytest.raises(ToolError, match=r'get_role_guide\(role="orchestrator", page=1\)'):
                await _call(server, "get_role_guide", role="implementer", page=1)
        finally:
            await bridge.close()

    rows = [
        json.loads(line)
        for line in telemetry_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    guide_calls = [
        row
        for row in rows
        if row.get("event") == "tool_call" and row.get("tool") == "get_role_guide"
    ]
    successes = [row for row in guide_calls if row.get("phase") == "success"]
    expected = hashlib.sha256(
        bytes(guide_response(guides, "orchestrator", forge="github").body)
    ).hexdigest()
    assert [row.get("role") for row in successes] == ["orchestrator"] * pages
    assert [row.get("page") for row in successes] == list(range(1, pages + 1))
    assert {row.get("guide_sha256") for row in successes} == {expected}
    error = next(row for row in guide_calls if row.get("phase") == "error")
    assert error.get("role") == "implementer" and error.get("page") == 1
    assert all(
        "role" not in row and "page" not in row
        for row in rows
        if row.get("event") == "tool_call" and row.get("tool") != "get_role_guide"
    )
