"""OrchestratorOps: one implementation behind the stdio tools and `/rpc`."""

import inspect
import json
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import httpx
import pytest
from agent_hub.mcp import create_mcp
from agent_hub.merge_gate import Check, CiStatus, GateReport, Mergeable, MergeGate, PrState
from agent_hub.orchestrator import CALLER, Caller, OrchestratorOps
from agent_hub.store import MAX_CHECK_NAME_CHARS, HubStore
from agent_hub_common import (
    MAX_MESSAGE_PART_BYTES,
    AgentProfile,
    EventKind,
    TaskState,
)
from agent_hub_common.orchestrator_tools import OPERATIONS, OrchestratorTools
from conftest import SESSION, rpc
from delivery_support import finish_run
from fastapi import FastAPI
from mcp import ClientSession
from mcp.shared.memory import create_connected_server_and_client_session

FIXTURE = Path(__file__).parent / "fixtures" / "orchestrator-tools.json"
PR = "https://github.com/octo/sandbox/pull/7"
HEAD = "0123456789abcdef0123456789abcdef01234567"
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


async def test_recording_caps_check_names_without_changing_response(store: HubStore) -> None:
    name = "x" * (MAX_CHECK_NAME_CHARS + 100)

    class LongNameGate(StubGate):
        async def check(
            self, pr_url: str, expected_head_sha: str, *, wait: bool = True
        ) -> GateReport:
            report = await super().check(pr_url, expected_head_sha)
            return replace(report, checks=[Check(name, "pass", "https://example.com")])

    result = await OrchestratorOps(store, LongNameGate()).check_merge_gate(PR, HEAD)
    assert result["checks"][0]["name"] == name
    with sqlite3.connect(store.path) as connection:
        [checks] = connection.execute("SELECT checks_json FROM gate_reading").fetchone()
    assert json.loads(checks) == [{"name": name[:MAX_CHECK_NAME_CHARS], "bucket": "pass"}]


@pytest.mark.parametrize(
    ("error", "code"), [(ValueError("bad URL"), -32602), (RuntimeError("unexpected"), -32603)]
)
async def test_other_gate_errors_are_recorded(
    store: HubStore,
    error: Exception,
    code: int,
) -> None:
    class BrokenGate(StubGate):
        async def check(
            self, pr_url: str, expected_head_sha: str, *, wait: bool = True
        ) -> GateReport:
            raise error

    with pytest.raises(type(error)) as raised:
        await OrchestratorOps(store, BrokenGate()).check_merge_gate(PR, HEAD)
    assert raised.value is error
    with sqlite3.connect(store.path) as connection:
        [recorded] = connection.execute("SELECT error_code FROM gate_reading").fetchone()
    assert recorded == code


class StubGate:
    """A merge gate that answers without `gh`, identically on every call."""

    async def check(self, pr_url: str, expected_head_sha: str, *, wait: bool = True) -> GateReport:
        return GateReport(
            pr_url=pr_url,
            pr_state=PrState.OPEN,
            expected_head_sha=expected_head_sha,
            current_head_sha=expected_head_sha,
            head_matches=True,
            ci=CiStatus.PASS,
            checks=[],
            base_ref="main",
            base_sha=HEAD,
            main_sha=HEAD,
            base_behind_main=False,
            mergeable=Mergeable.CLEAN,
            merge_state_status="CLEAN",
        )


async def test_the_tool_list_is_unchanged_by_the_move(tmp_path: Path) -> None:
    # Tool schemas are part of Alice's token budget (§11): the move to
    # OrchestratorOps must not change a byte of what tools/list serves.
    tools = await create_mcp(HubStore(tmp_path / "hub.db")).list_tools()

    served = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]

    assert served == json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("cls", [OrchestratorTools, OrchestratorOps])
def test_operations_are_exactly_the_public_methods(cls: type) -> None:
    public = {
        name
        for name, member in inspect.getmembers(cls, inspect.iscoroutinefunction)
        if not name.startswith("_")
    }

    assert public == set(OPERATIONS)
    assert len(OPERATIONS) == 16


