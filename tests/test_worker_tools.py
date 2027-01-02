import ast
import hashlib
import json
import subprocess
from collections import Counter
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from agent_hub.store import HubStore
from agent_hub_common import TaskState
from agent_hub_common.orchestrator_tools import OPERATIONS
from conftest import BASE_URL, TOKEN
from fastapi import FastAPI
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import TextContent
from timing import LIVENESS_S
from worker_mcp.client import WorkerHubClient
from worker_mcp.config import WorkerSettings
from worker_mcp.telemetry import guide_text
from worker_mcp.tools import create_worker_mcp

EXPECTED_TOOLS = {
    "submit_closeout_report",
    "join",
    "whoami",
    "get_role_guide",
    "await_assignment",
    "report_progress",
    "ask_orchestrator",
    "submit_result",
    "get_operator_answer",
    "get_statement",
}


async def test_combined_mcp_registers_every_tool_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    registrations: list[str] = []
    add_tool = FastMCP.add_tool

    def record_tool(server: FastMCP, fn: Callable[..., Any], **kwargs: Any) -> None:
        registrations.append(kwargs.get("name") or fn.__name__)
        add_tool(server, fn, **kwargs)

    monkeypatch.setattr(FastMCP, "add_tool", record_tool)
    client = WorkerHubClient(WorkerSettings.unjoined(environ={}))
    server = create_worker_mcp(client, include_orchestrator=True)

    # A new overlapping name must get an explicit role-dispatching implementation.
    assert EXPECTED_TOOLS.intersection(OPERATIONS) == {"submit_closeout_report", "get_statement"}
    expected = EXPECTED_TOOLS.union(OPERATIONS)
    assert Counter(registrations) == Counter(dict.fromkeys(expected, 1))
    assert {tool.name for tool in await server.list_tools()} == expected
    assert "Tool already exists" not in caplog.text


async def test_combined_catalog_has_no_generated_schema_titles() -> None:
    """#1059/r1-1: generated `title` annotations are stripped, real ones kept.

    A schema annotation `title` (string value on a schema object) is
    generated noise; a *property* named `title` (assign_task's required
    argument) is a parameter name inside a `properties` map and must stay.
    For every tool, advertised `properties` must match the argument model
    and every `required` name must be advertised.
    """

    def annotation_titles(schema: Any) -> list[Any]:
        if isinstance(schema, dict):
            found: list[Any] = []
            for key, value in schema.items():
                if key == "properties" and isinstance(value, dict):
                    # Property names, not annotations: recurse into schemas.
                    for sub in value.values():
                        found.extend(annotation_titles(sub))
                elif key == "title" and isinstance(value, str):
                    found.append(value)
                else:
                    found.extend(annotation_titles(value))
            return found
        if isinstance(schema, list):
            return [item for value in schema for item in annotation_titles(value)]
        return []

    client = WorkerHubClient(WorkerSettings.unjoined(environ={}))
    server = create_worker_mcp(client, include_orchestrator=True)
    for tool in await server.list_tools():
        assert annotation_titles(tool.inputSchema) == [], tool.name
        assert annotation_titles(tool.outputSchema) == [], tool.name
        properties = tool.inputSchema.get("properties") or {}
        assert set(tool.inputSchema.get("required", [])) <= set(properties), tool.name
        registered = server._tool_manager.get_tool(tool.name)
        assert registered is not None, tool.name
        argument_model = registered.fn_metadata.arg_model
        assert set(properties) == set(argument_model.model_fields), tool.name
    get_state = next(tool for tool in await server.list_tools() if tool.name == "get_state")
    assert get_state.inputSchema["properties"]["full"] == {"default": False, "type": "boolean"}
    assert "full" not in get_state.inputSchema.get("required", [])


@pytest.mark.hub_settings(guides_dir=Path(__file__).resolve().parents[1] / "guides")
async def test_combined_mcp_get_statement_for_orchestrator_and_worker(
    app: FastAPI, tmp_path: Path
) -> None:
    statement = "Read caf\u00e9 requirements.\r\nKeep this trailing newline.\r\n"
    raw = statement.encode("utf-8")
    sha256 = hashlib.sha256(raw).hexdigest()

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
    ):
        alice = WorkerHubClient(WorkerSettings.unjoined(cwd=tmp_path, environ={}), http)
        bob = WorkerHubClient(WorkerSettings.unjoined(cwd=tmp_path, environ={}), http)
        try:
            orchestrator = create_worker_mcp(alice, include_orchestrator=True)
            worker = create_worker_mcp(bob, include_orchestrator=True)
            await orchestrator.call_tool("join", {"name": "alice", "role": "orchestrator"})
            await orchestrator.call_tool("start_workflow", {"statement": statement})
            await worker.call_tool("join", {"name": "bob", "role": "implementer"})

            for server in (orchestrator, worker):
                result = await server.call_tool("get_statement", {"sha256": sha256})
                assert isinstance(result, tuple)
                stored = result[1]
                assert stored["sha256"] == sha256
                assert stored["statement"].encode("utf-8") == raw
                assert stored["size"] == len(raw)
                with pytest.raises(ToolError, match="unknown statement"):
                    await server.call_tool("get_statement", {"sha256": "0" * 64})
        finally:
            await alice.close()
            await bob.close()


