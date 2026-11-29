"""Operator abandonment, terminal isolation and queue handoff."""

import asyncio
import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from typing import Any
from uuid import uuid4

import httpx
import pytest
from agent_hub import create_app
from agent_hub.database import database
from agent_hub.merge_gate import PrState
from agent_hub.rpc import CONFLICT, INVALID_PARAMS, OPERATOR_REQUIRED
from agent_hub.signals import EVENT_KEY, context_key, task_key
from agent_hub.store import ConflictError, HubStore, Released, TaskRecord
from agent_hub_common import EventKind, HubSettings, ResolvedConfig, TaskState, WorkflowStatus
from conftest import SESSION
from delivery_support import HEAD, MERGED, PR, DeliveredForge, finish_run, seed_delivery
from fastapi import FastAPI
from test_rpc import OPERATOR, OPERATOR_TOKEN, bare_call, call, error_of
from test_worktrees import _git, make_manager, make_repo
from timing import LIVENESS_S, FrozenClock, wait_until

REPORT: dict[str, Any] = {
    "summary": "Collected",
    "outstanding_items": [],
    "lessons": [],
    "claims": [],
}
GUIDES = Path(__file__).resolve().parents[1] / "guides"


def run_files(store: HubStore, run_id: str) -> Path:
    return store.path.parent / "runs" / run_id


def only_event(store: HubStore, kind: EventKind) -> Any:
    with database(store.path) as connection:
        rows = connection.execute("SELECT * FROM event WHERE kind = ?", (kind,)).fetchall()
    assert len(rows) == 1
    return rows[0]


def forget_deliveries(store: HubStore) -> None:
    while event := store.next_event():
        assert store.ack_event(event.delivery_id)


def restart(store: HubStore, clock: FrozenClock) -> HubStore:
    result = replace(store)
    clock.install(result)
    return result


@pytest.mark.parametrize(
    "status,reason",
    [("active", None), ("paused", "Maintenance"), ("escalated", "Escalation superseded")],
)
def test_abandon_preserves_questions_and_completed_work(
    store: HubStore, frozen_clock: FrozenClock, status: str, reason: str | None
) -> None:
    state = store.get_state()
    run_id, workflow_id = state["run_id"], state["workflow"]["id"]
    store.register_worker("bob")
    store.register_worker("charlie")
    done = store.assign_task("bob", "implementer", "Finish a task", "")
    saved = store.submit_result(done.id, "bob", TaskState.COMPLETED, "Completed before abandon")
    open_task = store.assign_task("charlie", "reviewer", "Review", "", pr_head_sha=HEAD)
    store.open_question(open_task.id, "charlie", "Worker waiting", "context")
    question = store.ask_user("Operator waiting", None, actor="alice", session=None)
    if status != "escalated":
        store.answer_operator_question(question, "Recorded answer")
        store.set_workflow_status(
            WorkflowStatus(status), "Change status", actor="alice", session=None
        )
    before = store.operator_answer(question)
    assert store.get_state()["workflow"]["status"] == status

    result = store.abandon(run_id, reason)
    assert result["abandoned_by"] == "operator"
    assert result["abandoned_at"] == frozen_clock().isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )
    assert result["workflow_id"] == workflow_id
    assert store.get_state()["workflow"]["status"] == "abandoned"
    assert store.get_task(done.id) == saved
    canceled = store.get_task(open_task.id)
    assert (
        canceled is not None
        and canceled.state == TaskState.CANCELED
        and canceled.lease_expires is None
    )
    assert "operator abandoned" in (canceled.result or {})["summary"]
    assert all(agent.current_task_id is None for agent in store.agents())
    cancel_event = only_event(store, EventKind.TASK_CANCELED)
    assert cancel_event["state"] == "recorded" and cancel_event["workflow_id"] == workflow_id

    assert store.open_operator_questions() == []
    assert store.status_summary()["operator_questions"] == 0
    after = store.operator_answer(question)
    assert after == before | {"workflow_status": "abandoned", "terminal": True}
    with pytest.raises(ConflictError, match=r"belongs to a non-live run \(abandoned\)"):
        store.answer_operator_question(question, "Too late")
    store.sweep_stalls()
    assert store.operator_answer(question) == after
    with pytest.raises(ConflictError, match="already canceled"):
        store.submit_result(open_task.id, "charlie", TaskState.COMPLETED)
    with pytest.raises(ConflictError, match="while it is abandoned"):
        store.prepare_done(run_id)
    with pytest.raises(ConflictError, match="workflow is not initialized"):
        store.set_workflow_status(WorkflowStatus.ACTIVE, "Resume", actor="alice", session=None)

    directory = run_files(store, run_id)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    report = (directory / "report.md").read_text(encoding="utf-8")
    assert manifest["abandonment_reason"] == (reason or "not supplied")
    assert manifest["abandoned_at"] == result["abandoned_at"]
    assert manifest["canceled_task_ids"] == [open_task.id]
    assert "Question status · " + before["status"] in report
    assert report.startswith("# Final run report")
    assert "Delivery · no delivery asserted" in report