def test_the_hub_implements_every_shared_tool() -> None:
    # #47: the signatures and descriptions live in agent_hub_common, and the
    # hub overrides each one rather than inheriting its NotImplementedError.
    for name in OPERATIONS:
        method = OrchestratorOps.__dict__[name]
        tool = getattr(OrchestratorTools, name)
        assert inspect.signature(method) == inspect.signature(tool)
        assert method.__doc__ == tool.__doc__


def test_a_drifted_signature_is_refused_at_class_creation() -> None:
    with pytest.raises(TypeError, match=r"Drifted.reply does not match its tool signature"):

        class Drifted(OrchestratorTools):
            # The drift under test is the very override mypy rejects.
            async def reply(self, task_id: str, text: str) -> dict[str, bool]:  # type: ignore[override]
                return {"ok": True}


# -- parity: the same operation over stdio MCP and over /rpc -----------------


def checked_in(store: HubStore, name: str) -> int:
    """Register a worker and lease its check-in event; return the event id."""

    store.register_worker(name, AgentProfile(capabilities=("python",)))
    event = store.lease_next_event()
    assert event is not None
    return event.id


async def working_task(store: HubStore, name: str) -> str:
    event_id = checked_in(store, name)
    agent = store.agent_by_name(name)
    assert agent is not None
    task = store.assign_task(
        name, "implementer", "Fix", "Do it", 30, None, source_event_id=event_id
    )
    assert await store.await_assignment(agent.context_id, 0) is not None
    return task.id


async def get_state(store: HubStore) -> dict[str, Any]:
    await working_task(store, "bob")
    return {}


async def request_closeout_reports(store: HubStore) -> dict[str, Any]:
    checked_in(store, "bob")
    return {"run_id": store.get_state()["workflow"]["run_id"]}


async def submit_closeout_report(store: HubStore) -> dict[str, Any]:
    run_id = store.get_state()["workflow"]["run_id"]
    store.request_closeout_reports(run_id, "alice", SESSION)
    return {
        "run_id": run_id,
        "report": {
            "summary": "Orchestrated.",
            "outstanding_items": [],
            "lessons": [],
            "claims": [],
        },
    }


async def get_closeout_reports(store: HubStore) -> dict[str, Any]:
    args = await submit_closeout_report(store)
    store.submit_closeout_report(args["run_id"], "alice", SESSION, "orchestrator", args["report"])
    return {"run_id": args["run_id"]}


async def get_statement(store: HubStore) -> dict[str, Any]:
    sha = store.get_state()["workflow"]["statement_sha256"]
    assert isinstance(sha, str)
    return {"sha256": sha}


async def get_statement_unknown(store: HubStore) -> dict[str, Any]:
    return {"sha256": "0" * 64}


async def start_workflow(store: HubStore) -> dict[str, Any]:
    return {"statement": "Second run from chat"}


async def start_workflow_empty(store: HubStore) -> dict[str, Any]:
    return {"statement": "   "}


async def wait_for_event(store: HubStore) -> dict[str, Any]:
    store.register_worker("bob", AgentProfile())
    return {"timeout_s": 0}


async def wait_for_event_ack(store: HubStore) -> dict[str, Any]:
    store.register_worker("bob", AgentProfile())
    event = store.lease_next_event()
    assert event is not None
    return {"timeout_s": 0, "ack": event.delivery_id}


async def assign_task(store: HubStore) -> dict[str, Any]:
    event_id = checked_in(store, "bob")
    return {
        "agent": "bob",
        "role": "reviewer",
        "title": "Review",
        "instructions": "Read it",
        "event_id": event_id,
        "lease_min": 15,
        "pr_head_sha": HEAD,
    }


async def assign_task_unknown_agent(store: HubStore) -> dict[str, Any]:
    return {**await assign_task(store), "agent": "nobody"}


async def assign_task_too_large(store: HubStore) -> dict[str, Any]:
    args = await assign_task(store)
    return {**args, "instructions": "x" * MAX_MESSAGE_PART_BYTES}


async def assign_task_missing_pr_head_sha(store: HubStore) -> dict[str, Any]:
    args = await assign_task(store)
    args.pop("pr_head_sha")
    return args