async def test_worker_mcp_tools_list_and_dispatch() -> None:
    settings = WorkerSettings(
        hub_url="http://hub.example",
        token="tok",
        agent_name="bob",
    )
    client = WorkerHubClient(settings)
    client._joined = True
    client.join = AsyncMock(  # type: ignore[method-assign]
        return_value={"status": "registered", "agent": "bob", "role": "implementer"}
    )
    client.whoami = AsyncMock(  # type: ignore[method-assign]
        return_value={"joined": True, "name": "bob", "role": "implementer"}
    )
    client.get_role_guide = AsyncMock(return_value="# Guide\nContent")  # type: ignore[method-assign]
    client.await_assignment = AsyncMock(  # type: ignore[method-assign]
        return_value={"task_id": "t1", "role": "implementer", "instructions": "Do it"}
    )
    client.report_progress = AsyncMock(return_value={"ok": True, "note": "working"})  # type: ignore[method-assign]
    client.ask_orchestrator = AsyncMock(return_value={"reply": "yes"})  # type: ignore[method-assign]
    client.submit_result = AsyncMock(return_value={"status": "completed", "task_id": "t1"})  # type: ignore[method-assign]
    client.get_operator_answer = AsyncMock(return_value={"question_id": 1, "status": "unanswered"})  # type: ignore[method-assign]
    client.get_statement = AsyncMock(  # type: ignore[method-assign]
        return_value={"sha256": "s" * 64, "statement": "Do it", "size": 5}
    )

    server = create_worker_mcp(client)
    tools = await server.list_tools()
    tool_by_name = {t.name: t for t in tools}
    assert set(tool_by_name) == EXPECTED_TOOLS
    assert (
        tool_by_name["join"].description
        == "Call when the user asks you to join robomate. Use the name, role, and optional "
        "join_grant the user gives."
    )
    closeout_description = " ".join(
        (tool_by_name["submit_closeout_report"].description or "").split()
    )
    for fragment in (
        "Findings listed as outstanding or resolved must match the hub's closeout context",
        "not memory of the review",
        "re-read a PR/MR description before restating it",
        "with the time of the read",
    ):
        assert fragment in closeout_description, fragment

    async def call(tool_name: str, **args: Any) -> Any:
        result = await server.call_tool(tool_name, args)
        assert isinstance(result, tuple)
        return result[1]

    assert (await call("join", role="implementer", name="bob")) == {
        "status": "registered",
        "agent": "bob",
        "role": "implementer",
    }
    assert (await call("whoami")) == {
        "joined": True,
        "name": "bob",
        "role": "implementer",
    }
    assert (await call("get_role_guide", role="implementer")) == {"result": "# Guide\nContent"}
    assert (await call("await_assignment", timeout_s=60.0)) == {
        "task_id": "t1",
        "role": "implementer",
        "instructions": "Do it",
    }
    assert (await call("report_progress", task_id="t1", note="working")) == {
        "ok": True,
        "note": "working",
    }
    assert (
        await call("ask_orchestrator", task_id="t1", question="is this ok?", timeout_s=30.0)
    ) == {"reply": "yes"}
    assert (
        await call(
            "submit_result",
            task_id="t1",
            result={
                "outcome": "completed",
                "summary": "Done",
                "pr_url": "https://github.com/org/repo/pull/1",
                "head_sha": "0123456789abcdef0123456789abcdef01234567",
            },
        )
    ) == {"status": "completed", "task_id": "t1"}
    assert (await call("get_operator_answer", question_id=1)) == {
        "question_id": 1,
        "status": "unanswered",
    }
    assert (await call("get_statement", sha256="s" * 64)) == {
        "sha256": "s" * 64,
        "statement": "Do it",
        "size": 5,
    }


