"""Compose worker, orchestrator and hub recovery at the delivery boundaries."""

import asyncio
import json
import multiprocessing
import socket
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from agent_hub import closeout_export, create_app
from agent_hub.database import database
from agent_hub.merge_gate import GateReport, PrState
from agent_hub.store import ConflictError, HubStore
from agent_hub_common import HubSettings, MetaKeys
from conftest import BASE_URL, TOKEN
from delivery_support import HEAD, MERGED, PR, DeliveredForge
from fastapi import FastAPI
from mcp.server.fastmcp.exceptions import ToolError
from test_closeout import call, report
from test_mock_alice import mock_alice
from timing import LIVENESS_S, FrozenClock
from worker_mcp.client import WorkerHubClient
from worker_mcp.config import WorkerSettings
from worker_mcp.orchestrator import OrchestratorBridge, create_orchestrator_mcp
from worker_mcp.tools import create_worker_mcp

GUIDES = Path(__file__).resolve().parents[1] / "guides"
MOVED = "3" * 40
ISSUE = "https://github.com/octo/sandbox/issues/8"
HUB_ID = "4" * 32

pytestmark = pytest.mark.hub_settings(guides_dir=GUIDES, max_wait_s=LIVENESS_S)


class Interrupted(RuntimeError):
    """Stop at a seam after its durable write."""


class ForgeJournal(DeliveredForge):
    def __init__(self) -> None:
        super().__init__(PrState.OPEN)
        self.head = HEAD
        self.calls: list[tuple[str, str]] = []

    async def check(self, pr_url: str, expected_head_sha: str, *, wait: bool = True) -> GateReport:
        assert pr_url == PR
        self.calls.append(("read", expected_head_sha))
        return replace(
            self.reading(pr_url, expected_head_sha),
            current_head_sha=self.head,
            head_matches=expected_head_sha == self.head,
        )

    def review(self, head: str, *, finding: bool = False) -> dict[str, Any]:
        self.calls.append(("review", head))
        assert self.state == PrState.OPEN and self.head == head
        return {
            "verdict": "approved",
            "summary": "Reviewed the current head",
            "pr_url": PR,
            "review_url": f"{PR}#issuecomment-{len(self.calls)}",
            "reviewed_head_sha": head,
            "nonblocking_findings": [{"id": "r2-1", "text": "Record follow-up"}] if finding else [],
        }

    def merge(self, head: str) -> None:
        self.calls.append(("merge", head))
        assert self.state == PrState.OPEN and self.head == head
        self.state = PrState.MERGED

    def file_issue(self, finding_id: str) -> str:
        self.calls.append(("file", finding_id))
        return ISSUE


class DropReceipt(httpx.ASGITransport):
    """Drop the first response after the hub finished the call."""

    receipt: bytes | None = None
    armed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        drop = False
        if self.armed and request.url.path == "/a2a":
            message = json.loads(await request.aread())["params"]["message"]
            drop = message["metadata"][MetaKeys.KIND] == "closeout_report"
            self.armed = not drop
        response = await super().handle_async_request(request)
        if drop:
            assert response.is_success
            self.receipt = await response.aread()
            await response.aclose()
            raise Interrupted("response committed before receipt")
        return response


@asynccontextmanager
async def alice_bridge(
    *, app: FastAPI | None = None, url: str = BASE_URL, takeover: bool = False
) -> AsyncIterator[Any]:
    async with httpx.AsyncClient(
        base_url=url,
        transport=httpx.ASGITransport(app=app) if app is not None else None,
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as http:
        bridge = OrchestratorBridge(http_client=http)
        server = create_orchestrator_mcp(bridge)
        try:
            await call(server, "join", name="alice", role="orchestrator", takeover=takeover)
            yield server
        finally:
            await bridge.close()


@asynccontextmanager
async def worker_bridge(
    name: str,
    *,
    app: FastAPI | None = None,
    url: str = BASE_URL,
    transport: httpx.AsyncBaseTransport | None = None,
    workspace: Path | None = None,
) -> AsyncIterator[tuple[WorkerHubClient, Any]]:
    if app is not None:
        transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(
            base_url=url, transport=transport, headers={"Authorization": f"Bearer {TOKEN}"}
        ) as http,
        WorkerHubClient(
            WorkerSettings(hub_url=url, token=TOKEN, agent_name=name, cwd=workspace), http
        ) as worker,
    ):
        yield worker, create_worker_mcp(worker)