async def check_merge_gate(store: HubStore) -> dict[str, Any]:
    return {"pr_url": PR, "expected_head_sha": HEAD}


async def reply(store: HubStore) -> dict[str, Any]:
    task_id = await working_task(store, "bob")
    message_id = store.open_question(task_id, "bob", "Which?", "q1")
    return {"task_id": task_id, "text": "This one", "message_id": message_id}


async def reply_unknown_task(store: HubStore) -> dict[str, Any]:
    return {"task_id": "missing", "text": "hi", "message_id": 1}


async def set_task_state(store: HubStore) -> dict[str, Any]:
    return {"task_id": await working_task(store, "bob"), "state": "canceled", "note": "Stop"}


async def set_task_state_terminal(store: HubStore) -> dict[str, Any]:
    args = await set_task_state(store)
    store.set_task_state(args["task_id"], TaskState.FAILED, "Earlier")
    return args


async def release_agent(store: HubStore) -> dict[str, Any]:
    checked_in(store, "bob")
    return {"agent": "bob"}


async def release_agent_unknown(store: HubStore) -> dict[str, Any]:
    return {"agent": "nobody"}


async def set_workflow_status(store: HubStore) -> dict[str, Any]:
    return {"status": "paused", "summary": "Waiting on the operator"}


async def log_decision(store: HubStore) -> dict[str, Any]:
    return {"summary": "Decision", "rationale": "Because", "key": "k1"}


async def ask_user(store: HubStore) -> dict[str, Any]:
    return {"question": "Merge or wait?", "options": ["merge", "wait"]}


async def ask_user_too_large(store: HubStore) -> dict[str, Any]:
    return {"question": "x" * MAX_MESSAGE_PART_BYTES}


async def withdraw_question(store: HubStore) -> dict[str, Any]:
    checked_in(store, "bob")
    task = store.assign_task("bob", "implementer", "Fix", "Do it")
    # Match the caller used by both parity transports.
    question_id = store.ask_user(
        "Wait?", None, actor="alice", session=SESSION, waiting_on_task_id=task.id
    )
    store.submit_result(task.id, "bob", TaskState.COMPLETED, "Done")
    with sqlite3.connect(store.path) as connection:
        event_id = connection.execute("SELECT MAX(id) FROM event").fetchone()[0]
    return {"question_id": question_id, "reason": "Task done", "event_id": event_id}


Prepare = Callable[[HubStore], Any]
OK, FAILS = False, True
# (operation, prepare, whether it fails): every operation succeeds at least
# once, and the failures check that /rpc carries the store's error text.
CASES: list[tuple[str, Prepare, bool]] = [
    ("get_state", get_state, OK),
    ("request_closeout_reports", request_closeout_reports, OK),
    ("submit_closeout_report", submit_closeout_report, OK),
    ("get_closeout_reports", get_closeout_reports, OK),
    ("get_statement", get_statement, OK),
    ("get_statement", get_statement_unknown, FAILS),
    ("start_workflow", start_workflow, OK),
    ("start_workflow", start_workflow_empty, FAILS),
    ("wait_for_event", wait_for_event, OK),
    ("wait_for_event", wait_for_event_ack, OK),
    ("assign_task", assign_task, OK),
    ("assign_task", assign_task_unknown_agent, FAILS),
    ("assign_task", assign_task_too_large, FAILS),
    ("assign_task", assign_task_missing_pr_head_sha, FAILS),
    ("check_merge_gate", check_merge_gate, OK),
    ("reply", reply, OK),
    ("reply", reply_unknown_task, FAILS),
    ("set_task_state", set_task_state, OK),
    ("set_task_state", set_task_state_terminal, FAILS),
    ("release_agent", release_agent, OK),
    ("release_agent", release_agent_unknown, FAILS),
    ("set_workflow_status", set_workflow_status, OK),
    ("log_decision", log_decision, OK),
    ("ask_user", ask_user, OK),
    ("ask_user", ask_user_too_large, FAILS),
    ("withdraw_question", withdraw_question, OK),
]


def test_the_parity_cases_cover_every_operation() -> None:
    assert {name for name, _, fails in CASES if not fails} == set(OPERATIONS)