async def test_mcp_unbound_bridge_fails_closed_without_leaking_hubs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MCP tool layer replaces a hub-listing discovery error with a blocked hint (#511)."""

    from agent_hub_common.discovery import NoHubError

    def listing_error(
        cwd: Path, environ: Any, *, selector: Any = None, list_hubs: bool = True
    ) -> Any:
        # The genuinely unbound case is the one error the bridge rewrites (#511).
        raise NoHubError(
            "no hub is recorded for checkout /unbound. Live hubs:\n"
            "  alpha  http://alpha:8420  hub_id hub-a\n"
            "  beta   http://beta:8420   hub_id hub-b"
        )

    monkeypatch.setattr("worker_mcp.client.discover", listing_error)
    monkeypatch.setattr("worker_mcp.client.find_hub", listing_error)
    client = WorkerHubClient(WorkerSettings.unjoined(cwd=Path("/unbound"), environ={}))
    server = create_worker_mcp(client)

    with pytest.raises(ToolError) as joined:
        await server.call_tool("join", {"name": "bob", "role": "implementer"})
    message = str(joined.value)
    assert "this robomate bridge has no hub" in message
    assert "report blocked" in message
    assert "hub=" not in message
    assert "hub-a" not in message and "http://alpha" not in message

    # #526: an agent-chosen hub cannot select from the registry either.
    with pytest.raises(ToolError) as selected:
        await server.call_tool("join", {"name": "bob", "role": "implementer", "hub": "alpha"})
    selected_message = str(selected.value)
    assert "this robomate bridge has no hub" in selected_message
    assert "report blocked" in selected_message
    assert "alpha" not in selected_message
    assert "hub-a" not in selected_message
    assert "http://alpha" not in selected_message

    who = await server.call_tool("whoami", {})
    assert isinstance(who, tuple)
    assert who[1]["joined"] is False
    assert "this robomate bridge has no hub" in who[1]["discovery_error"]
    assert "hub-a" not in who[1]["discovery_error"]


async def test_unjoined_bridge_refuses_other_tools_and_names_join() -> None:
    client = WorkerHubClient(WorkerSettings.unjoined())
    server = create_worker_mcp(client)

    whoami_res = await server.call_tool("whoami", {})
    assert isinstance(whoami_res, tuple)
    assert whoami_res[1]["joined"] is False

    guarded_calls: list[tuple[str, dict[str, Any]]] = [
        ("get_role_guide", {"role": "implementer"}),
        ("await_assignment", {}),
        ("report_progress", {"task_id": "t1", "note": "step"}),
        ("ask_orchestrator", {"task_id": "t1", "question": "q?"}),
        (
            "submit_result",
            {
                "task_id": "t1",
                "result": {
                    "outcome": "completed",
                    "summary": "Done",
                    "pr_url": "https://github.com/org/repo/pull/1",
                    "head_sha": "0123456789abcdef0123456789abcdef01234567",
                },
            },
        ),
        ("get_operator_answer", {"question_id": 1}),
        ("get_statement", {"sha256": "s" * 64}),
    ]
    for tool_name, args in guarded_calls:
        with pytest.raises(ToolError, match="join"):
            await server.call_tool(tool_name, args)


def _bridge_rows(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


@pytest.mark.hub_settings(guides_dir=Path(__file__).resolve().parents[1] / "guides")
async def test_combined_bridge_orchestrator_calls_write_the_same_telemetry(
    app: FastAPI, tmp_path: Path
) -> None:
    """#786: orchestrator calls through the combined bridge leave tool_call rows.

    A forwarded operation, and the orchestrator branches of the shared
    `submit_closeout_report` and `get_statement`, write the same start/finish
    records a worker's calls leave: failures and wire sizes included, a held
    `wait_for_event` already visible while in flight, and no payload text.
    """

    telemetry_path = tmp_path / "alice-bridge.jsonl"
    statement = "Close the combined-bridge run.\n"

    class InstrumentedTransport(httpx.AsyncBaseTransport):
        """Proxy the real app, checking one hold and refusing one other."""

        def __init__(self) -> None:
            self.inner = httpx.ASGITransport(app=app)

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/rpc":
                body = json.loads(request.content)
                ack = (
                    body.get("params", {}).get("ack")
                    if body.get("method") == "wait_for_event"
                    else None
                )
                if ack == "in-flight-check":
                    starts = [
                        row
                        for row in _bridge_rows(telemetry_path)
                        if row.get("event") == "tool_call"
                        and row.get("tool") == "wait_for_event"
                        and row.get("phase") == "start"
                    ]
                    assert starts, "a held wait_for_event left no start row"
                elif ack == "refuse-me":
                    return httpx.Response(
                        200, json={"error": {"code": -32000, "message": "the hub refused"}}
                    )
            return await self.inner.handle_async_request(request)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=InstrumentedTransport(),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
    ):
        alice = WorkerHubClient(
            WorkerSettings.unjoined(
                cwd=tmp_path,
                environ={"HUB_TELEMETRY_LOG": str(telemetry_path), "AGENT_NAME": "alice"},
            ),
            http,
        )
        server = create_worker_mcp(alice, include_orchestrator=True)
        try:
            joined = await server.call_tool("join", {"name": "alice", "role": "orchestrator"})
            assert isinstance(joined, tuple) and joined[1]["status"] == "registered"
            started = await server.call_tool("start_workflow", {"statement": statement})
            assert isinstance(started, tuple)
            run_id = started[1]["run_id"]
            sha256 = hashlib.sha256(statement.encode("utf-8")).hexdigest()

            for arguments in ({"timeout_s": 0}, {"timeout_s": 0, "ack": "in-flight-check"}):
                result = await server.call_tool("wait_for_event", arguments)
                assert isinstance(result, tuple) and "event" in result[1]
            with pytest.raises(ToolError, match="the hub refused"):
                await server.call_tool("wait_for_event", {"timeout_s": 0, "ack": "refuse-me"})

            requested = await server.call_tool("request_closeout_reports", {"run_id": run_id})
            assert isinstance(requested, tuple)
            receipt = await server.call_tool(
                "submit_closeout_report",
                {
                    "run_id": run_id,
                    "report": {
                        "summary": "Orchestrated.",
                        "outstanding_items": [],
                        "lessons": [],
                        "claims": [],
                    },
                },
            )
            assert isinstance(receipt, tuple) and receipt[1]["author"] == "alice"
            stored = await server.call_tool("get_statement", {"sha256": sha256})
            assert isinstance(stored, tuple) and stored[1]["statement"] == statement
        finally:
            await alice.close()

    calls = [
        record for record in _bridge_rows(telemetry_path) if record.get("event") == "tool_call"
    ]
    assert [(record["tool"], record["phase"]) for record in calls] == [
        ("join", "start"),
        ("join", "success"),
        ("start_workflow", "start"),
        ("start_workflow", "success"),
        ("wait_for_event", "start"),
        ("wait_for_event", "success"),
        ("wait_for_event", "start"),
        ("wait_for_event", "success"),
        ("wait_for_event", "start"),
        ("wait_for_event", "error"),
        ("request_closeout_reports", "start"),
        ("request_closeout_reports", "success"),
        ("submit_closeout_report", "start"),
        ("submit_closeout_report", "success"),
        ("get_statement", "start"),
        ("get_statement", "success"),
    ]
    assert all(record["agent"] == "alice" for record in calls)

    success = next(
        record
        for record in calls
        if record["tool"] == "wait_for_event" and record["phase"] == "success"
    )
    assert success["mcp_request_bytes"] > 0
    assert success["mcp_result_bytes"] > 0
    assert success["http_requests"] == 1
    assert success["http_request_bytes"] > 0 and success["http_response_bytes"] > 0
    error = next(
        record
        for record in calls
        if record["tool"] == "wait_for_event" and record["phase"] == "error"
    )
    assert error["error_type"] == "RuntimeError" and "the hub refused" in error["error"]
    assert error["http_requests"] == 1

    text = telemetry_path.read_text(encoding="utf-8")
    assert statement not in text and "Orchestrated." not in text


@pytest.mark.hub_settings(guides_dir=Path(__file__).resolve().parents[1] / "guides")
async def test_combined_bridge_names_orchestrator_records_after_her_join(
    app: FastAPI, tmp_path: Path
) -> None:
    """#786 r1-1: without a pinned AGENT_NAME, her records still carry her joined name.

    The join's own start row precedes the join, so it keeps the pre-join name
    exactly as a worker's does; every record after the join carries the name
    the hub accepted.
    """

    telemetry_path = tmp_path / "alice-bridge.jsonl"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
    ):
        alice = WorkerHubClient(
            WorkerSettings.unjoined(
                cwd=tmp_path, environ={"HUB_TELEMETRY_LOG": str(telemetry_path)}
            ),
            http,
        )
        server = create_worker_mcp(alice, include_orchestrator=True)
        try:
            joined = await server.call_tool("join", {"name": "alice", "role": "orchestrator"})
            assert isinstance(joined, tuple) and joined[1]["status"] == "registered"
            state = await server.call_tool("get_state", {})
            assert isinstance(state, tuple)
        finally:
            await alice.close()

    calls = [
        record for record in _bridge_rows(telemetry_path) if record.get("event") == "tool_call"
    ]
    assert [(record["tool"], record["phase"], record["agent"]) for record in calls] == [
        ("join", "start", ""),
        ("join", "success", "alice"),
        ("get_state", "start", "alice"),
        ("get_state", "success", "alice"),
    ]