async def receive(alice: Any, kind: str, ack: str | None = None) -> dict[str, Any]:
    """Consume available events explicitly, retaining the requested delivery."""
    while event := (await call(alice, "wait_for_event", timeout_s=0, ack=ack))["event"]:
        if event["kind"] == kind:
            return dict(event)
        ack = event["delivery_id"]
    pytest.fail(f"missing queued {kind} event")


async def assign(
    alice: Any, agent: str, role: str, source: dict[str, Any], **kwargs: Any
) -> dict[str, Any]:
    return await call(
        alice,
        "assign_task",
        agent=agent,
        role=role,
        title=role,
        instructions="Scripted work",
        event_id=source["id"],
        **kwargs,
    )


async def reconcile(
    alice: Any, forge: ForgeJournal, source: dict[str, Any], *, crash_at: str | None = None
) -> dict[str, Any]:
    async def invoke(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool == "assign_task":
            forge.calls.append(("assign", args["role"]))
        return await call(alice, tool, **args)

    result: dict[str, Any] = await mock_alice.reconcile_delivery(
        invoke, forge, source, implementer="bob", reviewer="charlie", crash_at=crash_at
    )
    return result


async def approve_original_head(
    alice: Any, bob: Any, charlie: Any, forge: ForgeJournal
) -> dict[str, Any]:
    await call(bob, "join", name="bob", role="implementer")
    checkin = await receive(alice, "agent_checked_in")
    implementation = await assign(alice, "bob", "implementer", checkin)
    assert (await call(bob, "await_assignment", timeout_s=0))["task_id"] == implementation["id"]
    await call(
        bob,
        "submit_result",
        task_id=implementation["id"],
        result={"outcome": "completed", "summary": "Implemented", "pr_url": PR, "head_sha": HEAD},
    )
    await call(charlie, "join", name="charlie", role="reviewer")
    completed = await receive(alice, "task_completed", checkin["delivery_id"])
    review = await assign(alice, "charlie", "reviewer", completed, pr_head_sha=HEAD)
    assert (await call(charlie, "await_assignment", timeout_s=0))["task_id"] == review["id"]
    await call(charlie, "submit_result", task_id=review["id"], result=forge.review(HEAD))
    return await receive(alice, "task_completed", completed["delivery_id"])


async def test_resume_through_rereview_closeout_and_queued_activation(
    app: FastAPI,
    settings: HubSettings,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forge = ForgeJournal()
    app.state.rpc.ops.gate = forge
    store: HubStore = app.state.store
    drop = DropReceipt(app=app)
    async with app.router.lifespan_context(app), AsyncExitStack() as bridges:
        first = await bridges.enter_async_context(alice_bridge(app=app))
        run = await call(first, "start_workflow", statement="First")
        run_id = run["run_id"]
        _, bob = await bridges.enter_async_context(worker_bridge("bob", transport=drop))
        _, charlie = await bridges.enter_async_context(worker_bridge("charlie", app=app))
        approved = await approve_original_head(first, bob, charlie, forge)
        with pytest.raises(mock_alice.AliceCrashError, match="crash at delivery"):
            await reconcile(first, forge, approved, crash_at="delivery")
        forge.head = MOVED

        second = await bridges.enter_async_context(alice_bridge(app=app, takeover=True))
        redelivered = await receive(second, "task_completed")
        assert redelivered["id"] == approved["id"]
        assert redelivered["delivery_id"] != approved["delivery_id"]
        assert redelivered["payload"]["result"] == approved["payload"]["result"]
        rereview = await reconcile(second, forge, redelivered)
        assert rereview["pr_head_sha"] == MOVED
        assert (await call(charlie, "await_assignment", timeout_s=0))["task_id"] == rereview["id"]
        await call(
            charlie,
            "submit_result",
            task_id=rereview["id"],
            result=forge.review(MOVED, finding=True),
        )
        source = await receive(second, "task_completed", redelivered["delivery_id"])
        forge.merge(MOVED)
        assert (await call(second, "get_state"))["workflow"]["status"] == "active"
        with pytest.raises(mock_alice.AliceCrashError, match="crash at delivery"):
            await reconcile(second, forge, source, crash_at="delivery")

        third = await bridges.enter_async_context(alice_bridge(app=app, takeover=True))
        merged_source = await receive(third, "task_completed")
        assert merged_source["id"] == source["id"]
        collection = await call(third, "request_closeout_reports", run_id=run_id)
        for worker, body in ((bob, report("Bob's original report")), (charlie, report("Reviewed"))):
            request = await call(worker, "await_assignment", timeout_s=0)
            assert request["closeout_requested"] and request["deadline"] == collection["deadline"]
            if worker is bob:
                drop.armed = True
                with pytest.raises(ToolError, match="response committed before receipt"):
                    await call(worker, "submit_closeout_report", run_id=run_id, report=body)
            else:
                await call(worker, "submit_closeout_report", run_id=run_id, report=body)

        closeout = await reconcile(third, forge, merged_source)
        assert closeout["role"] == "closeout"
        assignment = await call(bob, "await_assignment", timeout_s=0)
        assert assignment["task_id"] == closeout["id"]
        finding = assignment["closeout_context"]["pending_findings"][0]
        assert finding["id"] == "r2-1"
        followup_url = forge.file_issue(finding["id"])
        body = {
            "outcome": "completed",
            "summary": "Filed one follow-up",
            "items": [
                {
                    "source": finding["id"],
                    "summary": finding["summary"],
                    "action": "issue",
                    "url": followup_url,
                }
            ],
            "steps": [],
        }
        await call(bob, "submit_result", task_id=closeout["id"], result=body)

        completed = await receive(third, "task_completed", merged_source["delivery_id"])
        assert completed["payload"]["task_id"] == closeout["id"]
        fourth = await bridges.enter_async_context(alice_bridge(app=app, takeover=True))
        replay = await receive(fourth, "task_completed")
        assert replay["id"] == completed["id"]
        assert replay["delivery_id"] != completed["delivery_id"]
        assert replay["payload"] == completed["payload"]
        restored = await reconcile(fourth, forge, merged_source)
        assert restored["id"] == closeout["id"]
        assert restored["result"]["items"][0]["url"] == ISSUE
        _, resumed_bob = await bridges.enter_async_context(worker_bridge("bob", app=app))
        resumed = await call(resumed_bob, "join", name="bob", role="implementer", takeover=True)
        assert resumed["reattached_task"] is None
        assert await call(resumed_bob, "await_assignment", timeout_s=0) == {"timeout": True}
        retry = await call(
            resumed_bob,
            "submit_closeout_report",
            run_id=run_id,
            report=report("Bob's original report"),
        )
        assert drop.receipt is not None
        original_parts = json.loads(drop.receipt)["result"]["parts"]
        assert retry == json.loads("".join(part["text"] for part in original_parts))
        await call(fourth, "submit_closeout_report", run_id=run_id, report=report("Orchestrated"))
        successor = await call(fourth, "start_workflow", statement="Successor")
        assert successor["status"] == "queued"

        original_write = closeout_export.atomic_write

        def interrupt_export(path: Path, text: str) -> None:
            if path.name == "index.json":
                raise Interrupted("terminal export interrupted before its index")
            original_write(path, text)

        with monkeypatch.context() as patch:
            patch.setattr(closeout_export, "atomic_write", interrupt_export)
            await call(
                fourth, "set_workflow_status", status="done", summary="Closed", run_id=run_id
            )
        assert store.closeout_export_errors == {run_id: "Interrupted"}
        assert (await call(fourth, "get_state"))["run_id"] == successor["run_id"]
        assert (await call(resumed_bob, "await_assignment", timeout_s=0)) == {"timeout": True}

    restarted = create_app(settings)
    frozen_clock.install(restarted.state.store)
    async with (
        restarted.router.lifespan_context(restarted),
        alice_bridge(app=restarted, takeover=True) as alice,
    ):
        state = await call(alice, "get_state")
        assert state["run_id"] == successor["run_id"]
        assert state["queue"] == [] and state["tasks"] == []
        assert state["previous_run"]["run_id"] == run_id
        assert state["previous_run"]["status"] == "done"
        with pytest.raises(ToolError, match="another run"):
            await assign(alice, "bob", "implementer", merged_source)
        await call(alice, "set_workflow_status", status="done", summary="Retry", run_id=run_id)
        assert (await call(alice, "get_state"))["run_id"] == successor["run_id"]

    folder = settings.state_dir / "runs" / run_id
    index = json.loads((folder / "closeout" / "index.json").read_text(encoding="utf-8"))
    assert index["run_id"] == run_id
    assert [entry["author"] for entry in index["authors"]] == ["alice", "bob", "charlie"]
    bob_export = index["authors"][1]
    assert bob_export["report_id"] == retry["report_id"]
    assert "Bob's original report" in (folder / "closeout" / bob_export["filename"]).read_text(
        encoding="utf-8"
    )
    assert ISSUE in (folder / "report.md").read_text(encoding="utf-8")
    assert forge.calls == [
        ("review", HEAD),
        ("read", HEAD),
        ("assign", "reviewer"),
        ("review", MOVED),
        ("merge", MOVED),
        ("read", MOVED),
        ("assign", "closeout"),
        ("file", "r2-1"),
        ("read", MOVED),
        ("read", MOVED),
    ]
    with database(settings.database_path) as db:
        assert [row["role"] for row in db.execute("SELECT role FROM task ORDER BY rowid")] == [
            "implementer",
            "reviewer",
            "reviewer",
            "closeout",
        ]
        assert (
            db.execute("SELECT COUNT(*) FROM event WHERE kind = 'agent_released'").fetchone()[0]
            == 0
        )
        assert db.execute("SELECT COUNT(*) FROM agent_closeout_report").fetchone()[0] == 3


def serve_hub(listener: socket.socket, settings: HubSettings, clock: FrozenClock) -> None:
    """Run the real HTTP app in a separately killable, pytest-owned process."""
    app = create_app(settings, hub_info={"hub_id": HUB_ID})
    app.state.rpc.ops.gate = DeliveredForge()
    store: HubStore = app.state.store
    clock.install(store)
    # Assess persisted leases on startup with the same clock as before the outage.
    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def sweep_on_start(application: FastAPI) -> AsyncIterator[None]:
        async with lifespan(application):
            store.sweep(settings.lost_after_s)
            yield

    app.router.lifespan_context = sweep_on_start
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", ws="none"))
    # The parent keeps the same socket open across both children. Windows
    # cannot register that socket with the second child's IO completion port.
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(server.serve(sockets=[listener]))


@asynccontextmanager
async def http_hub(
    listener: socket.socket, settings: HubSettings, clock: FrozenClock
) -> AsyncIterator[None]:
    # Spawn supplies a direct process handle on Windows and Linux. Keep the
    # bound listener in the parent so restart uses the same address without a race.
    process = multiprocessing.get_context("spawn").Process(
        target=serve_hub, args=(listener, settings, clock)
    )
    process.start()
    try:
        async with httpx.AsyncClient(base_url=settings.public_url, timeout=LIVENESS_S) as client:
            response = await client.get("/healthz")
        assert response.json() == {"status": "ok", "hub_id": HUB_ID}
        yield
    finally:
        if process.is_alive():
            process.kill()
        await asyncio.to_thread(process.join, LIVENESS_S)
        assert not process.is_alive(), "pytest hub did not stop after kill"
        process.close()


async def test_killed_http_hub_recovers_held_closeout_and_worker_takeover(
    settings: HubSettings, frozen_clock: FrozenClock, tmp_path: Path
) -> None:
    workspace = tmp_path / "bob-workspace"
    workspace.mkdir()
    scratch = workspace / "notes.txt"
    forge = ForgeJournal()
    async with AsyncExitStack() as bridges:
        listener = bridges.enter_context(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        settings = replace(settings, public_url=url, port=port)
        old_client, old_bob = await bridges.enter_async_context(
            worker_bridge("bob", url=url, workspace=workspace)
        )
        _, charlie = await bridges.enter_async_context(worker_bridge("charlie", url=url))
        # On a failed assertion, close the listener before bridge teardown so
        # cleanup detects the stopped hub instead of connecting to its backlog.
        bridges.callback(listener.close)
        async with http_hub(listener, settings, frozen_clock), alice_bridge(url=url) as first:
            run = await call(first, "start_workflow", statement="Close out a merged PR")
            source = await approve_original_head(first, old_bob, charlie, forge)
            forge.merge(HEAD)
            closeout = await reconcile(first, forge, source)
            assignment = await call(old_bob, "await_assignment", timeout_s=0)
            assert assignment["task_id"] == closeout["id"]
            scratch.write_text("Uncommitted closeout notes\n", encoding="utf-8")
            # The worker's zero-time read leaves a durable question with its
            # original message ID and no live response stream.
            assert await call(
                old_bob,
                "ask_orchestrator",
                task_id=closeout["id"],
                question="File a follow-up?",
                timeout_s=0,
            ) == {"timeout": True}
            question = await receive(first, "worker_question", source["delivery_id"])
            old_context = old_client.context_id

        # Kill/restart is distinct from an in-process host pause. The controlled
        # outage stays inside the silence threshold on both of the hub's clocks.
        frozen_clock.advance(settings.lost_after_s / 2)
        async with (
            http_hub(listener, settings, frozen_clock),
            alice_bridge(url=url, takeover=True) as alice,
        ):
            assert await old_client.heartbeat()
            assert old_client.context_id == old_context
            still_held = await call(
                old_bob, "await_assignment", timeout_s=0, include_instructions=True
            )
            assert still_held["task_id"] == closeout["id"]
            assert still_held["closeout_context"] == assignment["closeout_context"]
            same_question = await receive(alice, "worker_question")
            assert same_question["id"] == question["id"]
            assert same_question["payload"] == question["payload"]
            await call(
                alice,
                "reply",
                task_id=closeout["id"],
                message_id=same_question["payload"]["message_id"],
                text="Record the disposition without filing.",
            )
            assert await call(
                old_bob,
                "ask_orchestrator",
                task_id=closeout["id"],
                question="File a follow-up?",
                timeout_s=LIVENESS_S,
            ) == {"reply": "Record the disposition without filing."}

            async with worker_bridge("bob", url=url, workspace=workspace) as (new_client, bob):
                joined = await call(bob, "join", name="bob", role="implementer", takeover=True)
                assert joined["reattached_task"]["task_id"] == closeout["id"]
                assert Path(joined["workspace_path"]) == workspace.resolve()
                assert new_client.worker_instance_id != old_client.worker_instance_id
                assert not await old_client.heartbeat()
                assert await new_client.heartbeat()
                assert scratch.read_text(encoding="utf-8") == "Uncommitted closeout notes\n"
                state = await call(alice, "get_state")
                owners = [a for a in state["agents"] if a["current_task_id"] == closeout["id"]]
                assert [a["worker_instance_id"] for a in owners] == [new_client.worker_instance_id]
                await call(
                    bob,
                    "submit_result",
                    task_id=closeout["id"],
                    result={
                        "outcome": "completed",
                        "summary": "Recorded the disposition",
                        "steps": [],
                        "items": [],
                    },
                )
                for _ in range(2):
                    await call(
                        alice,
                        "set_workflow_status",
                        status="done",
                        run_id=run["run_id"],
                        summary="Closed",
                    )
                assert await call(bob, "await_assignment", timeout_s=0) == {"release": True}
                assert await call(charlie, "await_assignment", timeout_s=0) == {"release": True}
            await bridges.aclose()

    assert forge.calls == [
        ("review", HEAD),
        ("merge", HEAD),
        ("read", HEAD),
        ("assign", "closeout"),
    ]
    with database(settings.database_path) as db:
        kinds = [row["kind"] for row in db.execute("SELECT kind FROM event")]
        assert kinds.count("worker_question") == 1
        assert kinds.count("agent_released") == 2
        assert kinds.count("task_completed") == 3
        assert "agent_lost" not in kinds and "lease_expired" not in kinds


async def test_ambiguous_merge_escalates_and_terminal_question_cannot_answer_successor(
    app: FastAPI, settings: HubSettings, frozen_clock: FrozenClock
) -> None:
    forge = ForgeJournal()
    store: HubStore = app.state.store
    async with (
        app.router.lifespan_context(app),
        alice_bridge(app=app) as alice,
        worker_bridge("bob", app=app) as (_, bob),
        worker_bridge("charlie", app=app) as (_, charlie),
    ):
        run = await call(alice, "start_workflow", statement="Ambiguous merge")
        source = await approve_original_head(alice, bob, charlie, forge)
        forge.head = MOVED
        forge.merge(MOVED)
        async with alice_bridge(app=app, takeover=True) as recovered:
            question = await reconcile(recovered, forge, source)
            qid = question["question_id"]
            assert (await call(recovered, "get_state"))["workflow"]["status"] == "escalated"
            pending = store.open_operator_questions()
            assert [item["question_id"] for item in pending] == [qid]
            assert all(value in pending[0]["question"] for value in (HEAD, MOVED, MERGED))
            successor = await call(recovered, "start_workflow", statement="Separate next run")
            store.abandon(run["run_id"], "Stop the ambiguous run")

    restarted = create_app(settings)
    new_store: HubStore = restarted.state.store
    frozen_clock.install(new_store)
    async with (
        restarted.router.lifespan_context(restarted),
        alice_bridge(app=restarted, takeover=True) as alice,
    ):
        activated = await call(alice, "start_workflow")
        assert activated["run_id"] == successor["run_id"]
        with pytest.raises(ConflictError, match="non-live run"):
            new_store.answer_operator_question(qid, "Proceed")
        assert new_store.open_operator_questions() == []
        previous = new_store.operator_answer(qid)
        assert previous["terminal"] and previous["status"] == "unanswered"
        assert previous["answer"] is None and previous["run_id"] == run["run_id"]
        with pytest.raises(ToolError, match="another run"):
            await assign(alice, "bob", "closeout", source)
        assert (await call(alice, "get_state"))["tasks"] == []
        events = (await call(alice, "wait_for_event", timeout_s=0))["event"]
        while events is not None:
            assert events["kind"] != "user_answered"
            events = (await call(alice, "wait_for_event", timeout_s=0, ack=events["delivery_id"]))[
                "event"
            ]
    assert forge.calls == [("review", HEAD), ("merge", MOVED), ("read", HEAD)]