async def test_rpc_requires_operator_and_attributes_the_action(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    app.state.rpc.operator_token = OPERATOR_TOKEN
    hub_store.known_credentials = (OPERATOR_TOKEN,)
    state = hub_store.get_state()
    run_id, workflow_id = state["run_id"], state["workflow"]["id"]
    assert error_of(await call(client, "hub.abandon", run_id=run_id))[0] == OPERATOR_REQUIRED
    assert (
        error_of(await call(client, "set_workflow_status", status="abandoned", summary="No"))[0]
        == INVALID_PARAMS
    )
    for params in ({}, {"run_id": run_id, "reason": "  "}, {"run_id": run_id, "reason": None}):
        assert error_of(await call(client, "hub.abandon", OPERATOR, **params))[0] == INVALID_PARAMS
    credentials = await call(client, "hub.abandon", OPERATOR, run_id=run_id, reason=OPERATOR_TOKEN)
    assert error_of(credentials)[0] == INVALID_PARAMS
    assert OPERATOR_TOKEN not in json.dumps(credentials)
    terminal = (await call(client, "hub.abandon", OPERATOR, run_id=run_id, reason="Stopped"))[
        "result"
    ]
    assert terminal["status"] == "abandoned"
    event = only_event(hub_store, EventKind.WORKFLOW_ABANDONED)
    assert event["workflow_id"] == workflow_id and event["ts"] == terminal["abandoned_at"]
    with database(hub_store.path) as connection:
        decision = connection.execute(
            "SELECT * FROM decision WHERE workflow_id = ?", (workflow_id,)
        ).fetchone()
        assert (decision["actor"], decision["session"], decision["rationale"]) == (
            "operator",
            None,
            "Stopped",
        )
        audit = connection.execute(
            "SELECT * FROM rpc_audit WHERE method = 'hub.abandon' AND outcome = 'ok'"
        ).fetchone()
        assert audit["actor"] == "operator" and audit["session"] is None
        assert OPERATOR_TOKEN not in "\n".join(connection.iterdump())


async def test_late_gate_cannot_attribute_an_abandoned_run_pr_to_the_queue(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    app.state.rpc.ops.gate = DeliveredForge()
    old_id = hub_store.get_state()["run_id"]
    successor = hub_store.start_workflow("Queued successor")
    hub_store.abandon(old_id)

    refused = await call(client, "check_merge_gate", pr_url=PR, expected_head_sha=HEAD)
    assert error_of(refused)[0] == CONFLICT
    assert "was abandoned" in error_of(refused)[1]
    late = DeliveredForge(PrState.MERGED).reading(PR, HEAD)
    with pytest.raises(ConflictError, match="queued"):
        hub_store.record_gate_reading(PR, HEAD, report=late, elapsed_s=0, workflow_id=successor)
    with pytest.raises(ConflictError, match="abandoned"):
        hub_store.record_gate_reading(PR, HEAD, report=late, elapsed_s=0)
    with database(hub_store.path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM gate_reading").fetchone()[0] == 0
    assert hub_store.active_ci_watches() == []
    assert hub_store.status_summary()["orchestrator_activity"]["suppressed"] == "workflow_queued"

    assert (await call(client, "start_workflow"))["result"]["id"] == successor
    summary = hub_store.status_summary()
    assert summary["gate"] is None and summary["run"]["pr_url"] is None
    new_id = hub_store.get_workflow(successor)["run_id"]
    hub_store.abandon(new_id)
    manifest = json.loads(
        (run_files(hub_store, new_id) / "manifest.json").read_text(encoding="utf-8")
    )
    assert (manifest["pr_url"], manifest["pr_state"], manifest["merged_sha"]) == (None, None, None)


@pytest.mark.parametrize("policy", ["release", "standby"])
@pytest.mark.parametrize("queued", [False, True])
async def test_worker_waits_and_collection_follow_retention_policy(
    store: HubStore, policy: str, queued: bool
) -> None:
    finish_run(store, "", actor="alice", session=None)
    workflow_id = store.start_workflow("Stop here", {"on_done": policy})
    run_id = store.get_workflow(workflow_id)["run_id"]
    submitter = store.register_worker("reporter")
    idle = store.register_worker("idle")
    store.register_worker("worker")
    task = store.assign_task("worker", "implementer", "Implement", "")
    question_id = store.open_question(task.id, "worker", "Can I proceed?", "worker")
    store.request_closeout_reports(run_id, "alice", SESSION)
    store.submit_closeout_report(
        run_id,
        author=submitter.name,
        session=submitter.worker_instance_id,
        kind="worker",
        report=REPORT,
    )
    if queued:
        next_id = store.start_workflow("Next")
    retained = queued or policy == "standby"
    waiting_for_reply = asyncio.create_task(store.await_reply(task.id, question_id, LIVENESS_S))
    # The idle worker has a pending collection request; use the worker whose
    # report was already collected to exercise a genuine assignment hold.
    waiting_for_work = asyncio.create_task(store.await_assignment(submitter.context_id, LIVENESS_S))
    try:
        await wait_until(
            lambda: (
                store.signals.waiting(task_key(task.id))
                and store.signals.waiting(context_key(submitter.context_id))
            ),
            "the worker reply and assignment holds subscribe",
        )
        store.abandon(run_id)
        await wait_until(waiting_for_reply.done, "the canceled task wakes its question hold")
        assert await waiting_for_reply is None
        if retained:
            assert not waiting_for_work.done()
            agent = store.agent_by_context(submitter.context_id)
            assert agent is not None and agent.status == "idle"
            if queued:
                assert store.get_workflow(next_id)["status"] == "queued"
                assert store.start_workflow() == next_id
            else:
                store.start_workflow("New work after standby")
            successor = store.assign_task("reporter", "implementer", "New task", "")
            await wait_until(waiting_for_work.done, "the next assignment wakes the retained worker")
            received = await waiting_for_work
            assert isinstance(received, TaskRecord) and received.id == successor.id
        else:
            await wait_until(waiting_for_work.done, "release wakes the assignment hold")
            assert await waiting_for_work == Released("reporter")
    finally:
        for pending in (waiting_for_reply, waiting_for_work):
            if not pending.done():
                pending.cancel()
        await asyncio.gather(waiting_for_reply, waiting_for_work, return_exceptions=True)
    collected = store.get_closeout_reports(run_id)
    assert collected["finalized"] and collected["submitted"] == ["reporter"]
    assert {"author": "idle", "reason": "run_finalized"} in collected["missing"]
    report = store.read_run_report(run_id)
    assert "Reports collected · 1" in report and "run_finalized" in report
    directory = run_files(store, run_id)
    assert (directory / "report.md").read_text(encoding="utf-8") == report
    index_file = directory / "closeout" / "index.json"
    assert index_file.is_file()
    index = json.loads(index_file.read_text(encoding="utf-8"))
    assert {
        entry["author"]: entry["reason"] for entry in index["authors"] if "reason" in entry
    } == {row["author"]: row["reason"] for row in collected["missing"]}
    (submitted,) = [entry for entry in index["authors"] if entry["status"] == "submitted"]
    assert submitted["author"] == "reporter"
    report_file = directory / "closeout" / submitted["filename"]
    before = {path: path.read_bytes() for path in (index_file, report_file)}
    for author in (idle, submitter):
        with pytest.raises(ConflictError, match="finalized"):
            store.submit_closeout_report(
                run_id,
                author=author.name,
                session=author.worker_instance_id,
                kind="worker",
                report=REPORT,
            )
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize(
    "checkpoint", ["before notification", "after notification", "after activation"]
)
@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)
async def test_alice_reconciles_scoped_notification_after_restart(
    app: FastAPI,
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
    frozen_clock: FrozenClock,
    checkpoint: str,
) -> None:
    app.state.rpc.operator_token = OPERATOR_TOKEN
    app.state.rpc.guides_dir = GUIDES
    first = hub_store.get_state()["workflow"]
    assert "result" in await call(client, "join", name="alice")
    hold = asyncio.create_task(call(client, "wait_for_event", timeout_s=LIVENESS_S))
    try:
        await wait_until(
            lambda: hub_store.signals.waiting(EVENT_KEY), "Alice starts her inbox hold"
        )
        # Queue work without an earlier wakeup, so it is specifically the
        # terminal control event that wakes this hold.
        successor = hub_store.start_workflow("Queued while Alice waits")
        await bare_call(app, "hub.abandon", OPERATOR, run_id=first["run_id"])
        await wait_until(hold.done, "abandonment wakes Alice's inbox hold")
        notification = (await hold)["result"]["event"]
    finally:
        if not hold.done():
            hold.cancel()
            await asyncio.gather(hold, return_exceptions=True)
    assert notification["kind"] == "workflow_abandoned"
    assert notification["workflow_id"] == first["id"] and notification["run_id"] == first["run_id"]
    assert hub_store.get_workflow(successor)["status"] == "queued"
    if checkpoint != "before notification":
        await call(client, "wait_for_event", timeout_s=0, ack=notification["delivery_id"])
    if checkpoint == "after activation":
        assert (await call(client, "start_workflow"))["result"]["id"] == successor

    new_app = create_app(replace(settings, guides_dir=GUIDES))
    frozen_clock.install(new_app.state.store)
    async with new_app.router.lifespan_context(new_app):
        headers = {"X-Robomate-Actor": "alice", "X-Robomate-Session": str(uuid4())}
        join = await bare_call(new_app, "join", headers, name="alice", takeover=True)
        assert join["result"]["state"]["latest_abandoned_run"]["run_id"] == first["run_id"]
        if checkpoint == "before notification":
            recovered = (await bare_call(new_app, "wait_for_event", headers, timeout_s=0))[
                "result"
            ]["event"]
            assert recovered["id"] == notification["id"]
            assert recovered["delivery_id"] != notification["delivery_id"]
            await bare_call(
                new_app, "wait_for_event", headers, timeout_s=0, ack=recovered["delivery_id"]
            )
        if checkpoint != "after activation":
            started = await bare_call(new_app, "start_workflow", headers)
            assert started["result"]["id"] == successor
        assert error_of(await bare_call(new_app, "start_workflow", headers))[0] == CONFLICT
        state = (await bare_call(new_app, "get_state", headers))["result"]
        assert state["workflow"]["id"] == successor and state["queue"] == []
        assert state["latest_abandoned_run"]["status"] == "abandoned"
        assert new_app.state.store.get_workflow(first["id"])["status"] == "abandoned"


@pytest.mark.parametrize("policy", ["release", "standby"])
async def test_alice_can_acknowledge_abandonment_with_an_empty_queue(
    store: HubStore, policy: str
) -> None:
    finish_run(store, "", actor="alice", session=None)
    workflow_id = store.start_workflow("Current statement", {"on_done": policy})
    run_id = store.get_workflow(workflow_id)["run_id"]
    store.abandon(run_id)
    event = await store.wait_for_event(timeout_s=0)
    assert event is not None and event.kind == EventKind.WORKFLOW_ABANDONED
    brief = store.get_state()
    assert brief["workflow"]["status"] == "abandoned" and brief["queue"] == []
    assert brief["latest_abandoned_run"]["on_done"] == policy
    assert await store.wait_for_event(timeout_s=0, ack=event.delivery_id) is None
    if policy == "standby":
        pending = asyncio.create_task(store.wait_for_event(timeout_s=LIVENESS_S))
        try:
            await wait_until(lambda: store.signals.waiting(EVENT_KEY), "Alice is on standby")
            assert not pending.done()
            submitted = store.start_workflow(
                "Later submission", force_queued=True, emit_work_submitted=True
            )
            await wait_until(pending.done, "Alice receives the later submission")
            incoming = await pending
            assert incoming is not None and incoming.kind == EventKind.WORK_SUBMITTED
            assert incoming.workflow_id == submitted
            assert store.start_workflow() == submitted
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)


def test_retry_stays_on_original_run_and_queued_submission_is_deliverable(store: HubStore) -> None:
    state = store.get_state()
    first_id, run_id = state["workflow"]["id"], state["run_id"]
    next_id = store.start_workflow("Second", force_queued=True, emit_work_submitted=True)
    next_run = store.get_workflow(next_id)["run_id"]
    with pytest.raises(ConflictError, match="while it is queued"):
        store.abandon(next_run)
    original = store.abandon(run_id, "original")
    assert store.get_workflow(next_id)["status"] == "queued"
    assert store.get_state()["workflow"] is None
    submitted = store.next_event()
    assert submitted is not None and submitted.kind == EventKind.WORK_SUBMITTED
    assert submitted.workflow_id == next_id
    assert store.start_workflow() == next_id
    assert store.abandon(run_id, "different retry payload") == original
    assert store.get_workflow(next_id)["status"] == "active"
    assert store.get_workflow(first_id)["status"] == "abandoned"
    assert "original" in store.read_run_report(run_id)
    only_event(store, EventKind.WORKFLOW_ABANDONED)


@pytest.mark.parametrize("terminal", ["done", "abandoned"])
def test_old_delivery_and_assignment_are_isolated(
    store: HubStore, frozen_clock: FrozenClock, terminal: str
) -> None:
    first = store.get_state()["workflow"]
    store.register_worker("bob")
    forget_deliveries(store)
    stale = store.append_event(EventKind.TASK_PROGRESS, {}, first["id"])
    delivery = store.next_event(lease_s=LIVENESS_S)
    assert delivery is not None and delivery.id == stale.id
    question = store.ask_user("Can we proceed?", None, actor="alice", session=None)
    store.answer_operator_question(question, "Yes")
    store.set_workflow_status(WorkflowStatus.ACTIVE, "Resume", actor="alice", session=None)
    if terminal == "abandoned":
        store.abandon(first["run_id"])
    else:
        finish_run(store, "", actor="alice", session=None)
    successor = store.start_workflow("Next")
    store.register_worker("bob")
    frozen_clock.advance(LIVENESS_S)
    store.expire_event_leases()
    with pytest.raises(ConflictError, match="another run"):
        store.assign_task("bob", "implementer", "Wrong run", "", source_event_id=stale.id)
    ambiguous = store.append_event(EventKind.USER_ANSWERED, {"question_id": 999})
    with pytest.raises(ConflictError, match="no run attribution"):
        store.assign_task("bob", "implementer", "Legacy", "", source_event_id=ambiguous.id)
    with pytest.raises(ConflictError, match="belongs to"):
        store.answer_operator_question(question, "Re-answer")
    assert store.operator_answer(question)["answer"] == "Yes"
    remaining = []
    while event := store.next_event():
        remaining.append(event)
        assert store.ack_event(event.delivery_id)
    assert {event.workflow_id for event in remaining} <= {first["id"], successor, None}
    assert all(
        event.kind == EventKind.WORKFLOW_ABANDONED
        for event in remaining
        if event.workflow_id == first["id"]
    )
    if terminal == "abandoned":
        with pytest.raises(ConflictError, match="control event"):
            store.assign_task(
                "bob",
                "implementer",
                "Control source",
                "",
                source_event_id=only_event(store, EventKind.WORKFLOW_ABANDONED)["id"],
            )
    with database(store.path) as connection:
        row = connection.execute("SELECT * FROM event WHERE id = ?", (stale.id,)).fetchone()
        assert row["state"] == "delivered" and row["acked_at"] is None
        assert row["delivery_attempts"] == 1 and row["delivery_id"] == delivery.delivery_id


@pytest.mark.parametrize("competing", ["done", "answer", "result"])
def test_abandon_races_with_other_writes(store: HubStore, competing: str) -> None:
    state = store.get_state()
    run_id, workflow_id = state["run_id"], state["workflow"]["id"]
    if competing == "done":
        assert seed_delivery(store) == run_id
        target = store.prepare_done(run_id)
        assert target is not None

        def other() -> Any:
            store.set_workflow_status(
                WorkflowStatus.DONE,
                "Done",
                actor="alice",
                session=None,
                done=target,
                report=DeliveredForge().reading(PR, HEAD),
            )
    elif competing == "answer":
        question_id = store.ask_user("Proceed?", None, actor="alice", session=None)

        def other() -> Any:
            return store.answer_operator_question(question_id, "Proceed")
    else:
        store.register_worker("bob")
        task = store.assign_task("bob", "implementer", "Ready", "")

        def other() -> Any:
            return store.submit_result(task.id, "bob", TaskState.COMPLETED, "Submitted")

    barrier = Barrier(2, timeout=LIVENESS_S)

    def write(action: Callable[[], Any]) -> str:
        barrier.wait()
        try:
            action()
        except ConflictError:
            return "refused"
        return "committed"

    with ThreadPoolExecutor(max_workers=2) as pool:
        abandonment = pool.submit(write, lambda: store.abandon(run_id))
        second = pool.submit(write, other)
        abandoned, other_result = (
            future.result(timeout=LIVENESS_S) for future in (abandonment, second)
        )
    assert store.get_workflow(workflow_id)["status"] == (
        "abandoned" if abandoned == "committed" else "done"
    )
    if competing == "done":
        assert {abandoned, other_result} == {"refused", "committed"}
    elif competing == "answer":
        assert abandoned == "committed"
        question = store.operator_answer(question_id)
        assert question["status"] == ("answered" if other_result == "committed" else "unanswered")
        assert question["terminal"]
        if other_result == "committed":
            assert only_event(store, EventKind.USER_ANSWERED)["workflow_id"] == workflow_id
    else:
        assert abandoned == "committed"
        current = store.get_task(task.id)
        assert current is not None
        assert current.state == ("completed" if other_result == "committed" else "canceled")


@pytest.mark.parametrize("pr_state", [None, PrState.OPEN, PrState.MERGED])
def test_terminal_report_keeps_partial_work_without_asserting_delivery(
    store: HubStore, monkeypatch: pytest.MonkeyPatch, pr_state: PrState | None
) -> None:
    state = store.get_state()
    run_id, workflow_id = state["run_id"], state["workflow"]["id"]
    if pr_state is not None:
        store.record_gate_reading(
            PR,
            HEAD,
            report=DeliveredForge(pr_state).reading(PR, HEAD),
            elapsed_s=0,
        )
    store.register_worker("bob")
    review = store.assign_task("bob", "reviewer", "Review", "", pr_head_sha=HEAD)
    store.submit_result(
        review.id,
        "bob",
        {
            "verdict": "changes_requested",
            "summary": "Review done",
            "blocking_findings": [{"id": "r1-1", "text": "Still unresolved"}],
        },
    )
    monkeypatch.setattr(
        "agent_hub_common.load_config_layers",
        lambda **kwargs: ResolvedConfig(nits_issue=4, closeout_steps=("A step not run",)),
    )
    closeout = store.assign_task("bob", "closeout", "Close out", "")
    store.abandon(run_id)
    report = store.read_run_report()
    assert "no delivery asserted" in report
    assert "Still unresolved" in report and "Finding status · unresolved" in report
    assert "Step 0 · not run" in report and "A step not run" in report
    manifest = json.loads((run_files(store, run_id) / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "abandoned"
    assert manifest["pr_url"] == (PR if pr_state else None)
    assert manifest["pr_state"] == pr_state
    assert manifest["merged_sha"] == (MERGED if pr_state == PrState.MERGED else None)
    assert manifest["canceled_task_ids"] == [closeout.id]
    assert manifest["findings"]["r1-1"]["status"] == "unresolved"
    assert manifest["closeout_steps"][0]["result"] is None
    assert store.get_workflow(workflow_id)["status"] == "abandoned"


def test_export_retries_after_failure_and_respects_completed_deletions(
    store: HubStore, monkeypatch: pytest.MonkeyPatch, frozen_clock: FrozenClock
) -> None:
    run_id = store.get_state()["run_id"]
    directory = run_files(store, run_id)
    manifest = directory / "manifest.json"
    report = directory / "report.md"
    write_manifest = HubStore._write_manifest

    def fail_manifest(self: HubStore, *args: Any, **kwargs: Any) -> Path:
        raise OSError("write failed")

    monkeypatch.setattr(HubStore, "_write_manifest", fail_manifest)
    store.abandon(run_id)
    assert store.closeout_export_errors[run_id] == "OSError"
    assert json.loads(manifest.read_text(encoding="utf-8"))["status"] == "active"
    assert report.is_file()
    monkeypatch.setattr(HubStore, "_write_manifest", write_manifest)
    recovered = restart(store, frozen_clock)
    recovered.retry_closeout_exports()
    assert recovered.closeout_export_errors == {}
    assert json.loads(manifest.read_text(encoding="utf-8"))["status"] == "abandoned"
    assert report.read_text(encoding="utf-8") == recovered.read_run_report(run_id)
    manifest.unlink()
    report.unlink()
    restart(recovered, frozen_clock).retry_closeout_exports()
    assert not manifest.exists() and not report.exists()


def test_abandon_keeps_the_dirty_worktree_and_refuses_branch_reuse(
    store: HubStore, tmp_path: Path
) -> None:
    root = make_repo(tmp_path)
    path = root / "tracked.txt"
    path.write_text("original\n", encoding="utf-8")
    _git(root, "add", "tracked.txt")
    _git(root, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "Track file")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    manager, _, common = make_manager(root, tmp_path)
    workspace, identity = manager.ensure("bob")
    store.hub_name, store.git_common_dir = "repo", common
    finish_run(store, "", actor="alice", session=None)
    statement = "Address issue octo/sandbox#72. The run's reservations issue is (octo/sandbox#1)."
    first = store.start_workflow(statement)
    run_id = store.get_workflow(first)["run_id"]
    store.register_worker("bob", workspace_path=str(workspace), workspace_kind="worktree")
    task = store.assign_task("bob", "implementer", "Work", "")
    assert task.branch is not None
    _git(workspace, "switch", "-c", task.branch)
    (workspace / "tracked.txt").write_text("unfinished\n", encoding="utf-8")
    next_id = store.start_workflow(statement)
    store.abandon(run_id)
    assert store.start_workflow() == next_id
    assert manager.ensure("bob") == (workspace, identity)
    with pytest.raises(ConflictError, match="already exists locally"):
        store.assign_task("bob", "implementer", "Work again", "")
    assert _git(workspace, "branch", "--show-current") == task.branch
    assert _git(workspace, "status", "--porcelain", "--untracked-files=no") == "M tracked.txt"
    assert (workspace / "tracked.txt").read_text(encoding="utf-8") == "unfinished\n"
    assert "Route any outstanding claim through Alice" in store.read_run_report(run_id)