async def test_worker_mcp_tool_boundary_writes_telemetry(tmp_path: Path) -> None:
    telemetry_path = tmp_path / "worker.jsonl"
    settings = WorkerSettings(
        hub_url="http://hub.example",
        token="tok",
        agent_name="bob",
        telemetry_log=telemetry_path,
    )
    client = WorkerHubClient(settings)
    client._joined = True
    client.await_assignment = AsyncMock(return_value={"timeout": True})  # type: ignore[method-assign]
    server = create_worker_mcp(client)

    result = await server.call_tool(
        "await_assignment", {"timeout_s": 0.1, "include_instructions": True}
    )

    client.await_assignment.assert_awaited_once_with(0.1, include_instructions=True)
    assert isinstance(result, tuple)
    records = [json.loads(line) for line in telemetry_path.read_text(encoding="utf-8").splitlines()]
    calls = [record for record in records if record.get("event") == "tool_call"]
    assert [(record["phase"], record.get("outcome")) for record in calls] == [
        ("start", None),
        ("success", "timeout"),
    ]


async def test_worker_get_role_guide_telemetry_carries_the_guide_digest(
    tmp_path: Path,
) -> None:
    """#814/#927: a worker's guide fetch names its role, page and received text."""

    telemetry_path = tmp_path / "worker.jsonl"
    settings = WorkerSettings(
        hub_url="http://hub.example",
        token="tok",
        agent_name="bob",
        telemetry_log=telemetry_path,
    )
    client = WorkerHubClient(settings)
    client._joined = True
    guide = guide_text("# Implementer\n")
    client.get_role_guide = AsyncMock(return_value=guide)  # type: ignore[method-assign]
    client.get_role_guide_full = AsyncMock(return_value=guide)  # type: ignore[method-assign]
    server = create_worker_mcp(client)

    result = await server.call_tool("get_role_guide", {"role": "implementer"})
    paged = await server.call_tool("get_role_guide", {"role": " implementer ", "page": 1})

    assert isinstance(result, tuple) and result[1] == {"result": "# Implementer\n"}
    assert isinstance(paged, tuple) and paged[1]["result"].startswith("Page 1/1\n")
    successes = [
        record
        for record in _bridge_rows(telemetry_path)
        if record.get("tool") == "get_role_guide" and record.get("phase") == "success"
    ]
    expected = hashlib.sha256(guide.encode("utf-8")).hexdigest()
    assert len(successes) == 2
    unpaged_record, paged_record = successes
    assert unpaged_record.get("guide_sha256") == expected
    assert unpaged_record.get("role") == "implementer"
    assert "page" not in unpaged_record
    assert paged_record.get("guide_sha256") == expected
    assert paged_record.get("role") == "implementer"
    assert paged_record.get("page") == 1