@pytest.fixture
def deterministic(hub_store: HubStore, monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Fix the store's clock and ids; the returned callable restarts the ids."""

    counter = count(1)

    def restart() -> None:
        nonlocal counter
        counter = count(1)

    monkeypatch.setattr("agent_hub.store.uuid4", lambda: UUID(int=next(counter)))
    monkeypatch.setattr("agent_hub.closeout.uuid4", lambda: UUID(int=next(counter)))
    hub_store.clock = lambda: NOW
    return restart


@asynccontextmanager
async def alice_mcp(app: FastAPI, hub_store: HubStore) -> AsyncIterator[ClientSession]:
    """The in-process stdio tools, over the app's own store and gate.

    Not a fixture: the session's task group must exit in the task it entered.
    """

    gate = cast(MergeGate, StubGate())
    cast(OrchestratorOps, app.state.orchestrator).gate = gate
    server = create_mcp(hub_store, gate=gate)
    token = CALLER.set(Caller("alice", SESSION))
    try:
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            yield session
    finally:
        CALLER.reset(token)


def snapshot(path: Path) -> sqlite3.Connection:
    copy = sqlite3.connect(":memory:")
    with closing(sqlite3.connect(path)) as source:
        source.backup(copy)
    return copy


def restore(copy: sqlite3.Connection, path: Path) -> None:
    with closing(sqlite3.connect(path)) as target:
        copy.backup(target)


@pytest.mark.parametrize(
    ("operation", "prepare", "fails"), CASES, ids=[prepare.__name__ for _, prepare, _ in CASES]
)
async def test_rpc_and_mcp_return_the_same_result(
    operation: str,
    prepare: Prepare,
    fails: bool,
    app: FastAPI,
    hub_store: HubStore,
    client: httpx.AsyncClient,
    deterministic: Callable[[], None],
) -> None:
    # Both transports run the operation from the same database state with the
    # same clock and ids, so any difference is the transport's.
    args = await prepare(hub_store)

    with closing(snapshot(hub_store.path)) as before:
        deterministic()
        async with alice_mcp(app, hub_store) as session:
            over_mcp = await session.call_tool(operation, args)
        restore(before, hub_store.path)
    deterministic()
    over_rpc = (await client.post("/rpc", json=rpc(operation, args))).json()

    assert over_mcp.isError is fails
    if fails:
        text = over_mcp.content[0].text  # type: ignore[union-attr]
        assert text == f"Error executing tool {operation}: {over_rpc['error']['message']}"
    else:
        assert over_rpc["result"] == over_mcp.structuredContent


@pytest.mark.parametrize(
    "instructions",
    [
        "Review it. This change is material to native Windows.",
        "Review it. Do not wait for required CI.",
        "Review it. Wait for CI before approving.",
        "Review it. Materiality as before (subprocess/job/pgid).",
        "Review it. This change is immaterial to native Windows.",
        "Review it. Treat this as material to Windows.",
        "Review it. Do not wait for Windows CI.",
        "Review it. This change is normally material to native Windows.",
        "Review it. This change is non-material to native Windows.",
    ],
)
async def test_assign_task_warns_when_review_instructions_steer_the_review(
    store: HubStore, instructions: str
) -> None:
    """#900: a review assignment stating materiality or a CI wait is flagged to Alice."""

    event_id = checked_in(store, "bob")
    ops = OrchestratorOps(store, StubGate(), caller=Caller("alice", SESSION))

    result = await ops.assign_task(
        "bob",
        "reviewer",
        "REVIEW for t1 @ 0123456",
        instructions,
        event_id,
        pr_head_sha=HEAD,
    )

    assert "warning" in result, result
    assert "reviewer's judgement from the diff" in result["warning"]
    assert "(#900)" in result["warning"]


@pytest.mark.parametrize(
    ("role", "instructions"),
    [
        ("reviewer", "Review the assigned diff and post the assessment."),
        (
            "reviewer",
            "Judge materiality from the diff and name the CI-evidence method you used.",
        ),
        (
            "reviewer",
            "State your materiality judgement and its reasoning in the review comment.",
        ),
        (
            "reviewer",
            "Decide whether the change is material to a platform the project supports.",
        ),
        ("implementer", "This change is material to native Windows; do not wait for required CI."),
    ],
)
async def test_assign_task_does_not_warn_without_review_steering(
    store: HubStore, role: str, instructions: str
) -> None:
    event_id = checked_in(store, "bob")
    ops = OrchestratorOps(store, StubGate(), caller=Caller("alice", SESSION))

    result = await ops.assign_task(
        "bob",
        role,
        "Task",
        instructions,
        event_id,
        pr_head_sha=HEAD if role == "reviewer" else None,
    )

    assert "warning" not in result


@pytest.mark.parametrize(
    "instructions",
    [
        "Address r1-1. Wait for CI before submitting.",
        "Address r1-1. Wait for the Windows CI job to finish, then submit.",
        "Address r1-1. Wait for the required checks to finish.",
        "Fix it and confirm CI results at the new head before submitting.",
        "Verify the Windows changed-test step at the next head.",
        "Provide Windows changed-test evidence with your result.",
        "Return CI evidence at the next head.",
        "Fix the failure, then wait for Windows CI",
        "Wait for Windows CI after the failure clears, then submit.",
        "Do not change unrelated files, then wait for Windows CI.",
        "Ask the reviewer, then confirm CI at the next head.",
        "Check the failed step, then wait for Windows CI.",
        "Check the failed test log, fix the cause, push and wait for CI.",
        "Do not check other files, then wait for Windows CI.",
        "Confirm the failed windows CI step passes at the new head.",
        "Fix the cause and verify the failing windows job is green.",
        "Push the fix and confirm the previously failed CI check is green.",
        "Include CI evidence in your result.",
        "Include the Windows CI evidence with your submission.",
        "Submit with CI evidence.",
        "Check the failed windows CI step passes at the new head.",
        "Check the previously failed CI step is green.",
        "Attach CI evidence to your result.",
        "Confirm the failed windows CI step and fix the cause.",
        "The build is not failing, and wait for Windows CI.",
        "This is not urgent, wait for Windows CI.",
        "Do not change unrelated files, then check and wait for CI.",
        "Do not change unrelated files, then fix and wait for CI.",
        "The reviewer requested changes, address them and wait for CI.",
        "The reviewer found a bug, fix it and confirm CI at the next head.",
        "The test is not flaky, so fix it and wait for CI.",
        "Do not change unrelated files, fix the cause and wait for CI.",
        "Check that the previously failing test now passes in windows CI.",
        "Check that the failed windows job is green in CI.",
        "The reviewer is done, now wait for Windows CI.",
        "The reviewer is waiting, verify the windows job.",
        "The reviewer charlie confirm CI evidence.",
        "The reviewer and waits for Windows CI.",
        "The reviewer waiting confirms CI evidence.",
        "Submit with the CI evidence.",
        "Do not edit guides, make sure to wait for CI.",
        "Do not edit, make sure to wait for CI.",
        "Don't forget to wait for CI.",
        "Do not fail to wait for CI.",
        "Do not edit guides and make sure to wait for CI.",
        "Do not submit without confirming CI.",
        "Do not submit before waiting for CI.",
        "Do not wait for the reviewer, confirm CI yourself.",
        "Do not wait, confirm CI at the next head.",
        "Submit with Windows changed-test CI evidence.",
        "Submit with passing CI evidence.",
        "Submit with your result and CI evidence.",
        "Check the failed windows CI step and confirm when it passes.",
        "The build is not failing, waiting for CI is bad.",
        "Do not rebase and remember to wait for CI.",
        "This is not urgent but remember to wait for CI.",
        "The fix is not done so remember to confirm CI.",
        "Do not submit until confirming CI.",
        "Do not submit prior to confirming CI.",
        "Do not neglect to confirm CI.",
        "Do not wait for CI on the old head, confirm CI at the new head.",
    ],
)
async def test_assign_task_warns_when_implementer_instructions_steer_toward_ci(
    store: HubStore, instructions: str
) -> None:
    """#1041: an implementer assignment steering toward CI is flagged to Alice."""

    event_id = checked_in(store, "bob")
    ops = OrchestratorOps(store, StubGate(), caller=Caller("alice", SESSION))

    result = await ops.assign_task(
        "bob",
        "implementer",
        "ADDRESS for t1",
        instructions,
        event_id,
    )

    assert "warning" in result, result
    assert "submit with CI pending" in result["warning"]
    assert "reviewer confirm it" in result["warning"]
    assert "(#1041)" in result["warning"]


@pytest.mark.parametrize(
    "instructions",
    [
        "Submit with CI pending; the reviewer confirms CI evidence.",
        (
            "Do not wait for forge CI before submitting. Submit as soon as your "
            "validation passes and say whether CI was pending, passed, or had "
            "already failed at submission."
        ),
        (
            "Address r1-1 and push a fix. The reviewer will confirm the changed-test "
            "step in CI at the new head."
        ),
        "Fix the findings, confirm the change-request head SHA from the forge, and submit.",
        "Check the failed windows CI step and fix the cause.",
        "CI failure evidence: run 123, job windows, test_x failed.",
        "CI evidence: run 123, job windows, test_x finished.",
        "You don't need to wait for CI.",
        "You do not have to wait for CI.",
        "Do not poll or wait for CI.",
        "Do not submit and wait for CI.",
        "Do not block waiting for CI.",
        "Do not wait for CI, or confirm CI results.",
        "Do not ever wait for CI.",
        "I said not to wait for CI.",
        "Check the CI failure in test_x and fix it.",
        "The reviewer independently confirms CI evidence.",
        "The reviewer then confirms CI.",
        "Reviewer charlie confirms CI evidence.",
        "The reviewer, not you, confirms CI evidence.",
        "Never wait for CI.",
        "Don't wait for CI.",
        "There is no need to wait for CI.",
        "You do not need to ever wait for CI.",
        "You do not really need to wait for CI.",
        "Tell the reviewer to confirm CI at the next head.",
        "The project's reviewer confirms CI evidence.",
        "Also, the reviewer confirms CI evidence.",
        "Submit with CI pending.",
        "Do not confirm CI results at the next head.",
        "The reviewer then waits for CI.",
        "Check the failed windows CI step, fix the cause, and submit when the local suite passes.",
        "Check the failed CI job log, fix the cause and push once the targeted tests pass.",
        "Let the reviewer confirm CI evidence.",
        "Push the fix and the reviewer will confirm CI.",
        "Do not spend time waiting for CI.",
        "Do not waste time waiting for CI.",
        "You are not required to wait for CI.",
        "You are not expected to confirm CI.",
        "Do not try to confirm CI results.",
        "Submit with CI pending and let the reviewer confirm CI evidence.",
        "Submit with CI pending, the reviewer confirms CI evidence.",
        "Check the failed windows CI step and push once the local tests pass.",
        "Check the failed windows CI step and push when the local tests pass.",
        "Do not stop to wait for CI.",
        "Do not hold the submission to wait for CI.",
        "Do not sit idle waiting for CI.",
        "Do not wait for CI, confirm CI results, or return CI evidence.",
        "The reviewer will independently confirm CI evidence.",
        "You are not ready to wait for CI.",
        "Do not need to wait for CI, confirm CI results.",
        "Submit with CI pending, CI evidence attached.",
    ],
)
async def test_assign_task_does_not_warn_without_implementer_steering(
    store: HubStore, instructions: str
) -> None:
    """#1041/#1168: negated, reviewer and failed-check diagnosis wording is warning-free."""

    event_id = checked_in(store, "bob")
    ops = OrchestratorOps(store, StubGate(), caller=Caller("alice", SESSION))

    result = await ops.assign_task(
        "bob",
        "implementer",
        "ADDRESS for t1",
        instructions,
        event_id,
    )

    assert "warning" not in result


NEUTRAL_REVIEW_WORDING = "Judge materiality from the diff and name the CI-evidence method you used."


async def test_neutral_review_wording_has_no_warning_over_mcp_and_rpc(
    app: FastAPI, hub_store: HubStore, client: httpx.AsyncClient
) -> None:
    """#900 r1-1: the guide's own neutral sentence stays warning-free on both transports."""

    args = {
        "agent": "bob",
        "role": "reviewer",
        "title": "REVIEW for t1 @ 0123456",
        "instructions": NEUTRAL_REVIEW_WORDING,
        "event_id": checked_in(hub_store, "bob"),
        "lease_min": 30,
        "pr_head_sha": HEAD,
    }
    with closing(snapshot(hub_store.path)) as before:
        async with alice_mcp(app, hub_store) as session:
            over_mcp = await session.call_tool("assign_task", args)
        restore(before, hub_store.path)
    over_rpc = (await client.post("/rpc", json=rpc("assign_task", args))).json()

    assert over_mcp.isError is False
    assert over_mcp.structuredContent is not None
    assert "warning" not in over_mcp.structuredContent
    assert "result" in over_rpc
    assert "warning" not in over_rpc["result"]


NEUTRAL_IMPLEMENTER_WORDING = "Submit with CI pending; the reviewer confirms CI evidence."


async def test_neutral_implementer_wording_has_no_warning_over_mcp_and_rpc(
    app: FastAPI, hub_store: HubStore, client: httpx.AsyncClient
) -> None:
    """#1041: the guide's own neutral implementer sentence stays warning-free."""

    args = {
        "agent": "bob",
        "role": "implementer",
        "title": "ADDRESS for t1",
        "instructions": NEUTRAL_IMPLEMENTER_WORDING,
        "event_id": checked_in(hub_store, "bob"),
        "lease_min": 30,
    }
    with closing(snapshot(hub_store.path)) as before:
        async with alice_mcp(app, hub_store) as session:
            over_mcp = await session.call_tool("assign_task", args)
        restore(before, hub_store.path)
    over_rpc = (await client.post("/rpc", json=rpc("assign_task", args))).json()

    assert over_mcp.isError is False
    assert over_mcp.structuredContent is not None
    assert "warning" not in over_mcp.structuredContent
    assert "result" in over_rpc
    assert "warning" not in over_rpc["result"]


async def test_log_decision_warns_on_unkeyed_event_prefix(
    store: HubStore, caplog: pytest.LogCaptureFixture
) -> None:
    """#446: an unkeyed `event:`-prefixed summary warns; a keyed call does not."""

    ops = OrchestratorOps(store, StubGate(), caller=Caller("alice", SESSION))
    with caplog.at_level("WARNING", logger="agent_hub.orchestrator"):
        result = await ops.log_decision("event:1:assign", "Because")
    assert result["id"] >= 1
    assert "no key was passed" in caplog.text

    caplog.clear()
    with caplog.at_level("WARNING", logger="agent_hub.orchestrator"):
        keyed = await ops.log_decision("event:1:assign", "Because", key="event:1:assign")
    assert keyed["id"] >= 1
    assert "no key was passed" not in caplog.text

    caplog.clear()
    with caplog.at_level("WARNING", logger="agent_hub.orchestrator"):
        await ops.log_decision("Plan", "Because")
    assert "no key was passed" not in caplog.text


def test_done_preserves_and_excludes_an_unacknowledged_delivery(store: HubStore) -> None:
    """#453 keeps the historical delivery while preserving #610's no-redelivery rule."""
    while (event := store.lease_next_event()) is not None:
        store.ack_event(event.delivery_id)
    workflow_id = store.get_state()["workflow"]["id"]
    queued = store.append_event(
        EventKind.TASK_PROGRESS, {"agent": "bob", "task_id": "t1"}, workflow_id
    )
    leased = store.lease_next_event()
    assert leased is not None and leased.id == queued.id
    assert leased.delivery_id is not None
    assert [entry["id"] for entry in store.get_state()["unacked_delivered"]] == [queued.id]

    finish_run(store, "Done", actor="alice", session=None)

    assert store.get_state()["unacked_delivered"] == []
    assert store.lease_next_event() is None
    with sqlite3.connect(store.path) as connection:
        state = connection.execute(
            "SELECT state, acked_at FROM event WHERE id = ?", (queued.id,)
        ).fetchone()
    assert state == ("delivered", None)