async def test_worker_get_role_guide_page_render_failure_is_error_telemetry(
    tmp_path: Path,
) -> None:
    """#927 r1-1: an out-of-range page is an observed error, not a success."""

    telemetry_path = tmp_path / "worker.jsonl"
    settings = WorkerSettings(
        hub_url="http://hub.example",
        token="tok",
        agent_name="bob",
        telemetry_log=telemetry_path,
    )
    client = WorkerHubClient(settings)
    client._joined = True
    client.get_role_guide_full = AsyncMock(  # type: ignore[method-assign]
        return_value=guide_text("# One page\n")
    )
    server = create_worker_mcp(client)

    with pytest.raises(ToolError, match="page exceeds guide page count"):
        await server.call_tool("get_role_guide", {"role": "implementer", "page": 2})

    finishes = [
        record
        for record in _bridge_rows(telemetry_path)
        if record.get("event") == "tool_call"
        and record.get("tool") == "get_role_guide"
        and record.get("phase") in {"success", "error"}
    ]
    assert len(finishes) == 1
    error = finishes[0]
    assert error.get("phase") == "error"
    assert error.get("role") == "implementer"
    assert error.get("page") == 2
    assert error.get("error_type") == "ValueError"


@pytest.mark.hub_settings(guides_dir=Path(__file__).resolve().parents[1] / "guides")
async def test_worker_get_role_guide_error_telemetry_carries_role(
    app: FastAPI, tmp_path: Path
) -> None:
    """#927: a failed worker guide fetch names the validated role it requested."""

    telemetry_path = tmp_path / "worker.jsonl"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
    ):
        bob = WorkerHubClient(
            WorkerSettings.unjoined(
                cwd=tmp_path, environ={"HUB_TELEMETRY_LOG": str(telemetry_path)}
            ),
            http,
        )
        server = create_worker_mcp(bob)
        try:
            joined = await server.call_tool("join", {"name": "bob", "role": "implementer"})
            assert isinstance(joined, tuple)
            with pytest.raises(ToolError, match="not found"):
                await server.call_tool("get_role_guide", {"role": " denise "})
        finally:
            await bob.close()

    error = next(
        record
        for record in _bridge_rows(telemetry_path)
        if record.get("tool") == "get_role_guide" and record.get("phase") == "error"
    )
    assert error.get("role") == "denise"
    assert "page" not in error


@pytest.mark.hub_settings(guides_dir=Path(__file__).resolve().parents[1] / "guides")
async def test_orchestrator_get_role_guide_telemetry_digests_the_full_guide(
    app: FastAPI, tmp_path: Path
) -> None:
    """A paged fetch keeps the digest of the complete served guide (#814)."""

    from agent_hub.guides import guide_response

    guides = Path(__file__).resolve().parents[1] / "guides"
    telemetry_path = tmp_path / "alice-bridge.jsonl"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
    ):
        alice = WorkerHubClient(
            WorkerSettings.unjoined(
                cwd=tmp_path, environ={"HUB_TELEMETRY_LOG": str(telemetry_path)}
            ),
            http,
        )
        server = create_worker_mcp(alice, include_orchestrator=True)
        try:
            joined = await server.call_tool("join", {"name": "alice", "role": "orchestrator"})
            assert isinstance(joined, tuple) and joined[1]["status"] == "registered"
            pages = 0
            while True:
                pages += 1
                result = await server.call_tool(
                    "get_role_guide", {"role": "orchestrator", "page": pages}
                )
                assert isinstance(result, tuple)
                header = result[1]["result"].split("\n", 1)[0]
                if pages >= int(header.split("/")[1]):
                    break
        finally:
            await alice.close()

    expected = hashlib.sha256(
        bytes(guide_response(guides, "orchestrator", forge="github").body)
    ).hexdigest()
    successes = [
        record
        for record in _bridge_rows(telemetry_path)
        if record.get("tool") == "get_role_guide" and record.get("phase") == "success"
    ]
    assert [record.get("role") for record in successes] == ["orchestrator"] * pages
    assert [record.get("page") for record in successes] == list(range(1, pages + 1))
    assert all(record.get("guide_sha256") == expected for record in successes)


SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            {"outcome": "completed", "head_sha": SHA, "summary": "Rebased"},
            id="clean-rebase-without-pr-url",
        ),
        pytest.param(
            {
                "outcome": "completed",
                "pr_url": "https://github.com/org/repo/pull/1",
                "head_sha": SHA,
                "conflict_files": ["README.md"],
                "resolution_summary": "Kept both",
                "summary": "Rebased",
            },
            id="rebase-that-also-names-its-pr",
        ),
        pytest.param(
            {
                "outcome": "completed",
                "pr_url": "https://github.com/org/repo/pull/1",
                "head_sha": SHA,
                "summary": "Done",
            },
            id="implementer",
        ),
        pytest.param(
            {
                "outcome": "completed",
                "pr_url": "https://github.com/org/repo/pull/1",
                "head_sha": SHA,
                "commits": [SHA[:7]],
                "resolved_finding_ids": ["r1-1"],
                "summary": "Done",
            },
            id="invalid-implementer-that-fits-rebase-schema",
        ),
        pytest.param(
            {"verdict": "approved", "reviewed_head_sha": SHA, "summary": "Approved"},
            id="reviewer",
        ),
        pytest.param(
            {"outcome": "completed", "items": [], "steps": [], "summary": "Closed out"},
            id="closeout",
        ),
    ],
)
async def test_submit_result_passes_the_supplied_body_through(body: dict[str, Any]) -> None:
    settings = WorkerSettings(hub_url="http://hub.example", token="t", agent_name="b")
    client = WorkerHubClient(settings)
    client._joined = True
    client.submit_result = AsyncMock(return_value={"status": "completed"})  # type: ignore[method-assign]
    server = create_worker_mcp(client)

    await server.call_tool("submit_result", {"task_id": "t1", "result": body})

    client.submit_result.assert_awaited_once_with("t1", body)


@pytest.mark.hub_settings(guides_dir=Path(__file__).resolve().parents[1] / "guides")
async def test_submit_result_rejects_short_commit_and_accepts_retry(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    worker = WorkerHubClient(WorkerSettings.unjoined(environ={}), client)
    server = create_worker_mcp(worker)
    try:
        async with create_connected_server_and_client_session(
            server, read_timeout_seconds=timedelta(seconds=LIVENESS_S)
        ) as session:
            joined = await session.call_tool("join", {"name": "bob", "role": "implementer"})
            assert not joined.isError, joined.content
            task = hub_store.assign_task("bob", "implementer", "Address review", "Fix r1-1")
            assignment = await session.call_tool("await_assignment", {"timeout_s": 0})
            assert assignment.structuredContent is not None
            assert assignment.structuredContent["task_id"] == task.id
            result = {
                "outcome": "completed",
                "summary": "Addressed review",
                "pr_url": "https://github.com/org/repo/pull/1",
                "head_sha": SHA,
                "commits": [SHA[:7]],
                "resolved_finding_ids": ["r1-1"],
                "disputed_finding_ids": ["r1-2"],
            }

            rejected = await session.call_tool(
                "submit_result", {"task_id": task.id, "result": result}
            )
            assert rejected.isError, rejected.structuredContent
            error = rejected.content[0]
            assert isinstance(error, TextContent)
            assert "commits.0" in error.text
            still_open = hub_store.get_task(task.id)
            assert still_open is not None and still_open.state is TaskState.WORKING
            assert still_open.result is None

            result["commits"] = [SHA]
            accepted = await session.call_tool(
                "submit_result", {"task_id": task.id, "result": result}
            )
            assert not accepted.isError, accepted.content
            assert accepted.structuredContent is not None
            assert accepted.structuredContent["result"] == result
            stored = hub_store.get_task(task.id)
            assert stored is not None and stored.state is TaskState.COMPLETED
            assert stored.result is not None
            assert {key: stored.result[key] for key in result} == result
    finally:
        await worker.close()


async def test_submit_result_telemetry_identifies_task_on_error(tmp_path: Path) -> None:
    telemetry_path = tmp_path / "worker.jsonl"
    settings = WorkerSettings(
        hub_url="http://hub.example",
        token="t",
        agent_name="bob",
        telemetry_log=telemetry_path,
    )
    client = WorkerHubClient(settings)
    client._joined = True
    client.submit_result = AsyncMock(side_effect=RuntimeError("already completed"))  # type: ignore[method-assign]
    server = create_worker_mcp(client)

    with pytest.raises(ToolError, match="already completed"):
        await server.call_tool(
            "submit_result",
            {
                "task_id": "wrong-task-id",
                "result": {
                    "outcome": "completed",
                    "pr_url": "https://github.com/org/repo/pull/1",
                    "head_sha": SHA,
                    "summary": "Done",
                },
            },
        )

    records = [json.loads(line) for line in telemetry_path.read_text(encoding="utf-8").splitlines()]
    calls = [record for record in records if record.get("event") == "tool_call"]
    assert [(record["phase"], record["task_id"]) for record in calls] == [
        ("start", "wrong-task-id"),
        ("error", "wrong-task-id"),
    ]


async def test_submit_result_schema_carries_commits_pattern() -> None:
    """#371: the worker MCP submit_result schema exposes the commits pattern."""
    settings = WorkerSettings(hub_url="http://hub.example", token="t", agent_name="b")
    server = create_worker_mcp(WorkerHubClient(settings))
    tools = await server.list_tools()
    tool = next(t for t in tools if t.name == "submit_result")
    schema = tool.inputSchema
    commits = schema["$defs"]["ImplementerResult"]["properties"]["commits"]
    assert commits["items"]["pattern"] == r"^[0-9a-fA-F]{40}$"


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


@pytest.mark.hub_settings(guides_dir=Path(__file__).resolve().parents[1] / "guides")
async def test_orchestrator_can_refetch_complete_guide_in_pages(
    app: FastAPI, tmp_path: Path
) -> None:
    counting = _CountingTransport(app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=counting,
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
    ):
        alice = WorkerHubClient(WorkerSettings.unjoined(cwd=tmp_path, environ={}), http)
        try:
            server = create_worker_mcp(alice, include_orchestrator=True)
            joined = await server.call_tool("join", {"name": "alice", "role": "orchestrator"})
            assert isinstance(joined, tuple)
            original = (await http.get("/guides/orchestrator.md")).text
            assert "get_role_guide" in joined[1]["guide"]
            for phrase in ("get_state", "start_workflow()", "Do not end your turn"):
                assert phrase in joined[1]["guide"]
            assert len(json.dumps(joined[1]).encode()) < 40000
            parts = []
            for page in range(1, 100):
                result = await server.call_tool(
                    "get_role_guide", {"role": "orchestrator", "page": page}
                )
                assert isinstance(result, tuple)
                header, content = result[1]["result"].split("\n", 1)
                assert len(json.dumps(result[1]).encode()) < 40000
                parts.append(content)
                if page == int(header.split("/")[1]):
                    break
            assert "".join(parts) == original
            assert len(parts) <= 5
            assert "# GitHub Orchestrator Appendix" in original
            # #22 Step 4: pages 1..N made one full HTTP download, not N. The
            # direct fetch of `original` above is cleared from the count.
            guide_gets = [r for r in counting.requests if r[0] == "/guides/orchestrator.md"]
            downloads = [r for r in guide_gets if r[2] == 200]
            assert len(downloads) == 2  # the direct fetch plus page 1's single download
            assert downloads[1][1] is None
            assert guide_gets[-1] == downloads[1]
            # A repeat page 1 validates conditionally (304, empty body), and
            # force=True re-downloads unconditionally.
            await server.call_tool("get_role_guide", {"role": "orchestrator", "page": 1})
            guide_gets = [r for r in counting.requests if r[0] == "/guides/orchestrator.md"]
            assert guide_gets[-1][1] is not None
            assert guide_gets[-1][2:] == (304, 0)
            await server.call_tool(
                "get_role_guide", {"role": "orchestrator", "page": 1, "force": True}
            )
            guide_gets = [r for r in counting.requests if r[0] == "/guides/orchestrator.md"]
            assert guide_gets[-1][1] is None
            assert guide_gets[-1][2] == 200
            with pytest.raises(ToolError, match="only fetch its own guide"):
                await server.call_tool("get_role_guide", {"role": "implementer", "page": 1})
        finally:
            await alice.close()


@pytest.mark.hub_settings(guides_dir=Path(__file__).resolve().parents[1] / "guides")
@pytest.mark.parametrize("role", ["orchestrator", "worker", "implementer", "reviewer"])
async def test_join_guide_can_be_retrieved_separately(
    app: FastAPI, tmp_path: Path, role: str
) -> None:
    """Join may exceed client limits; the guide must remain retrievable separately."""
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
    ):
        client = WorkerHubClient(WorkerSettings.unjoined(cwd=tmp_path, environ={}), http)
        try:
            server = create_worker_mcp(client, include_orchestrator=True)
            joined = await server.call_tool(
                "join", {"name": "alice" if role == "orchestrator" else "bob", "role": role}
            )
            assert isinstance(joined, tuple)
            # #814: the joining bridge reports where its code came from, and
            # the hub keeps it beside the hub's own revision for the manifest.
            stored = app.state.store.agent_by_name("alice" if role == "orchestrator" else "bob")
            assert stored is not None and stored.bridge_source is not None
            assert stored.bridge_source["version"]
            # 40 KB leaves headroom below supported harness tool-output limits (#632).
            assert len(json.dumps(joined[1]).encode()) < 40000
            if role == "orchestrator":
                result = await server.call_tool("get_role_guide", {"role": role, "page": 1})
                assert isinstance(result, tuple)
                assert result[1]["result"].startswith("Page 1/")
            else:
                # #22 Step 4: join already delivered the worker guide, so a
                # repeat conditional fetch returns `unchanged (<sha256>)`;
                # force=True returns the full text join delivered.
                result = await server.call_tool("get_role_guide", {"role": "worker"})
                assert isinstance(result, tuple)
                digest = joined[1]["guide_sha256"]
                assert result[1]["result"] == (
                    f"unchanged ({digest}): the copy you received earlier in this "
                    "session still applies; call get_role_guide(role=worker, "
                    "force=True) if your context was compacted"
                )
                forced = await server.call_tool("get_role_guide", {"role": "worker", "force": True})
                assert isinstance(forced, tuple)
                assert forced[1]["result"] == joined[1]["guide"]
                role_result = await server.call_tool("get_role_guide", {"role": role})
                assert isinstance(role_result, tuple)
                assert "get_role_guide" in joined[1]["role_guide"]
                if role == "worker":
                    # The standing-role fetch repeats the worker fetch above.
                    assert role_result[1]["result"].startswith(f"unchanged ({digest})")
                else:
                    title = role.title()
                    assert role_result[1]["result"].startswith(f"# {title}\n")
                    assert "# GitHub Forge Appendix" in role_result[1]["result"]
                assert joined[1]["next_call"] == "await_assignment"
                launcher = ast.parse(
                    (Path(__file__).resolve().parents[1] / "internal/launcher_common.py").read_text(
                        encoding="utf-8"
                    )
                )
                rule = next(
                    ast.literal_eval(node.value)
                    for node in launcher.body
                    if isinstance(node, ast.Assign)
                    and any(
                        isinstance(target, ast.Name) and target.id == "WORKER_TURN_RULE"
                        for target in node.targets
                    )
                )
                assert joined[1]["turn_instruction"] == (
                    "Call await_assignment without timeout_s next. " + rule
                )
                assert "Call await_assignment without timeout_s" in joined[1]["turn_instruction"]
                assert "Every reply must contain a tool call" in rule
                assert "release: true" in rule
                assert "If you wait for CI or other work, wait in the foreground" in rule
                assert "Wait for CI" + " and other work in the foreground" not in rule
                assert "Do not end your turn until await_assignment returns release: true" in rule
                assert list(joined[1]).index("turn_instruction") < list(joined[1]).index("guide")
                again = await server.call_tool(
                    "join", {"name": "bob", "role": role, "takeover": True}
                )
                assert isinstance(again, tuple)
                assert again[1]["next_call"] == "await_assignment"
                assert again[1]["turn_instruction"] == joined[1]["turn_instruction"]
                assert list(again[1]).index("turn_instruction") < list(again[1]).index("guide")
                assert len(json.dumps(again[1]).encode()) < 40000
                with pytest.raises(ToolError, match="not found"):
                    await server.call_tool("get_role_guide", {"role": "denise"})
        finally:
            await client.close()


def test_guide_pages_bound_json_escaped_unicode() -> None:
    from worker_mcp.guide_pages import guide_page

    guide = '😀"\\\n' * 6000
    parts = []
    for page in range(1, 100):
        result = guide_page(guide, page)
        assert len(json.dumps({"result": result}).encode()) < 20000
        header, content = result.split("\n", 1)
        parts.append(content)
        if page == int(header.split("/")[1]):
            break
    assert "".join(parts) == guide
    with pytest.raises(ValueError, match="at least 1"):
        guide_page(guide, 0)
    with pytest.raises(ValueError, match="exceeds"):
        guide_page(guide, 100)


def _tool_git_run(cwd: Path, *args: str) -> str:
    return (
        subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
        )
        .stdout.decode("utf-8")
        .strip()
    )


def _tool_commit(cwd: Path, message: str) -> str:
    _tool_git_run(
        cwd,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-q",
        "-m",
        message,
    )
    return _tool_git_run(cwd, "rev-parse", "HEAD")


@pytest.mark.hub_settings(guides_dir=Path(__file__).resolve().parents[1] / "guides")
async def test_mcp_submit_result_refuses_unpushed_head(
    client: httpx.AsyncClient,
    hub_store: HubStore,
    tmp_path: Path,
) -> None:
    """#949: the MCP tool passes the dict payload through the client's git refusal."""

    from agent_hub.database import database
    from agent_hub_common import AgentProfile

    branch = "robomate/testhub/bob/949"
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-q", str(origin)],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _tool_git_run(workspace, "init", "-q", "-b", branch)
    _tool_git_run(workspace, "remote", "add", "origin", str(origin))
    (workspace / "work.txt").write_text("one\n", encoding="utf-8")
    _tool_git_run(workspace, "add", "work.txt")
    pushed = _tool_commit(workspace, "one")
    _tool_git_run(workspace, "push", "-q", "origin", branch)
    (workspace / "work.txt").write_text("two\n", encoding="utf-8")
    _tool_git_run(workspace, "add", "work.txt")
    unpushed = _tool_commit(workspace, "two")

    hub_store.hub_name = "testhub"
    workflow_id = hub_store.get_state()["workflow"]["id"]
    with database(hub_store.path) as connection:
        connection.execute(
            "UPDATE workflow SET goal = ? WHERE id = ?",
            ("Address issue `o/r#949`, merge it.", workflow_id),
        )
    configured = WorkerSettings(
        hub_url=BASE_URL,
        token=TOKEN,
        agent_name="bob",
        profile=AgentProfile(harness="claude-code"),
        cwd=workspace,
        default_wait_s=0.2,
        max_retries=2,
        backoff_factor_s=0.01,
    )
    worker = WorkerHubClient(configured, http_client=client)
    server = create_worker_mcp(worker)
    joined = await server.call_tool("join", {"name": "bob", "role": "worker"})
    assert isinstance(joined, tuple)
    task = hub_store.assign_task("bob", "implementer", "Fix #949", "Implement it")
    assignment = await server.call_tool("await_assignment", {"timeout_s": LIVENESS_S})
    assert isinstance(assignment, tuple)
    assert assignment[1]["task_id"] == task.id
    assert assignment[1]["branch"] == branch

    payload = {
        "outcome": "completed",
        "summary": "Done",
        "pr_url": "https://github.com/RoboNater/robomate/pull/949",
        "head_sha": unpushed,
        "commits": [pushed],
    }
    with pytest.raises(ToolError) as exc_info:
        await server.call_tool("submit_result", {"task_id": task.id, "result": payload})
    message = str(exc_info.value)
    assert "head_sha" in message
    assert branch in message
    assert "not the pushed head" in message
    stored = hub_store.get_task(task.id)
    assert stored is not None and stored.state is TaskState.WORKING

    _tool_git_run(workspace, "push", "-q", "origin", branch)
    result = await server.call_tool("submit_result", {"task_id": task.id, "result": payload})
    assert isinstance(result, tuple)
    assert result[1]["status"] == "completed"
