import asyncio
import json
import logging
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection

import pytest
from agent_hub import store as store_module
from agent_hub.database import database, initialize_database
from agent_hub.merge_gate import Check, CiStatus, GateReport, Mergeable, PrState
from agent_hub.signals import EVENT_KEY, context_key, task_key
from agent_hub.store import (
    DEFAULT_GOAL,
    TAKEOVER_REFUSED_REMEDY,
    Claimant,
    ConflictError,
    DuplicateAgentError,
    HubStore,
    IdempotencyConflictError,
    InvalidPolicyError,
    NotFoundError,
    Released,
    TakeoverRefusedError,
    TaskRecord,
)
from agent_hub_common import (
    MAX_TYPED_RESULT_BYTES,
    AgentProfile,
    AgentStatus,
    EventKind,
    ImplementerOutcome,
    MetaKeys,
    ModelSource,
    RebaseResult,
    TaskState,
    WorkflowStatus,
    iso_after,
    to_iso,
    utcnow,
)
from delivery_support import HEAD as DELIVERY_HEAD
from delivery_support import MERGED as DELIVERY_MERGED
from delivery_support import PR as DELIVERY_PR
from delivery_support import DeliveredForge, finish_run, seed_delivery
from timing import LIVENESS_S, FrozenClock, wait_until

CLAUDE = AgentProfile(
    harness="claude-code",
    harness_version="2.1.268",
    provider="anthropic",
    model="claude-opus-5",
    model_source=ModelSource.ENV,
    capabilities=("python",),
)


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 9, 11, 12, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


def test_expire_event_leases_redelivers_without_touching_worker_lease(store: HubStore) -> None:
    store.register_worker("bob", CLAUDE)
    task = store.assign_task("bob", "implementer", "Fix", "Do it")
    before = store.get_task(task.id)
    first = store.lease_next_event()
    assert first is not None

    assert store.expire_event_leases("not-a-delivery") == 0
    assert store.lease_next_event() is None
    assert store.expire_event_leases() == 1
    redelivered = store.lease_next_event()

    assert redelivered is not None and redelivered.id == first.id
    assert redelivered.delivery_attempts == 2
    assert redelivered.delivery_id != first.delivery_id
    assert store.get_task(task.id) == before
    assert not store.ack_event(first.delivery_id)
    assert store.ack_event(redelivered.delivery_id)


def assign(store: HubStore, agent: str = "bob", role: str = "implementer") -> str:
    return store.assign_task(agent, role, "Fix #1", "Open a PR", lease_min=30).id


def test_state_uses_one_read_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "hub.db"
    initialize_database(path)
    store = HubStore(path)
    store.start_workflow(DEFAULT_GOAL)
    store.register_worker("bob")
    task = store.assign_task("bob", "implementer", "Fix", "Instructions")
    changed = False

    def between_queries(sql: str) -> None:
        nonlocal changed
        if "FROM task" in sql and not changed:
            changed = True
            with database(path) as writer:
                writer.execute("UPDATE task SET state = 'completed' WHERE id = ?", (task.id,))
                writer.execute("UPDATE agent SET status = 'idle', current_task_id = NULL")

    @contextmanager
    def traced_database(path: Path) -> Iterator[Connection]:
        with database(path) as connection:
            connection.set_trace_callback(between_queries)
            yield connection

    monkeypatch.setattr(store_module, "database", traced_database)
    state = store.get_state()
    assert changed
    assert state["tasks"][0]["state"] == "submitted"
    assert state["agents"][0]["status"] == "busy"
    assert state["agents"][0]["current_task_id"] == task.id


def test_join_worker_registers_an_agent_and_queues_the_event(store: HubStore) -> None:
    agent = store.register_worker("bob", CLAUDE, worker_instance_id="bob-1")

    event = store.next_event()

    assert agent.status is AgentStatus.IDLE
    assert agent.context_id
    assert agent.capabilities == ["python"]
    assert event is not None
    assert event.kind is EventKind.AGENT_CHECKED_IN
    assert event.payload == {
        "agent": "bob",
        "standing_role": "worker",
        "harness": "claude-code",
        "harness_source": "unknown",
        "harness_version": "2.1.268",
        "provider": "anthropic",
        "model": "claude-opus-5",
        "model_source": "env",
        "effort": "unknown",
        "effort_source": "unknown",
        "declared_model": "unknown",
        "model_mismatch": False,
        "capabilities": ["python"],
        "workspace_id": None,
        "context_id": agent.context_id,
        "worker_instance_id": "bob-1",
        "takeover": False,
        "reattached_task_id": None,
        "join_route": "bearer",
    }


def test_join_worker_records_a_declared_model_that_disagrees_with_the_configured_one(
    store: HubStore,
) -> None:
    profile = replace(CLAUDE, declared_model="claude-sonnet-5")

    agent = store.register_worker("bob", profile)
    event = store.next_event()

    # Resolution is untouched: the configured value stays authoritative (§3).
    assert (agent.model, agent.model_source) == ("claude-opus-5", ModelSource.ENV)
    assert agent.declared_model == "claude-sonnet-5"
    assert event is not None
    assert event.payload["model"] == "claude-opus-5"
    assert event.payload["declared_model"] == "claude-sonnet-5"
    assert event.payload["model_mismatch"] is True
    [state] = store.get_state()["agents"]
    assert (state["model"], state["declared_model"]) == ("claude-opus-5", "claude-sonnet-5")
    assert state["model_mismatch"] is True


@pytest.mark.parametrize(
    ("profile", "declared_model"),
    [
        # The runtime agrees with the operator.
        (replace(CLAUDE, declared_model="claude-opus-5"), "claude-opus-5"),
        # The runtime reported nothing, which contradicts no one.
        (CLAUDE, "unknown"),
        # No configured model: the declared one is `model`, so it cannot differ.
        (
            replace(
                CLAUDE,
                model_source=ModelSource.DECLARED,
                declared_model="claude-opus-5",
            ),
            "claude-opus-5",
        ),
    ],
)
def test_only_a_configured_model_the_runtime_contradicts_is_a_mismatch(
    store: HubStore, profile: AgentProfile, declared_model: str
) -> None:
    store.register_worker("bob", profile)

    event = store.next_event()
    [state] = store.get_state()["agents"]

    assert event is not None
    assert event.payload["declared_model"] == state["declared_model"] == declared_model
    assert event.payload["model_mismatch"] is state["model_mismatch"] is False


def test_a_returning_worker_replaces_the_declared_model_with_its_new_one(
    store: HubStore,
) -> None:
    store.register_worker("bob", replace(CLAUDE, declared_model="claude-sonnet-5"))
    store.release_agent("bob")

    store.register_worker("bob", CLAUDE)

    agent = store.agent_by_name("bob")
    assert agent is not None and agent.declared_model == "unknown"


def test_get_state_shows_each_workers_profile(store: HubStore) -> None:
    store.register_worker("bob", CLAUDE)
    store.register_worker("charlie", AgentProfile(harness="codex"))

    agents = {agent["name"]: agent for agent in store.get_state()["agents"]}
    assert agents["bob"].pop("heartbeat_age_s") >= 0
    assert agents["bob"].pop("progress_age_s") is None

    assert agents["bob"] | {
        "context_id": "",
        "last_seen": "",
        "last_heartbeat": "",
        "worker_instance_id": "",
    } == {
        "name": "bob",
        "standing_role": "worker",
        "status": "idle",
        "context_id": "",
        "last_seen": "",
        "worker_instance_id": "",
        "last_heartbeat": "",
        "last_progress_at": None,
        "current_task_id": None,
        "harness": "claude-code",
        "harness_source": "unknown",
        "harness_version": "2.1.268",
        "provider": "anthropic",
        "model": "claude-opus-5",
        "model_source": "env",
        "effort": "unknown",
        "effort_source": "unknown",
        "capabilities": ["python"],
        "workspace_id": None,
        "workspace_path": None,
        "workspace_kind": None,
        "join_route": "bearer",
        "start_from": None,
        "declared_model": "unknown",
        # A direct store call has no connection, so nothing was observed.
        "checkin_remote_addr": None,
        "last_remote_addr": None,
        "model_mismatch": False,
    }
    # Whatever charlie's launcher left unset reads `unknown`, not a guess.
    charlie = agents["charlie"]
    assert charlie["harness"] == "codex"
    assert charlie["harness_version"] == charlie["provider"] == charlie["model"] == "unknown"
    assert charlie["model_source"] == charlie["declared_model"] == "unknown"
    assert charlie["capabilities"] == []


def test_a_second_live_instance_cannot_claim_an_idle_agent_name(store: HubStore) -> None:
    first = store.register_worker("bob", CLAUDE, worker_instance_id="bob-1")
    task_id = assign(store)
    store.submit_result(task_id, "bob", TaskState.COMPLETED, "done")

    with pytest.raises(DuplicateAgentError, match="live worker instance"):
        store.register_worker("bob", worker_instance_id="bob-2")

    assert store.agent_by_name("bob") == first


def test_a_second_live_instance_cannot_take_over_an_open_task(store: HubStore) -> None:
    store.register_worker("bob", worker_instance_id="bob-1")
    task_id = assign(store)

    with pytest.raises(DuplicateAgentError, match="live worker instance"):
        store.register_worker("bob", worker_instance_id="bob-2")

    current = store.agent_by_name("bob")
    assert current is not None and current.current_task_id == task_id


def test_assignment_marks_the_agent_busy_and_records_the_instructions(store: HubStore) -> None:
    store.register_worker("bob")

    task = store.assign_task("bob", "implementer", "Fix #1", "Open a PR")

    agent = store.agent_by_name("bob")
    assert task.state is TaskState.SUBMITTED
    assert task.lease_expires is not None
    assert agent is not None
    assert agent.status is AgentStatus.BUSY
    assert agent.current_task_id == task.id
    assert [part["text"] for part in store.task_history(task.id)[0].parts] == ["Open a PR"]


HEAD = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize("role", ["reviewer", "rebase"])
def test_a_review_or_rebase_assignment_is_bound_to_the_head_it_was_given(
    store: HubStore, role: str
) -> None:
    store.register_worker("bob")

    task = store.assign_task("bob", role, f"{role} #7", "Work on it", pr_head_sha=HEAD.upper())

    assert task.pr_head_sha == HEAD
    assert store.get_state()["tasks"][0]["pr_head_sha"] == HEAD
    metadata = store.task_history(task.id)[0].parts[0]["metadata"]
    assert metadata[MetaKeys.PR_HEAD_SHA] == HEAD


@pytest.mark.parametrize("role", ["reviewer", "rebase"])
def test_a_review_or_rebase_assignment_without_pr_head_sha_is_refused(
    store: HubStore, role: str
) -> None:
    store.register_worker("bob")

    with pytest.raises(ValueError, match=rf"pr_head_sha is required for {role} tasks"):
        store.assign_task("bob", role, f"{role} #7", "Work on it")

    assert store.tasks() == []
    agent = store.agent_by_name("bob")
    assert agent is not None and agent.status is AgentStatus.IDLE


def test_an_unbound_assignment_carries_no_head(store: HubStore) -> None:
    store.register_worker("bob")

    task = store.assign_task("bob", "implementer", "Fix #1", "Open a PR")

    assert task.pr_head_sha is None
    assert MetaKeys.PR_HEAD_SHA not in store.task_history(task.id)[0].parts[0]["metadata"]


@pytest.mark.parametrize("sha", ["abc123", HEAD + "\n", "g" * 40, ""])
def test_a_malformed_head_sha_is_refused_before_anything_is_assigned(
    store: HubStore, sha: str
) -> None:
    store.register_worker("bob")

    with pytest.raises(ValueError, match="copy the assigned PR/MR head from the forge"):
        store.assign_task("bob", "reviewer", "Review", "Review it", pr_head_sha=sha)

    assert store.tasks() == []
    agent = store.agent_by_name("bob")
    assert agent is not None and agent.status is AgentStatus.IDLE


@pytest.mark.parametrize(
    ("outcome", "state", "kind"),
    [
        (ImplementerOutcome.COMPLETED, TaskState.COMPLETED, EventKind.TASK_COMPLETED),
        (ImplementerOutcome.BLOCKED, TaskState.FAILED, EventKind.TASK_FAILED),
    ],
)
def test_a_rebase_result_is_stored_whole_and_reported_to_alice(
    store: HubStore, outcome: ImplementerOutcome, state: TaskState, kind: EventKind
) -> None:
    store.register_worker("bob")
    task_id = store.assign_task("bob", "rebase", "Rebase", "Rebase it", pr_head_sha=HEAD).id
    while store.next_event():
        pass
    result = RebaseResult(
        outcome=outcome,
        head_sha=HEAD if outcome is ImplementerOutcome.COMPLETED else None,
        conflict_files=["README.md"],
        resolution_summary="Took main's wording, kept the new section.",
        blocker=None if outcome is ImplementerOutcome.COMPLETED else "needs a decision",
        summary="Rebased onto main",
    )

    finished = store.submit_result(task_id, "bob", result)

    event = store.next_event()
    assert finished.state is state
    assert finished.result is not None
    assert finished.result["conflict_files"] == ["README.md"]
    assert event is not None and event.kind is kind
    assert event.payload["result"]["resolution_summary"].startswith("Took main's")


def test_a_second_assignment_to_a_busy_agent_is_refused(store: HubStore) -> None:
    store.register_worker("bob")
    assign(store)

    with pytest.raises(ConflictError, match="select another eligible idle worker in get_state"):
        assign(store)


def test_a_released_agent_takes_no_further_assignment(store: HubStore) -> None:
    store.register_worker("bob")
    store.release_agent("bob")

    with pytest.raises(ConflictError, match="released"):
        assign(store)


def test_assigning_to_an_unknown_agent_is_refused(store: HubStore) -> None:
    with pytest.raises(NotFoundError):
        assign(store)


async def test_waiting_worker_gets_the_task_and_claims_it(store: HubStore) -> None:
    agent = store.register_worker("bob")

    async def alice() -> None:
        await wait_until(
            lambda: store.signals.waiting(context_key(agent.context_id)) > 0,
            "waiter to register",
        )
        assign(store)

    waited, _ = await asyncio.gather(store.await_assignment(agent.context_id, LIVENESS_S), alice())

    assert isinstance(waited, TaskRecord)
    # The task is claimed as it is handed over, so a second waiter cannot take it.
    assert waited.state is TaskState.WORKING
    assert waited.already_held is False
    # #326: the same worker calling again gets its held task back as a
    # redelivery instead of timing out.
    redelivered = await store.await_assignment(agent.context_id, LIVENESS_S)
    assert isinstance(redelivered, TaskRecord)
    assert redelivered.id == waited.id
    assert redelivered.already_held is True
    assert redelivered.state is TaskState.WORKING


async def test_waiting_worker_is_released_while_it_waits(store: HubStore) -> None:
    agent = store.register_worker("bob")

    async def alice() -> None:
        await wait_until(
            lambda: store.signals.waiting(context_key(agent.context_id)) > 0,
            "waiter to register",
        )
        store.release_agent("bob")

    waited, _ = await asyncio.gather(store.await_assignment(agent.context_id, LIVENESS_S), alice())

    assert waited == Released(agent="bob")


async def test_assignment_wait_times_out_without_work(store: HubStore) -> None:
    agent = store.register_worker("bob")

    assert await store.await_assignment(agent.context_id, 0.05) is None


async def test_assignment_wait_rejects_an_unknown_context(store: HubStore) -> None:
    with pytest.raises(NotFoundError):
        await store.await_assignment("nope", 0.05)


def test_progress_is_recorded_as_an_event(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    store.next_event()

    store.record_progress(task_id, "bob", "branch pushed")

    event = store.next_event()
    assert event is not None
    assert event.kind is EventKind.TASK_PROGRESS
    assert event.payload == {"task_id": task_id, "agent": "bob", "note": "branch pushed"}


async def test_a_question_parks_the_task_until_alice_replies(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)

    question_id = store.open_question(task_id, "bob", "Which base branch?", "q-1")
    parked = store.get_task(task_id)

    async def alice() -> None:
        await wait_until(
            lambda: store.signals.waiting(task_key(task_id)) > 0,
            "waiter to register",
        )
        store.reply(task_id, "main", message_id=question_id)

    reply, _ = await asyncio.gather(store.await_reply(task_id, question_id, LIVENESS_S), alice())

    resumed = store.get_task(task_id)
    assert parked is not None and parked.state is TaskState.INPUT_REQUIRED
    assert reply is not None
    assert [part["text"] for part in reply.parts] == ["main"]
    assert resumed is not None and resumed.state is TaskState.WORKING


async def test_an_unanswered_question_times_out(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    question_id = store.open_question(task_id, "bob", "Which base branch?", "q-1")

    assert await store.await_reply(task_id, question_id, 0.05) is None
    # The question stays parked, so calling again resumes the same wait.
    parked = store.get_task(task_id)
    assert parked is not None and parked.state is TaskState.INPUT_REQUIRED


async def test_a_reply_that_lands_between_attempts_reaches_the_retry(
    store: HubStore,
) -> None:
    """ "Call again" is only safe if a retry can still see the answer it missed."""

    store.register_worker("bob")
    task_id = assign(store)
    first = store.open_question(task_id, "bob", "Which base branch?", "q-1")
    assert await store.await_reply(task_id, first, 0.05) is None

    # Alice answers in the gap between the timeout and the worker calling again.
    store.reply(task_id, "main", message_id=first)
    retry = store.open_question(task_id, "bob", "Which base branch?", "q-1")
    reply = await store.await_reply(task_id, retry, 0.05)

    assert retry == first
    assert reply is not None
    assert [part["text"] for part in reply.parts] == ["main"]


def test_a_retried_question_does_not_ask_orchestrator_twice(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    while store.next_event():
        pass

    store.open_question(task_id, "bob", "Which base branch?", "q-1")
    store.open_question(task_id, "bob", "Which base branch?", "q-1")

    kinds = [event.kind for event in iter(store.next_event, None)]
    assert kinds == [EventKind.WORKER_QUESTION]
    assert len(store.task_history(task_id)) == 2


def test_a_different_question_is_a_new_question(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)

    first = store.open_question(task_id, "bob", "Which base branch?", "q-1")
    second = store.open_question(task_id, "bob", "Squash or merge?", "q-2")

    assert second != first


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (TaskState.COMPLETED, EventKind.TASK_COMPLETED),
        (TaskState.FAILED, EventKind.TASK_FAILED),
    ],
)
def test_a_result_ends_the_task_and_frees_the_worker(
    store: HubStore, status: TaskState, kind: EventKind
) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    while store.next_event():
        pass

    finished = store.submit_result(
        task_id, "bob", status, "PR open", [{"name": "pr", "url": "http://pr/1"}]
    )

    agent = store.agent_by_name("bob")
    event = store.next_event()
    assert finished.state is status
    assert finished.lease_expires is None
    assert finished.result is not None
    assert finished.result["artifacts"] == [{"name": "pr", "url": "http://pr/1"}]
    assert agent is not None
    assert agent.status is AgentStatus.IDLE
    assert agent.current_task_id is None
    assert event is not None and event.kind is kind


def test_a_result_must_be_terminal_and_can_only_be_reported_once(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)

    with pytest.raises(ConflictError, match="completed or failed"):
        store.submit_result(task_id, "bob", TaskState.WORKING, "still going")

    store.submit_result(task_id, "bob", TaskState.COMPLETED, "done")
    with pytest.raises(ConflictError, match="already completed"):
        store.submit_result(task_id, "bob", TaskState.COMPLETED, "done twice")


def test_cancelling_frees_the_worker_and_only_works_once(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)

    canceled = store.cancel_task(task_id)

    agent = store.agent_by_name("bob")
    assert canceled.state is TaskState.CANCELED
    assert agent is not None and agent.status is AgentStatus.IDLE
    with pytest.raises(ConflictError):
        store.cancel_task(task_id)


def test_a_canceled_source_event_task_is_superseded(store: HubStore) -> None:
    """#542: a canceled task never produced a result, so its event is reusable."""

    store.register_worker("bob")
    source = store.next_event()
    assert source is not None
    original = store.assign_task(
        "bob",
        "implementer",
        "Follow up for abc1234",
        "Finish the run",
        source_event_id=source.id,
    )
    store.set_task_state(original.id, TaskState.CANCELED, "Wrong role")

    replacement = store.assign_task(
        "bob",
        "closeout",
        "CLOSE-OUT for abc1234",
        "Finish the run",
        source_event_id=source.id,
    )

    assert replacement.id != original.id
    assert replacement.state is TaskState.SUBMITTED
    assert replacement.source_event_id == source.id
    released = store.get_task(original.id)
    assert released is not None
    assert released.state is TaskState.CANCELED
    assert released.source_event_id is None
    with database(store.path) as connection:
        decision = connection.execute(
            "SELECT summary, rationale, actor FROM decision ORDER BY id DESC"
        ).fetchone()
    assert decision["actor"] == "hub"
    assert original.id in decision["summary"]
    assert replacement.id in decision["summary"]
    assert original.id in decision["rationale"]
    assert str(source.id) in decision["rationale"]


def test_an_identical_replay_still_returns_a_canceled_source_event_task(
    store: HubStore,
) -> None:
    store.register_worker("bob")
    source = store.next_event()
    assert source is not None
    original = store.assign_task("bob", "implementer", "Fix", "Do it", source_event_id=source.id)
    store.set_task_state(original.id, TaskState.CANCELED, "Wrong role")

    replay = store.assign_task("bob", "implementer", "Fix", "Do it", source_event_id=source.id)

    assert replay.id == original.id
    assert replay.state is TaskState.CANCELED
    assert len(store.tasks()) == 1
    with database(store.path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM decision").fetchone()[0] == 0


@pytest.mark.parametrize("finish", ["live", "completed", "failed"])
def test_a_non_canceled_source_event_task_refuses_a_different_payload(
    store: HubStore, finish: str
) -> None:
    store.register_worker("bob")
    source = store.next_event()
    assert source is not None
    task = store.assign_task("bob", "implementer", "Fix", "Do it", source_event_id=source.id)
    if finish == "completed":
        store.submit_result(task.id, "bob", TaskState.COMPLETED, "Done")
    elif finish == "failed":
        store.submit_result(task.id, "bob", TaskState.FAILED, "Nope")

    with pytest.raises(IdempotencyConflictError, match="different payload"):
        store.assign_task(
            "bob", "closeout", "CLOSE-OUT for abc1234", "Finish", source_event_id=source.id
        )

    assert len(store.tasks()) == 1
    bound = store.get_task(task.id)
    assert bound is not None
    assert bound.source_event_id == source.id
    with database(store.path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM decision").fetchone()[0] == 0


def test_events_are_consumed_once_and_in_order(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    store.record_progress(task_id, "bob", "one")

    kinds = [event.kind for event in iter(store.next_event, None)]

    assert kinds == [EventKind.AGENT_CHECKED_IN, EventKind.TASK_PROGRESS]
    assert store.pending_events() == 0
    assert store.next_event() is None


async def test_waiting_for_an_event_returns_as_soon_as_one_is_queued(store: HubStore) -> None:
    async def worker() -> None:
        await wait_until(
            lambda: store.signals.waiting(EVENT_KEY) > 0,
            "waiter to register",
        )
        store.register_worker("bob")

    event, _ = await asyncio.gather(store.wait_for_event(LIVENESS_S), worker())

    assert event is not None and event.kind is EventKind.AGENT_CHECKED_IN


async def test_waiting_for_an_event_times_out_on_an_empty_inbox(store: HubStore) -> None:
    assert await store.wait_for_event(0.05) is None


async def test_begin_shutdown_returns_a_held_event_wait(store: HubStore) -> None:
    # Long enough that only the shutdown wake can end it: without the fix the
    # hold would sit until its deadline, and `wait_until` fails at LIVENESS_S.
    hold = asyncio.create_task(store.wait_for_event(LIVENESS_S * 10))
    try:
        await wait_until(
            lambda: store.signals.waiting(EVENT_KEY) > 0,
            "Alice's event hold to park",
        )
        store.begin_shutdown()
        await wait_until(hold.done, "the held event wait to return on shutdown")
    finally:
        hold.cancel()
        await asyncio.gather(hold, return_exceptions=True)

    assert hold.result() is None


async def test_begin_shutdown_returns_a_held_assignment_wait(store: HubStore) -> None:
    store.register_worker("bob")
    agent = store.agent_by_name("bob")
    assert agent is not None
    hold = asyncio.create_task(store.await_assignment(agent.context_id, LIVENESS_S * 10))
    try:
        await wait_until(
            lambda: store.signals.waiting(context_key(agent.context_id)) > 0,
            "bob's assignment hold to park",
        )
        store.begin_shutdown()
        await wait_until(hold.done, "the held assignment wait to return on shutdown")
    finally:
        hold.cancel()
        await asyncio.gather(hold, return_exceptions=True)

    assert hold.result() is None


async def test_a_timeline_hold_entered_during_shutdown_returns_its_page(store: HubStore) -> None:
    # `_wait_for` can return before its first poll, and the timeline caller
    # needs a page either way (#522 r1-1).
    expected = store.timeline_page(after_watermarks={})["items"]
    store.begin_shutdown()

    page = await store.wait_for_timeline(after_watermarks={}, wait_s=LIVENESS_S)

    assert page["items"] == expected


def test_history_can_be_trimmed_to_the_most_recent_messages(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    store.record_progress(task_id, "bob", "one")
    store.record_progress(task_id, "bob", "two")

    assert len(store.task_history(task_id)) == 3
    assert [part["text"] for part in store.task_history(task_id, 1)[0].parts] == ["two"]
    assert store.task_history(task_id, 0) == []


def test_an_overdue_lease_is_reported_exactly_once(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = store.assign_task("bob", "implementer", "Fix #1", "Open a PR", lease_min=-1).id

    first = store.sweep(lost_after_s=3600)
    second = store.sweep(lost_after_s=3600)

    assert [event.kind for event in first] == [EventKind.LEASE_EXPIRED]
    assert first[0].payload["task_id"] == task_id
    assert second == []
    # The task itself is untouched: whether to extend or reassign is Alice's call.
    task = store.get_task(task_id)
    assert task is not None and task.state is TaskState.SUBMITTED


def test_a_silent_worker_is_lost_and_its_task_fails(store: HubStore) -> None:
    # #264: WSL wall-clock resync can outpace a negative one-second cutoff.
    # Model silence explicitly; wall-clock rollback has its own regression.
    clock = FakeClock()
    store.clock = clock
    store.register_worker("bob")
    task_id = assign(store)
    clock.advance(seconds=2)
    store.sweep(lost_after_s=1)

    agent = store.agent_by_name("bob")
    task = store.get_task(task_id)
    assert agent is not None and agent.status is AgentStatus.LOST
    assert task is not None and task.state is TaskState.FAILED
    assert task.result is not None and task.result["reason"] == "worker_lost"
    assert store.sweep(lost_after_s=1) == []


@pytest.mark.parametrize("release_at_done", [False, True])
async def test_a_release_survives_the_hub_restarting(
    store: HubStore, release_at_done: bool
) -> None:
    bob = store.register_worker("bob")
    if release_at_done:
        finish_run(store, "Done", actor="alice", session=None)
    else:
        store.release_agent("bob")

    initialize_database(store.path)
    restarted = HubStore(store.path)

    assert await restarted.await_assignment(
        bob.context_id, timeout_s=0, worker_instance_id=bob.worker_instance_id
    ) == Released(agent="bob")


@pytest.mark.parametrize("legacy_release", [False, True])
def test_releasing_a_busy_worker_cancels_its_task(store: HubStore, legacy_release: bool) -> None:
    store.register_worker("bob")
    task = store.assign_task("bob", "implementer", "Build", "Do work")
    if legacy_release:
        # Older hubs changed the agent status without canceling the task.
        with database(store.path) as connection:
            connection.execute("UPDATE agent SET status = 'released' WHERE name = 'bob'")

    released = store.release_agent("bob", actor="alice")
    assert store.release_agent("bob", actor="alice") == released

    assert released.status is AgentStatus.RELEASED
    finished = store.get_task(task.id)
    assert finished is not None and finished.state is TaskState.CANCELED
    assert finished.lease_expires is None
    assert released.current_task_id is None
    with database(store.path) as connection:
        (event,) = connection.execute(
            "SELECT state, workflow_id, payload_json FROM event WHERE kind = ?",
            (EventKind.TASK_CANCELED.value,),
        ).fetchall()
    assert event["state"] == "recorded"
    assert event["workflow_id"] == task.workflow_id
    assert json.loads(event["payload_json"]) == {
        "task_id": task.id,
        "agent": "bob",
        "actor": "alice",
    }


def test_checking_in_readmits_a_lost_worker(store: HubStore) -> None:
    store.register_worker("bob")
    store.sweep(lost_after_s=-1)

    returned = store.register_worker("bob")

    assert returned.status is AgentStatus.IDLE


def test_a_lost_worker_is_given_no_work_until_it_checks_in_again(store: HubStore) -> None:
    store.register_worker("bob")
    store.sweep(lost_after_s=-1)

    with pytest.raises(ConflictError, match="not idle"):
        assign(store)

    store.register_worker("bob")
    assert store.get_task(assign(store)) is not None


def test_a_released_worker_is_never_declared_lost(store: HubStore) -> None:
    store.register_worker("bob")
    store.release_agent("bob")

    assert store.sweep(lost_after_s=-1) == []


def test_a_worker_that_keeps_heartbeating_stays_live(store: HubStore) -> None:
    worker = store.register_worker("bob")
    assert store.heartbeat("bob", worker.worker_instance_id, None, 120)

    assert store.sweep(lost_after_s=60) == []


def test_heartbeats_keep_a_worker_alive_during_twenty_minutes_without_llm_calls(
    store: HubStore,
) -> None:
    clock = FakeClock()
    store.clock = clock
    store.monotonic_clock = lambda: clock.now.timestamp()
    worker = store.register_worker("bob", worker_instance_id="bob-1")
    task = store.assign_task("bob", "implementer", "Long tests", "Run them", lease_min=5)

    for _ in range(20):
        clock.advance(minutes=1)
        assert store.heartbeat("bob", "bob-1", task.id, max_task_lease_min=30)
        assert store.sweep(lost_after_s=180) == []

    current = store.agent_by_name("bob")
    active_task = store.get_task(task.id)
    assert current is not None and current.status is AgentStatus.BUSY
    assert active_task is not None and active_task.state is TaskState.SUBMITTED
    assert current.worker_instance_id == worker.worker_instance_id


def test_stopped_worker_is_lost_once_and_restart_supersedes_the_instance(
    store: HubStore,
) -> None:
    clock = FakeClock()
    store.clock = clock
    first = store.register_worker("bob", worker_instance_id="bob-1")
    task = store.assign_task("bob", "implementer", "Task", "Work")
    while store.next_event():
        pass

    clock.advance(seconds=181)
    first_sweep = store.sweep(lost_after_s=180)
    assert [event.kind for event in first_sweep] == [EventKind.AGENT_LOST]
    assert store.sweep(lost_after_s=180) == []
    failed = store.get_task(task.id)
    assert failed is not None and failed.result is not None
    assert failed.result["reason"] == "worker_lost"

    restarted = store.register_worker("bob", worker_instance_id="bob-2")
    assert restarted.context_id == first.context_id
    assert restarted.worker_instance_id == "bob-2"
    assert restarted.status is AgentStatus.IDLE
    assert not store.heartbeat("bob", "bob-1", None, max_task_lease_min=120)
    assert [event.kind for event in iter(store.next_event, None)] == [
        EventKind.AGENT_LOST,
        EventKind.AGENT_CHECKED_IN,
    ]


def test_a_detached_instance_lets_its_successor_keep_the_open_task(
    store: HubStore,
) -> None:
    # A headless worker whose harness exits mid-task is resumed in seconds; its
    # new worker-mcp must be able to check in before the task is failed (#115).
    clock = FakeClock()
    store.clock = clock
    first = store.register_worker("bob", worker_instance_id="bob-1")
    task_id = assign(store)

    assert store.detach("bob", "bob-1")
    clock.advance(seconds=30)
    restarted = store.register_worker("bob", worker_instance_id="bob-2")

    assert restarted.context_id == first.context_id
    assert restarted.status is AgentStatus.BUSY
    assert restarted.current_task_id == task_id
    assert store.sweep(lost_after_s=180) == []
    store.submit_result(task_id, "bob", TaskState.COMPLETED, "done")
    task = store.get_task(task_id)
    assert task is not None and task.state is TaskState.COMPLETED


def test_a_detached_worker_that_never_returns_is_still_lost(store: HubStore) -> None:
    clock = FakeClock()
    store.clock = clock
    store.register_worker("bob", worker_instance_id="bob-1")
    task_id = assign(store)
    assert store.detach("bob", "bob-1")

    # Detaching neither refreshes liveness nor stops the lost-window clock.
    clock.advance(seconds=181)
    assert [event.kind for event in store.sweep(lost_after_s=180)] == [EventKind.AGENT_LOST]
    task = store.get_task(task_id)
    assert task is not None and task.state is TaskState.FAILED


def test_only_the_live_instance_can_detach(store: HubStore) -> None:
    store.register_worker("bob", worker_instance_id="bob-1")
    task_id = assign(store)

    # A stale or foreign instance cannot free the slot of a running worker.
    assert not store.detach("bob", "bob-0")
    with pytest.raises(DuplicateAgentError, match="live worker instance"):
        store.register_worker("bob", worker_instance_id="bob-2")

    store.submit_result(task_id, "bob", TaskState.COMPLETED, "done")
    store.release_agent("bob")
    assert not store.detach("bob", "bob-1")
    released = store.agent_by_name("bob")
    assert released is not None and released.worker_instance_id == "bob-1"


def test_superseded_heartbeat_does_not_renew_or_revive(store: HubStore) -> None:
    clock = FakeClock()
    store.clock = clock
    store.register_worker("bob", worker_instance_id="bob-1")
    clock.advance(seconds=181)
    store.sweep(lost_after_s=180)
    store.register_worker("bob", worker_instance_id="bob-2")
    task = store.assign_task("bob", "implementer", "Task", "Work", lease_min=5)
    before = store.agent_by_name("bob")
    original_expiry = task.lease_expires

    clock.advance(minutes=1)
    assert not store.heartbeat("bob", "bob-1", task.id, max_task_lease_min=30)

    after = store.agent_by_name("bob")
    unchanged_task = store.get_task(task.id)
    assert before is not None and after is not None
    assert after.status is AgentStatus.BUSY
    assert after.last_heartbeat == before.last_heartbeat
    assert unchanged_task is not None and unchanged_task.lease_expires == original_expiry


def test_a_wall_clock_stepped_back_never_moves_liveness_or_the_lease_back(
    store: HubStore,
) -> None:
    # WSL2 steps its wall clock back by seconds when it resyncs (#120).
    clock = FakeClock()
    store.clock = clock
    store.register_worker("bob", worker_instance_id="bob-1")
    task = store.assign_task("bob", "implementer", "Task", "Work", lease_min=5)
    clock.advance(minutes=1)
    assert store.heartbeat("bob", "bob-1", task.id, max_task_lease_min=30)
    before = store.agent_by_name("bob")
    renewed = store.get_task(task.id)

    clock.advance(seconds=-2)
    assert store.heartbeat("bob", "bob-1", task.id, max_task_lease_min=30)

    after = store.agent_by_name("bob")
    unchanged = store.get_task(task.id)
    assert before is not None and after is not None
    assert after.last_heartbeat == before.last_heartbeat
    assert after.last_seen == before.last_seen
    assert renewed is not None and unchanged is not None
    assert unchanged.lease_expires == renewed.lease_expires


def test_heartbeat_lease_renewal_stops_at_cap_and_expires_once(tmp_path: Path) -> None:
    clock = FakeClock()
    path = tmp_path / "lease-cap.db"
    initialize_database(path)
    store = HubStore(path, clock=clock)
    store.start_workflow(DEFAULT_GOAL, policy={"max_task_lease_min": 10})
    store.register_worker("bob", worker_instance_id="bob-1")
    task = store.assign_task("bob", "implementer", "Task", "Work", lease_min=3)
    while store.next_event():
        pass

    for _ in range(4):
        clock.advance(minutes=2)
        assert store.heartbeat("bob", "bob-1", task.id)

    renewed = store.get_task(task.id)
    assert renewed is not None
    assert renewed.lease_expires == to_iso(datetime(2026, 9, 11, 12, 10, tzinfo=UTC))

    clock.advance(minutes=2)
    assert store.heartbeat("bob", "bob-1", task.id)
    first = store.sweep(lost_after_s=180)
    second = store.sweep(lost_after_s=180)
    assert [event.kind for event in first] == [EventKind.LEASE_EXPIRED]
    assert second == []


def test_initial_lease_is_also_bounded_by_the_workflow_cap(tmp_path: Path) -> None:
    clock = FakeClock()
    path = tmp_path / "initial-lease-cap.db"
    initialize_database(path)
    store = HubStore(path, clock=clock)
    store.start_workflow(DEFAULT_GOAL, policy={"max_task_lease_min": 10})
    store.register_worker("bob", worker_instance_id="bob-1")

    task = store.assign_task("bob", "implementer", "Task", "Work", lease_min=30)

    assert task.lease_expires == to_iso(clock.now + timedelta(minutes=10))

    assert task.lease_duration_s == 10 * 60


def test_state_reports_heartbeat_and_progress_ages_separately(store: HubStore) -> None:
    clock = FakeClock()
    store.clock = clock
    worker = store.register_worker("bob", worker_instance_id="bob-1")
    task_id = assign(store)
    initial_heartbeat = worker.last_heartbeat

    clock.advance(seconds=30)
    store.record_progress(task_id, "bob", "tests started")
    progressed = store.agent_by_name("bob")
    assert progressed is not None and progressed.last_heartbeat == initial_heartbeat
    clock.advance(seconds=20)
    store.heartbeat("bob", "bob-1", task_id, max_task_lease_min=120)
    clock.advance(seconds=10)

    [agent] = store.get_state()["agents"]
    assert agent["heartbeat_age_s"] == 10
    assert agent["progress_age_s"] == 30


def test_initial_workflow_policy_is_immutable_durable_and_used_by_rails(
    tmp_path: Path,
) -> None:
    path = tmp_path / "policy.db"
    initialize_database(path)
    clock = FakeClock()
    first_store = HubStore(path, clock=clock)
    policy = {"max_task_lease_min": 10, "merge_method": "merge"}

    workflow_id = first_store.start_workflow("Address issue #5", policy)
    restarted = HubStore(path, clock=clock)

    assert restarted.get_state()["workflow"]["id"] == workflow_id
    # #924: the stored new-run policy also persists the derived stall action.
    assert restarted.get_state()["workflow"]["policy"] == {
        **policy,
        "stall_action_after_min": 30,
    }
    restarted.register_worker("bob", worker_instance_id="bob-1")
    task = restarted.assign_task("bob", "implementer", "Task", "Work", lease_min=30)
    assert task.lease_expires == to_iso(clock.now + timedelta(minutes=10))


@pytest.mark.parametrize(
    ("policy", "field"),
    [
        ({"max_task_lease_min": "10"}, "max_task_lease_min"),
        ({"max_review_round": 5}, "max_review_round"),
        ({"merge_method": "octopus"}, "merge_method"),
        ({"role_policy": {"reviewer_harnes_differs": True}}, "reviewer_harnes_differs"),
    ],
)
def test_invalid_initial_policy_is_rejected_before_insert(
    tmp_path: Path, policy: dict[str, object], field: str
) -> None:
    path = tmp_path / "invalid-policy.db"
    initialize_database(path)
    store = HubStore(path)

    with pytest.raises(InvalidPolicyError, match=field):
        store.start_workflow("Address issue #5", policy)

    assert store.get_state()["workflow"] is None


def test_assignment_and_status_require_explicit_workflow_initialization(
    tmp_path: Path,
) -> None:
    path = tmp_path / "uninitialized.db"
    initialize_database(path)
    store = HubStore(path)
    store.register_worker("bob")

    with pytest.raises(ConflictError, match="start_workflow.*assign_task"):
        store.assign_task("bob", "implementer", "Task", "Work")
    with pytest.raises(ConflictError, match="start_workflow.*set_workflow_status"):
        store.set_workflow_status(WorkflowStatus.PAUSED, "Pause", actor="alice", session=None)

    assert store.get_state()["workflow"] is None
    store.start_workflow("Address issue #5", {"max_task_lease_min": 10})
    assert store.assign_task("bob", "implementer", "Task", "Work").workflow_id


def test_timestamps_stay_comparable_against_stored_leases(store: HubStore) -> None:
    # Leases are compared lexically in SQL, so both sides must share a format.
    assert to_iso(utcnow()) < iso_after(60)


def _resume(store: HubStore, summary: str) -> str:
    """Answer every open question, leave escalation, and return the rationale."""

    for question in store.open_operator_questions():
        store.answer_operator_question(question["question_id"], "yes")
    store.set_workflow_status(WorkflowStatus.ACTIVE, summary, actor="alice", session=None)
    with database(store.path) as connection:
        row = connection.execute("SELECT rationale FROM decision ORDER BY id DESC").fetchone()
    return str(row["rationale"])


def test_a_resume_names_its_own_questions_whatever_the_clock_does(store: HubStore) -> None:
    """#132 r1-1: questions are tied to the resume that ends them, not to timestamps."""

    clock = FakeClock()
    store.clock = clock
    # Two whole cycles within one millisecond.
    store.ask_user("First?", None, actor="alice", session=None)
    assert _resume(store, "One") == "Workflow status set to active; operator answered questions 1"
    store.ask_user("Second?", None, actor="alice", session=None)
    assert _resume(store, "Two") == "Workflow status set to active; operator answered questions 2"

    # The clock steps back between two questions of one escalation.
    store.ask_user("Third?", None, actor="alice", session=None)
    clock.advance(seconds=-2)
    store.ask_user("Fourth?", None, actor="alice", session=None)
    assert _resume(store, "Three") == (
        "Workflow status set to active; operator answered questions 3, 4"
    )


def test_decision_text_cannot_move_which_questions_a_resume_names(store: HubStore) -> None:
    """#132 r1-1: a logged decision that reads like an escalation changes nothing."""

    store.ask_user("Merge?", None, actor="alice", session=None)
    store.log_decision("Spoof", "Workflow status set to escalated", actor="alice", session=None)
    assert _resume(store, "Go") == "Workflow status set to active; operator answered questions 1"


def _task_wait_question(store: HubStore) -> tuple[str, int]:
    store.register_worker("bob")
    task_id = assign(store)
    question_id = store.ask_user(
        "Keep waiting or reassign?",
        None,
        actor="alice",
        session="s1",
        waiting_on_task_id=task_id,
    )
    return task_id, question_id


def _complete_waiting_task(store: HubStore, task_id: str) -> int:
    store.submit_result(task_id, "bob", TaskState.COMPLETED, "Done")
    with database(store.path) as connection:
        return int(connection.execute("SELECT MAX(id) FROM event").fetchone()[0])


def test_withdrawal_retains_evidence_and_resumes_without_authority(store: HubStore) -> None:
    # Completion and question may have identical timestamps; event ids order them.
    store.clock = FakeClock()
    task_id, question_id = _task_wait_question(store)
    event_id = _complete_waiting_task(store, task_id)
    store.withdraw_question(
        question_id, "The task completed", event_id, actor="alice", session="s1"
    )
    assert store.open_operator_questions() == []
    assert store.status_summary()["operator_questions"] == 0
    answer = store.operator_answer(question_id)
    assert answer["status"] == "withdrawn"
    assert answer["answer"] is None and answer["answered"] is None
    assert answer["settling_event_id"] == event_id
    with pytest.raises(ConflictError, match="already closed"):
        store.withdraw_question(question_id, "Again", event_id, actor="alice", session="s1")
    with pytest.raises(ConflictError, match="withdrawn"):
        store.answer_operator_question(question_id, "reassign")
    with pytest.raises(ConflictError, match="escalated"):
        store.refuse_while_escalated("check_merge_gate")
    store.set_workflow_status(WorkflowStatus.ACTIVE, "Review result", actor="alice", session="s1")
    store.refuse_while_escalated("check_merge_gate")
    with database(store.path) as connection:
        row = connection.execute("SELECT * FROM operator_question").fetchone()
        assert (row["withdrawn_by"], row["withdrawn_session"], row["withdrawal_reason"]) == (
            "alice",
            "s1",
            "The task completed",
        )
        assert row["withdrawn"] and row["resumed_by"]
        decision = connection.execute(
            "SELECT rationale FROM decision WHERE id = ?", (row["resumed_by"],)
        ).fetchone()
        assert decision[0] == "Workflow status set to active; orchestrator withdrew questions 1"
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM event WHERE kind = 'user_answered'"
            ).fetchone()[0]
            == 0
        )


@pytest.mark.parametrize(
    "bad_evidence", ["missing", "old", "wrong_task", "wrong_kind", "unfinished"]
)
def test_withdrawal_rejects_unsettling_events(store: HubStore, bad_evidence: str) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    old = store.append_event(EventKind.TASK_COMPLETED, {"task_id": task_id}).id
    question_id = store.ask_user(
        "Wait?", None, actor="alice", session="s1", waiting_on_task_id=task_id
    )
    event_id = old
    if bad_evidence == "missing":
        event_id = 999
    elif bad_evidence != "old":
        kind = EventKind.TASK_FAILED if bad_evidence == "wrong_kind" else EventKind.TASK_COMPLETED
        event_id = store.append_event(
            kind, {"task_id": "another" if bad_evidence == "wrong_task" else task_id}
        ).id
    if bad_evidence != "unfinished":
        _complete_waiting_task(store, task_id)
    with pytest.raises(ConflictError):
        store.withdraw_question(question_id, "Moot", event_id, actor="alice", session="s1")
    assert store.operator_answer(question_id)["status"] == "unanswered"
    with database(store.path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM decision").fetchone()[0] == 1


@pytest.mark.parametrize("actor,session", [("alice", "s2"), ("other", "s1")])
def test_only_the_asking_session_can_withdraw(store: HubStore, actor: str, session: str) -> None:
    task_id, question_id = _task_wait_question(store)
    event_id = _complete_waiting_task(store, task_id)
    with pytest.raises(ConflictError, match="asking actor and session"):
        store.withdraw_question(question_id, "Moot", event_id, actor=actor, session=session)


def test_withdrawal_does_not_clear_an_authority_question(store: HubStore) -> None:
    task_id, question_id = _task_wait_question(store)
    authority_id = store.ask_user("Skip CI?", None, actor="alice", session="s1")
    event_id = _complete_waiting_task(store, task_id)
    with pytest.raises(ConflictError, match="only task-wait"):
        store.withdraw_question(authority_id, "Task done", event_id, actor="alice", session="s1")
    store.withdraw_question(question_id, "Moot", event_id, actor="alice", session="s1")
    with pytest.raises(ConflictError, match="open operator questions 2"):
        store.set_workflow_status(WorkflowStatus.ACTIVE, "Go", actor="alice", session="s1")
    store.answer_operator_question(authority_id, "No, run CI")
    store.set_workflow_status(WorkflowStatus.ACTIVE, "Run CI", actor="alice", session="s1")
    with database(store.path) as connection:
        rationale = connection.execute(
            "SELECT rationale FROM decision ORDER BY id DESC"
        ).fetchone()[0]
    assert (
        rationale == "Workflow status set to active; operator answered questions 2;"
        " orchestrator withdrew questions 1"
    )


def test_withdrawal_rejects_closed_questions_and_invalid_reasons(store: HubStore) -> None:
    task_id, question_id = _task_wait_question(store)
    event_id = _complete_waiting_task(store, task_id)
    with pytest.raises(ValueError, match="empty"):
        store.withdraw_question(question_id, " ", event_id, actor="alice", session="s1")
    store.answer_operator_question(question_id, "wait")
    with pytest.raises(ConflictError, match="already closed"):
        store.withdraw_question(question_id, "Moot", event_id, actor="alice", session="s1")


def test_task_wait_binding_requires_an_open_task(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    _complete_waiting_task(store, task_id)
    for task in (task_id, "missing"):
        with pytest.raises((ConflictError, NotFoundError)):
            store.ask_user("Wait?", None, actor="alice", session="s1", waiting_on_task_id=task)
    assert store.open_operator_questions() == []
    assert store.get_state()["workflow"]["status"] == "active"


def test_question_binding_errors_describe_the_allowed_target(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    with pytest.raises(ConflictError, match="pass only one of waiting_on_task_id"):
        store.ask_user(
            "Wait?",
            None,
            actor="alice",
            session="s1",
            waiting_on_agent="bob",
            waiting_on_task_id=task_id,
        )
    with pytest.raises(ConflictError, match="requires a lost worker with a workspace"):
        store.ask_user("Wait?", None, actor="alice", session="s1", waiting_on_agent="bob")
    assert store.open_operator_questions() == []
    assert store.get_state()["workflow"]["status"] == "active"


def test_task_from_another_run_is_an_invalid_question_binding(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    queued = store.start_workflow("Queued work")
    with database(store.path) as connection:
        connection.execute("UPDATE task SET workflow_id = ? WHERE id = ?", (queued, task_id))
    with pytest.raises(ConflictError, match="select an open task in the active run"):
        store.ask_user("Wait?", None, actor="alice", session="s1", waiting_on_task_id=task_id)
    assert store.open_operator_questions() == []


def test_manual_task_override_names_valid_states_and_call(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    with pytest.raises(ConflictError, match="use set_task_state with one of those state values"):
        store.set_task_state(task_id, TaskState.COMPLETED, "Done")


def test_result_over_cap_after_model_defaults_points_to_forge_references(store: HubStore) -> None:
    from agent_hub.store import PayloadTooLargeError

    store.register_worker("bob")
    task_id = assign(store)
    payload = {"outcome": "failed", "summary": ""}
    overhead = len(json.dumps(payload, separators=(",", ":")).encode())
    payload["summary"] = "x" * (MAX_TYPED_RESULT_BYTES - overhead)
    with pytest.raises(PayloadTooLargeError, match="use forge references and compact metadata"):
        store.submit_result(task_id, "bob", payload)
    task = store.get_task(task_id)
    assert task is not None and task.result is None


def test_worker_wait_withdrawal_requires_return_to_bound_workspace(
    store: HubStore, frozen_clock: FrozenClock
) -> None:
    profile = AgentProfile(workspace_id="bob-workspace")

    def check_in(agent: str, profile: AgentProfile) -> int:
        store.register_worker(agent, profile)
        event = store.next_event()
        assert event is not None and event.kind == EventKind.AGENT_CHECKED_IN
        assert event.delivery_id is not None and store.ack_event(event.delivery_id)
        return event.id

    def lose_worker() -> None:
        frozen_clock.advance(60)
        (lost,) = store.sweep(60)
        assert lost.kind == EventKind.AGENT_LOST
        delivered = store.next_event()
        assert delivered is not None and delivered.id == lost.id
        assert delivered.delivery_id is not None and store.ack_event(delivered.delivery_id)

    old_event = check_in("bob", profile)
    lose_worker()
    question_id = store.ask_user(
        "Wait for Bob or recover the work?",
        None,
        actor="alice",
        session="s1",
        waiting_on_agent="bob",
    )

    def refuse(event_id: int) -> None:
        with pytest.raises(ConflictError, match="later agent_checked_in"):
            store.withdraw_question(question_id, "Moot", event_id, actor="alice", session="s1")
        assert store.operator_answer(question_id)["status"] == "unanswered"
        assert store.open_operator_questions()[0]["worker_rejoined_at"] is None

    refuse(old_event)
    refuse(check_in("charlie", profile))
    lose_worker()
    refuse(check_in("bob", AgentProfile(workspace_id="other-workspace")))
    lose_worker()

    returned = check_in("bob", profile)
    assert store.open_operator_questions()[0]["worker_rejoined_at"] == to_iso(frozen_clock())
    with pytest.raises(ConflictError, match="open operator questions"):
        store.set_workflow_status(WorkflowStatus.ACTIVE, "Continue", actor="alice", session="s1")
    store.withdraw_question(question_id, "Bob returned", returned, actor="alice", session="s1")
    answer = store.operator_answer(question_id)
    assert answer["status"] == "withdrawn"
    assert answer["answered"] is None and answer["answer"] is None
    assert answer["settling_event_id"] == returned
    assert store.open_operator_questions() == []
    store.set_workflow_status(WorkflowStatus.ACTIVE, "Retry", actor="alice", session="s1")
    assert store.get_state()["workflow"]["status"] == "active"


class PauseClocks(FakeClock):
    """Independently advance wall and monotonic time without sleeping."""

    def __init__(self) -> None:
        super().__init__()
        self.mono = 100.0

    def monotonic(self) -> float:
        return self.mono

    def step(self, seconds: float, *, monotonic_seconds: float | None = None) -> None:
        self.advance(seconds=seconds)
        self.mono += seconds if monotonic_seconds is None else monotonic_seconds


@pytest.fixture
def pause_store(store: HubStore) -> tuple[HubStore, PauseClocks]:
    store.detect_host_pauses = True
    clocks = PauseClocks()
    store.clock = clocks
    store.monotonic_clock = clocks.monotonic
    store.register_worker("bob", worker_instance_id="bob-1")
    assert store.sweep(180) == []  # Establish the consecutive-sweep baseline.
    return store, clocks


def test_pause_is_durable_and_grants_one_grace_window(
    pause_store: tuple[HubStore, PauseClocks], caplog: pytest.LogCaptureFixture
) -> None:
    store, clocks = pause_store
    task = store.assign_task("bob", "implementer", "Fix", "Work", lease_min=1)
    delivery = store.next_event(lease_s=60)
    assert delivery is not None
    clocks.step(4 * 3600, monotonic_seconds=10)

    with caplog.at_level(logging.WARNING):
        events = store.sweep(180)
    assert [e.kind for e in events] == [EventKind.HOST_PAUSED]
    assert events[0].payload["clock_jump_s"] == 4 * 3600 - 10
    assert events[0].payload["grace_s"] == 180
    assert "Host pause/clock jump detected" in caplog.text
    current_task = store.get_task(task.id)
    current_agent = store.agent_by_name("bob")
    assert current_task is not None and current_task.lease_expires == to_iso(
        clocks.now + timedelta(seconds=50)
    )
    assert current_agent is not None and current_agent.status is AgentStatus.BUSY
    with database(store.path) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM event WHERE kind = 'host_paused'").fetchone()[
                0
            ]
            == 1
        )
    assert store.sweep(180) == []
    pause_delivery = store.next_event()
    assert pause_delivery is not None and pause_delivery.id == events[0].id
    assert store.next_event() is None  # Original delivery still belongs to Alice.
    assert store._earliest_delivery_expires_s() == 180

    clocks.step(179)
    assert store.sweep(180) == []
    assert store.next_event() is None
    clocks.step(1)
    expired = store.sweep(180)
    assert [e.kind for e in expired] == [EventKind.LEASE_EXPIRED, EventKind.AGENT_LOST]
    failed = store.get_task(task.id)
    assert failed is not None and failed.state is TaskState.FAILED
    redelivery = store.next_event()
    assert redelivery is not None and redelivery.id == delivery.id
    assert redelivery.delivery_id != delivery.delivery_id
    assert store.sweep(180) == []


@pytest.mark.parametrize("monotonic_seconds", [10, 600])
def test_heartbeat_during_grace_keeps_worker_and_task_live(
    pause_store: tuple[HubStore, PauseClocks], monotonic_seconds: float
) -> None:
    store, clocks = pause_store
    task = store.assign_task("bob", "implementer", "Fix", "Work", lease_min=1)
    clocks.step(600, monotonic_seconds=monotonic_seconds)
    store.sweep(180)
    for _ in range(6):
        clocks.step(30)
        assert store.heartbeat("bob", "bob-1", task.id)
        assert store.sweep(180) == []
    current_agent = store.agent_by_name("bob")
    current_task = store.get_task(task.id)
    assert current_agent is not None and current_agent.status is AgentStatus.BUSY
    assert current_task is not None and current_task.state is TaskState.SUBMITTED
    assert current_task.lease_expires == to_iso(clocks.now + timedelta(minutes=1))
    clocks.step(60)
    assert [e.kind for e in store.sweep(180)] == [EventKind.LEASE_EXPIRED]
    clocks.step(120)
    assert [e.kind for e in store.sweep(180)] == [EventKind.AGENT_LOST]


def test_pause_offset_preserves_the_active_renewal_cap_across_store_restart(
    pause_store: tuple[HubStore, PauseClocks],
) -> None:
    store, clocks = pause_store
    task = store.assign_task("bob", "implementer", "Fix", "Work", lease_min=1)
    clocks.step(4 * 3600, monotonic_seconds=10)
    store.sweep(180)
    restarted = HubStore(store.path, clock=clocks, monotonic_clock=clocks.monotonic)
    for _ in range(6):
        clocks.step(30)
        assert restarted.heartbeat("bob", "bob-1", task.id, max_task_lease_min=4)
        assert store.sweep(180) == []
    current = store.get_task(task.id)
    assert current is not None
    # Of the four-minute active cap, ten seconds passed before detection and
    # 180 since wake. Only 50 seconds remain, despite the four-hour wall jump.
    assert current.lease_expires == to_iso(clocks.now + timedelta(seconds=50))
    clocks.step(50)
    assert [e.kind for e in store.sweep(180)] == [EventKind.LEASE_EXPIRED]


def test_pause_does_not_extend_already_expired_or_newly_created_tasks(
    pause_store: tuple[HubStore, PauseClocks],
) -> None:
    store, clocks = pause_store
    expired = store.assign_task("bob", "implementer", "Old", "Work", lease_min=-1)
    store.register_worker("charlie", worker_instance_id="charlie-1")
    clocks.step(3600, monotonic_seconds=10)
    fresh = store.assign_task("charlie", "implementer", "New", "Work")
    event = store.sweep(180)[0]
    assert event.payload["shifted_task_leases"] == 0
    for before in (expired, fresh):
        after = store.get_task(before.id)
        assert after is not None and after.lease_expires == before.lease_expires


def test_pause_event_and_lease_shift_roll_back_together(
    pause_store: tuple[HubStore, PauseClocks], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, clocks = pause_store
    task = store.assign_task("bob", "implementer", "Fix", "Work", lease_min=1)
    clocks.step(3600, monotonic_seconds=10)
    original = HubStore._add_event

    def fail_pause(
        self: HubStore,
        connection: Connection,
        kind: EventKind,
        payload: object,
        workflow_id: object = None,
        state: object = None,
    ) -> int:
        if kind is EventKind.HOST_PAUSED:
            raise RuntimeError("injected pause event write failure")
        raise AssertionError("unexpected event")

    monkeypatch.setattr(HubStore, "_add_event", fail_pause)
    with pytest.raises(RuntimeError, match="injected pause event write failure"):
        store.sweep(180)
    current = store.get_task(task.id)
    assert current is not None and current.lease_expires == task.lease_expires
    with database(store.path) as connection:
        assert (
            connection.execute(
                "SELECT lease_clock_shift_s FROM task WHERE id = ?", (task.id,)
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM event WHERE kind = 'host_paused'").fetchone()[
                0
            ]
            == 0
        )
    monkeypatch.setattr(HubStore, "_add_event", original)
    event = store.sweep(180)[0]
    assert event.kind is EventKind.HOST_PAUSED
    assert event.payload["shifted_task_leases"] == 1


@pytest.mark.parametrize("monotonic_seconds,reason", [(10, "clock_jump"), (3600, "sweep_gap")])
def test_inbox_read_before_wake_sweep_does_not_redeliver(
    pause_store: tuple[HubStore, PauseClocks], monotonic_seconds: float, reason: str
) -> None:
    store, clocks = pause_store
    first = store.next_event(lease_s=60)
    assert first is not None
    clocks.step(3600, monotonic_seconds=monotonic_seconds)
    resumed = store.next_event()
    assert resumed is not None and resumed.kind is EventKind.HOST_PAUSED
    assert resumed.payload["reason"] == reason
    assert store.sweep(180) == []
    assert store.next_event() is None
    assert store.heartbeat("bob", "bob-1", None)


def test_normal_sweep_steps_and_small_clock_corrections_do_not_grant_grace(
    pause_store: tuple[HubStore, PauseClocks],
) -> None:
    store, clocks = pause_store
    for _ in range(17):
        clocks.step(10)
        assert store.sweep(180) == []
    clocks.step(10.5, monotonic_seconds=10)
    assert [e.kind for e in store.sweep(180)] == [EventKind.AGENT_LOST]


def test_repeated_pause_restarts_monotonic_grace(
    pause_store: tuple[HubStore, PauseClocks],
) -> None:
    store, clocks = pause_store
    clocks.step(3600, monotonic_seconds=10)
    assert [e.kind for e in store.sweep(180)] == [EventKind.HOST_PAUSED]
    clocks.step(100)
    assert store.sweep(180) == []
    clocks.step(3600, monotonic_seconds=10)
    assert [e.kind for e in store.sweep(180)] == [EventKind.HOST_PAUSED]
    clocks.step(179)
    assert store.sweep(180) == []
    clocks.step(1)
    assert [e.kind for e in store.sweep(180)] == [EventKind.AGENT_LOST]


def test_worker_liveness_across_consecutive_pauses_and_pre_pause_checkin(
    pause_store: tuple[HubStore, PauseClocks],
) -> None:
    """#354, #368: verify store never marks a live worker lost across consecutive
    host pauses, or when its check-in predates the first pause, provided it
    heartbeats during resume grace."""
    store, clocks = pause_store
    lost_after_s = 2.0
    task = store.assign_task("bob", "implementer", "Fix issue", "Instructions", lease_min=10)
    store.register_worker("dan", worker_instance_id="dan-1")
    assert store.sweep(lost_after_s) == []  # Establish baseline with lost_after_s=2.0

    # The five consecutive sweep gaps logged in #354.
    gaps = [10.359, 9.469, 2.625, 9.718, 3.657]
    for gap in gaps:
        clocks.step(gap)
        events = store.sweep(lost_after_s)
        assert [e.kind for e in events] == [EventKind.HOST_PAUSED]
        assert events[0].payload["reason"] == "sweep_gap"
        assert events[0].payload["grace_s"] == lost_after_s

        # Worker heartbeats 0.5 s after detection, inside the 2.0 s grace window.
        clocks.step(0.5)
        assert store.heartbeat("bob", "bob-1", task.id, max_task_lease_min=60)
        assert store.sweep(lost_after_s) == []

    # Step past the last grace window (0.5 s already passed + 1.6 s = 2.1 s > 2.0 s grace).
    # Bob heartbeated 1.6 s ago (< 2.0 s lost_after_s).
    # Dan has been silent since before the first pause (> 35 s).
    clocks.step(1.6)
    events = store.sweep(lost_after_s)
    assert [e.kind for e in events] == [EventKind.AGENT_LOST]
    assert events[0].payload["agent"] == "dan"

    bob = store.agent_by_name("bob")
    assert bob is not None and bob.status == AgentStatus.BUSY

    dan = store.agent_by_name("dan")
    assert dan is not None and dan.status == AgentStatus.LOST


@pytest.mark.parametrize("bad_name", ["Feature.B", "state", "token", "con", "-bob", ""])
def test_join_worker_validates_agent_names_like_hub_names(store: HubStore, bad_name: str) -> None:
    with pytest.raises(ValueError, match="agent name"):
        store.register_worker(bad_name)


def test_standing_roles_enforce_compatible_task_assignments(store: HubStore) -> None:
    store.start_workflow(DEFAULT_GOAL)
    store.register_worker("bob", standing_role="implementer", worker_instance_id="bob-1")
    store.register_worker("charlie", standing_role="reviewer", worker_instance_id="charlie-1")
    store.register_worker("dan", standing_role="worker", worker_instance_id="dan-1")

    with pytest.raises(ValueError, match=r"standing role '?implementer'?"):
        store.assign_task("bob", "reviewer", "Review", "Look", pr_head_sha=HEAD)
    with pytest.raises(ValueError, match=r"standing role '?reviewer'?"):
        store.assign_task("charlie", "implementer", "Impl", "Build")
    with pytest.raises(ValueError, match=r"standing role '?reviewer'?"):
        store.assign_task("charlie", "rebase", "Rebase", "Rebase branch", pr_head_sha=HEAD)

    impl_task = store.assign_task("bob", "implementer", "Impl", "Build")
    store.submit_result(impl_task.id, "bob", TaskState.COMPLETED, "done")
    rebase_task = store.assign_task("bob", "rebase", "Rebase", "Rebase branch", pr_head_sha=HEAD)
    store.submit_result(rebase_task.id, "bob", TaskState.COMPLETED, "done")
    rev_task = store.assign_task("charlie", "reviewer", "Review", "Look", pr_head_sha=HEAD)
    store.submit_result(rev_task.id, "charlie", TaskState.COMPLETED, "done")

    # Standing role 'worker' accepts every task role.
    for task_role in ("implementer", "reviewer", "rebase"):
        head = None if task_role == "implementer" else HEAD
        task = store.assign_task("dan", task_role, f"Task {task_role}", "Do work", pr_head_sha=head)
        store.submit_result(task.id, "dan", TaskState.COMPLETED, "done")


def test_takeover_supersedes_old_instance_and_reattaches_live_task(store: HubStore) -> None:
    store.start_workflow(DEFAULT_GOAL)
    store.register_worker("bob", CLAUDE, standing_role="implementer", worker_instance_id="bob-1")
    _ = store.next_event()
    task = store.assign_task(
        "bob", "implementer", "IMPLEMENT for #238", "Implement join", pr_head_sha=HEAD
    )
    assert task.state is TaskState.SUBMITTED

    # Without takeover, a second live instance gets 409 DuplicateAgentError.
    with pytest.raises(DuplicateAgentError, match=r"(?i)takeover=true"):
        store.register_worker(
            "bob", CLAUDE, standing_role="implementer", worker_instance_id="bob-2"
        )

    # With takeover=True, the new instance supersedes bob-1 and reattaches the held task.
    agent = store.register_worker(
        "bob",
        CLAUDE,
        standing_role="implementer",
        worker_instance_id="bob-2",
        takeover=True,
    )
    assert agent.worker_instance_id == "bob-2"
    assert agent.status is AgentStatus.BUSY
    assert agent.current_task_id == task.id
    reattached = agent.reattached_task
    assert reattached is not None
    assert reattached["task_id"] == task.id
    assert reattached["role"] == "implementer"
    assert reattached["title"] == "IMPLEMENT for #238"
    assert reattached["instructions"] == "Implement join"
    assert reattached["pr_head_sha"] == HEAD
    assert reattached["state"] == "working"

    # The task is still working with the same task ID, and no AGENT_LOST event was queued.
    current_task = store.get_task(task.id)
    assert current_task is not None and current_task.state is TaskState.WORKING
    event = store.next_event()
    assert event is not None and event.kind is EventKind.AGENT_CHECKED_IN
    assert event.payload["takeover"] is True
    assert event.payload["reattached_task_id"] == task.id
    assert store.next_event() is None

    # The old instance's heartbeats are ignored; the new instance's heartbeats are accepted.
    assert store.heartbeat("bob", "bob-1", task.id) is False
    assert store.heartbeat("bob", "bob-2", task.id) is True


CODEX = AgentProfile(
    harness="codex",
    harness_version="6.1.0",
    provider="openai",
    model="gpt-6.1-sol",
    model_source=ModelSource.ENV,
    capabilities=("python",),
)


def _claimant(
    path: str | None, *, workspace_id: str | None = None, explicit: bool = False
) -> Claimant:
    return Claimant(bridge_path=path, bridge_workspace_id=workspace_id, explicit=explicit)


def _held_worktree(store: HubStore, tmp_path: Path) -> tuple[Path, str]:
    """Register bob in a worktree holding an open task, and return both ids."""

    store.start_workflow(DEFAULT_GOAL)
    path = tmp_path / "wt" / "bob"
    path.mkdir(parents=True)
    store.register_worker(
        "bob",
        CODEX,
        standing_role="implementer",
        worker_instance_id="bob-1",
        workspace_path=str(path),
        workspace_kind="worktree",
    )
    store.next_event()
    task = store.assign_task("bob", "implementer", "IMPLEMENT for #510", "Implement the gate")
    return path, task.id


def test_claimant_workspace_mismatch_refuses_and_names_only_workspace(
    store: HubStore, tmp_path: Path
) -> None:
    path, task_id = _held_worktree(store, tmp_path)
    before = store.agent_by_name("bob")
    assert before is not None

    with pytest.raises(TakeoverRefusedError) as excinfo:
        store.register_worker(
            "bob",
            CODEX,
            standing_role="implementer",
            worker_instance_id="bob-2",
            takeover=True,
            workspace_path=str(path),
            workspace_kind="worktree",
            claimant=_claimant(str(tmp_path / "elsewhere")),
        )
    text = str(excinfo.value)
    assert text.startswith("takeover refused:")
    assert text.endswith(TAKEOVER_REFUSED_REMEDY)
    assert "workspace:" in text
    for field in ("harness:", "provider:", "model:"):
        assert field not in text
    assert store.agent_by_name("bob") == before
    held_task = store.get_task(task_id)
    assert held_task is not None
    assert held_task.state is TaskState.SUBMITTED


def test_claimant_missing_bridge_path_is_a_worktree_mismatch(
    store: HubStore, tmp_path: Path
) -> None:
    path, _ = _held_worktree(store, tmp_path)
    with pytest.raises(TakeoverRefusedError, match="workspace:"):
        store.register_worker(
            "bob",
            CODEX,
            standing_role="implementer",
            worker_instance_id="bob-2",
            takeover=True,
            workspace_path=str(path),
            workspace_kind="worktree",
            claimant=_claimant(None),
        )


@pytest.mark.parametrize(
    ("incoming", "field"),
    [
        (replace(CODEX, harness="opencode"), "harness"),
        (replace(CODEX, provider="deepseek"), "provider"),
        (replace(CODEX, model="opencode-go/deepseek-v4.1-flash"), "model"),
    ],
)
def test_claimant_profile_mismatch_refuses(
    store: HubStore, tmp_path: Path, incoming: AgentProfile, field: str
) -> None:
    path, task_id = _held_worktree(store, tmp_path)
    before = store.agent_by_name("bob")
    assert before is not None

    with pytest.raises(TakeoverRefusedError) as excinfo:
        store.register_worker(
            "bob",
            incoming,
            standing_role="implementer",
            worker_instance_id="bob-2",
            takeover=True,
            workspace_path=str(path),
            workspace_kind="worktree",
            claimant=_claimant(str(path)),
        )
    text = str(excinfo.value)
    assert f"{field}:" in text
    assert "workspace:" not in text
    assert store.agent_by_name("bob") == before
    held_task = store.get_task(task_id)
    assert held_task is not None
    assert held_task.state is TaskState.SUBMITTED


def test_claimant_ignores_harness_version_effort_and_capabilities(
    store: HubStore, tmp_path: Path
) -> None:
    path, task_id = _held_worktree(store, tmp_path)
    incoming = replace(
        CODEX,
        harness_version="9.9.9",
        effort="high",
        effort_source=ModelSource.ENV,
        capabilities=("rust",),
        declared_model="something-else",
    )
    agent = store.register_worker(
        "bob",
        incoming,
        standing_role="implementer",
        worker_instance_id="bob-2",
        takeover=True,
        workspace_path=str(path),
        workspace_kind="worktree",
        claimant=_claimant(str(path)),
    )
    assert agent.worker_instance_id == "bob-2"
    assert agent.current_task_id == task_id
    assert agent.reattached_task is not None


def test_claimant_model_difference_needs_env_source_on_both_sides(
    store: HubStore, tmp_path: Path
) -> None:
    store.start_workflow(DEFAULT_GOAL)
    path = tmp_path / "wt" / "bob"
    path.mkdir(parents=True)
    declared = replace(CODEX, model_source=ModelSource.DECLARED)
    store.register_worker(
        "bob",
        declared,
        standing_role="implementer",
        worker_instance_id="bob-1",
        workspace_path=str(path),
        workspace_kind="worktree",
    )
    store.assign_task("bob", "implementer", "IMPLEMENT for #510", "Implement the gate")

    # Row source is `declared`, so a different incoming model is not a mismatch.
    agent = store.register_worker(
        "bob",
        replace(CODEX, model="other", model_source=ModelSource.ENV),
        standing_role="implementer",
        worker_instance_id="bob-2",
        takeover=True,
        workspace_path=str(path),
        workspace_kind="worktree",
        claimant=_claimant(str(path)),
    )
    assert agent.worker_instance_id == "bob-2"


def test_claimant_declared_model_difference_is_accepted(store: HubStore, tmp_path: Path) -> None:
    path, _ = _held_worktree(store, tmp_path)
    # Row model_source is `env`; an incoming `declared` source skips the gate.
    agent = store.register_worker(
        "bob",
        replace(CODEX, model="other", model_source=ModelSource.DECLARED),
        standing_role="implementer",
        worker_instance_id="bob-2",
        takeover=True,
        workspace_path=str(path),
        workspace_kind="worktree",
        claimant=_claimant(str(path)),
    )
    assert agent.worker_instance_id == "bob-2"


def test_claimant_clone_requires_matching_workspace_id(store: HubStore) -> None:
    store.start_workflow(DEFAULT_GOAL)
    store.register_worker(
        "bob",
        replace(CODEX, workspace_id="clone-1"),
        standing_role="implementer",
        worker_instance_id="bob-1",
        workspace_path="/clone/bob",
        workspace_kind="clone",
    )
    store.assign_task("bob", "implementer", "IMPLEMENT for #510", "Implement the gate")

    with pytest.raises(TakeoverRefusedError, match="workspace:"):
        store.register_worker(
            "bob",
            replace(CODEX, workspace_id="clone-2"),
            standing_role="implementer",
            worker_instance_id="bob-2",
            takeover=True,
            workspace_path="/clone/bob",
            workspace_kind="clone",
            claimant=_claimant("/clone/bob", workspace_id="clone-2", explicit=True),
        )

    # A clone row is defined by an explicit HUB_WORKSPACE, so a claimant that
    # did not name one is not in that clone even with a matching id.
    with pytest.raises(TakeoverRefusedError, match="workspace:"):
        store.register_worker(
            "bob",
            replace(CODEX, workspace_id="clone-1"),
            standing_role="implementer",
            worker_instance_id="bob-2b",
            takeover=True,
            workspace_path="/clone/bob",
            workspace_kind="clone",
            claimant=_claimant("/clone/bob", workspace_id="clone-1", explicit=False),
        )

    agent = store.register_worker(
        "bob",
        replace(CODEX, workspace_id="clone-1"),
        standing_role="implementer",
        worker_instance_id="bob-3",
        takeover=True,
        workspace_path="/clone/bob",
        workspace_kind="clone",
        claimant=_claimant("/clone/bob", workspace_id="clone-1", explicit=True),
    )
    assert agent.worker_instance_id == "bob-3"


def test_claimant_gate_covers_join_after_detach_without_takeover(
    store: HubStore, tmp_path: Path
) -> None:
    path, task_id = _held_worktree(store, tmp_path)
    assert store.detach("bob", "bob-1") is True

    with pytest.raises(TakeoverRefusedError):
        store.register_worker(
            "bob",
            replace(CODEX, harness="opencode", provider="deepseek"),
            standing_role="implementer",
            worker_instance_id="bob-2",
            workspace_path=str(path),
            workspace_kind="worktree",
            claimant=_claimant(str(tmp_path / "elsewhere")),
        )

    agent = store.register_worker(
        "bob",
        CODEX,
        standing_role="implementer",
        worker_instance_id="bob-3",
        workspace_path=str(path),
        workspace_kind="worktree",
        claimant=_claimant(str(path)),
    )
    assert agent.worker_instance_id == "bob-3"
    assert agent.current_task_id == task_id


def test_claimant_none_keeps_legacy_join_worker_ungated(store: HubStore, tmp_path: Path) -> None:
    path, _ = _held_worktree(store, tmp_path)
    agent = store.register_worker(
        "bob",
        replace(CODEX, harness="opencode", provider="deepseek"),
        standing_role="implementer",
        worker_instance_id="bob-2",
        takeover=True,
        workspace_path=str(path),
        workspace_kind="worktree",
    )
    assert agent.worker_instance_id == "bob-2"


def _run_id_format(run_id: str) -> bool:
    import re

    return bool(re.fullmatch(r"\d{8}_[0-9a-f]{8}", run_id))


def test_run_identity_has_unique_run_ids_and_statement(tmp_path: Path) -> None:
    """M2 Step 3: every workflow gets a `<YYYYMMDD>_<8 hex>` run_id and statement."""

    from agent_hub.database import database as db_conn

    path = tmp_path / "run-id.db"
    initialize_database(path)
    store = HubStore(path)
    first = store.start_workflow("First run")
    state = store.get_state()
    assert state["workflow"] is not None
    first_run_id = state["workflow"]["run_id"]
    assert _run_id_format(first_run_id)
    assert state["workflow"]["statement_sha256"] is not None
    assert state["run_id"] == first_run_id
    with db_conn(path) as connection:
        row = connection.execute(
            "SELECT run_id, statement_sha256 FROM workflow WHERE id = ?", (first,)
        ).fetchone()
        assert row["run_id"] == first_run_id
        assert row["statement_sha256"] is not None
        srow = connection.execute(
            "SELECT sha256, size, source FROM statement WHERE sha256 = ?",
            (row["statement_sha256"],),
        ).fetchone()
        assert srow is not None and srow["sha256"] == row["statement_sha256"]
    # Second run after done gets a new run_id.
    finish_run(store, "Done", actor="alice", session=None)
    second = store.start_workflow("Second run")
    assert second != first
    second_state = store.get_state()
    assert second_state["workflow"] is not None
    second_run_id = second_state["workflow"]["run_id"]
    assert _run_id_format(second_run_id) and second_run_id != first_run_id


def test_sequential_queue_second_starts_after_first_done(tmp_path: Path) -> None:
    """Two statements queued; the second starts only after the first is done."""

    path = tmp_path / "queue.db"
    initialize_database(path)
    store = HubStore(path)
    first = store.start_workflow("First statement")
    assert store.get_state()["workflow"]["id"] == first
    assert store.get_state()["workflow"]["status"] == "active"
    second = store.start_workflow("Second statement")
    assert second != first
    state = store.get_state()
    # Live stays first; second is queued.
    assert state["workflow"]["id"] == first
    assert len(state["queue"]) == 1 and state["queue"][0]["workflow_id"] == second
    # A third while live + queued exist is refused with conflict.
    with pytest.raises(ConflictError):
        store.start_workflow("Third statement")
    # Completing the first activates the second.
    finish_run(store, "Done", actor="alice", session=None)
    after = store.get_state()
    assert after["workflow"] is not None and after["workflow"]["id"] == second
    assert after["workflow"]["status"] == "active"
    assert after["queue"] == []
    assert after["previous_run"] is not None
    assert after["previous_run"]["run_id"] != after["workflow"]["run_id"]


def test_backward_clock_previous_run_uses_insertion_order(tmp_path: Path) -> None:
    """#209: run ordering is durable insertion order, not wall-clock `created`.

    Deterministic reproduction from the issue: First at T, Second at T-1s
    (backward step), Third at T+1s. `previous_run` must be Second, and that
    order survives a hub restart (rowid is durable).
    """

    path = tmp_path / "backward-clock.db"
    initialize_database(path)
    clock = FakeClock()
    store = HubStore(path, clock=clock)
    store.start_workflow("First")
    first_run_id = store.get_state()["run_id"]
    finish_run(store, "Done", actor="alice", session=None)
    # Backward step: Second is created with an earlier wall-clock time.
    clock.now -= timedelta(seconds=1)
    store.start_workflow("Second")
    second_run_id = store.get_state()["run_id"]
    assert second_run_id != first_run_id
    finish_run(store, "Done", actor="alice", session=None)
    # The most recent done run is Second by insertion, not First by timestamp.
    state = store.get_state()
    assert state["workflow"] is not None and state["workflow"]["run_id"] == second_run_id
    assert state["previous_run"] is not None
    assert state["previous_run"]["run_id"] == first_run_id
    assert state["previous_run"]["goal"] == "First"
    clock.advance(seconds=2)
    store.start_workflow("Third")
    live = store.get_state()
    assert live["workflow"] is not None and live["workflow"]["goal"] == "Third"
    assert live["previous_run"] is not None
    assert live["previous_run"]["run_id"] == second_run_id
    assert live["previous_run"]["goal"] == "Second"
    # Restart preserves insertion order: still Second, not First.
    restarted = HubStore(path, clock=clock)
    after = restarted.get_state()
    assert after["workflow"] is not None and after["workflow"]["goal"] == "Third"
    assert after["previous_run"] is not None
    assert after["previous_run"]["run_id"] == second_run_id
    assert after["previous_run"]["goal"] == "Second"


def test_backward_clock_task_order_uses_insertion_order(tmp_path: Path) -> None:
    """#209: task orderings use insertion order when `created` steps backwards."""

    path = tmp_path / "backward-clock-tasks.db"
    initialize_database(path)
    clock = FakeClock()
    store = HubStore(path, clock=clock)
    store.start_workflow("Task order run")
    store.register_worker("bob")
    store.register_worker("charlie")
    first = store.assign_task("bob", "implementer", "First task", "Do first")
    clock.now -= timedelta(seconds=1)
    second = store.assign_task("charlie", "implementer", "Second task", "Do second")
    tasks = store.tasks()
    assert [task.id for task in tasks] == [first.id, second.id]
    state = store.get_state()
    assert [task["id"] for task in state["tasks"]] == [first.id, second.id]


def test_backward_clock_live_queued_order_uses_insertion_order(tmp_path: Path) -> None:
    """#209 (r1-4): live stays live when a queued run has an earlier timestamp."""

    path = tmp_path / "backward-clock-queue.db"
    initialize_database(path)
    clock = FakeClock()
    store = HubStore(path, clock=clock)
    first = store.start_workflow("Live run")
    assert store.get_state()["workflow"]["id"] == first
    # Backward step: the queued run is created with an earlier wall-clock time.
    clock.now -= timedelta(seconds=1)
    second = store.start_workflow("Queued run")
    state = store.get_state()
    assert state["workflow"] is not None and state["workflow"]["id"] == first
    assert len(state["queue"]) == 1 and state["queue"][0]["workflow_id"] == second
    # Completing the live run activates the queued one by insertion order.
    finish_run(store, "Done", actor="alice", session=None)
    after = store.get_state()
    assert after["workflow"] is not None and after["workflow"]["id"] == second
    assert after["previous_run"] is not None
    assert after["previous_run"]["workflow_id"] == first


def test_manifest_written_at_start_and_completed_at_done(tmp_path: Path) -> None:
    """Manifest is written at start and completed at done; restart keeps valid JSON."""

    import json

    path = tmp_path / "hub.db"
    initialize_database(path)
    store = HubStore(path)
    workflow_id = store.start_workflow("Manifest run")
    run_id = store.get_state()["workflow"]["run_id"]
    manifest_path = tmp_path / "runs" / run_id / "manifest.json"
    assert manifest_path.is_file()
    first = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert first["run_id"] == run_id and first["workflow_id"] == workflow_id
    assert first["status"] in ("active", "queued")
    assert first["completed"] is None
    assert first["agents"] == []
    # Restart: a new store on the same path sees the same run and valid JSON.
    restarted = HubStore(path)
    assert restarted.get_state()["workflow"]["run_id"] == run_id
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["run_id"] == run_id
    # Give the run a task, an agent and a PR result so the end fields populate.
    worker_path = r"D:\worker checkout\bob"
    restarted.register_worker(
        "bob",
        AgentProfile(harness="codex", model="gpt-6-sol"),
        workspace_kind="clone",
        workspace_path=worker_path,
    )
    task = restarted.assign_task("bob", "implementer", "Build", "Do work")
    restarted.submit_result(
        task.id,
        "bob",
        {
            "outcome": "completed",
            "summary": "done",
            "pr_url": "https://github.com/octo/sandbox/pull/7",
            "head_sha": "a" * 40,
        },
    )
    finish_run(restarted, "Done", actor="alice", session=None)
    completed = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert completed["status"] == "done" and completed["run_id"] == run_id
    assert completed["completed"] is not None
    assert completed["pr_url"] == "https://github.com/octo/sandbox/pull/7"
    assert completed["approved_sha"] == DELIVERY_HEAD
    assert completed["merged_sha"] == DELIVERY_MERGED
    (worker,) = completed["agents"]
    assert worker["name"] == "bob"
    assert worker["workspace_kind"] == "clone" and worker["workspace_path"] == worker_path


def test_manifest_records_robomate_source_and_guide_digests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#814: the manifest names the hub code and the exact served guides."""

    import hashlib

    from agent_hub.guides import guide_response

    path = tmp_path / "hub.db"
    initialize_database(path)
    guides = tmp_path / "guides"
    guides.mkdir()
    (guides / "worker.md").write_text("# Worker\n", encoding="utf-8", newline="\n")
    (guides / "implementer.md").write_text("# Implementer\n", encoding="utf-8", newline="\n")
    forge = guides / "forge"
    forge.mkdir()
    (forge / "github.md").write_text("# GitHub\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(store_module, "_robomate_source", lambda: ("a" * 40, "/src/robomate", True))
    store = HubStore(path, guides_dir=guides, guides_source="editable")
    store.start_workflow("Manifest sources")
    run_id = store.get_state()["workflow"]["run_id"]
    manifest = json.loads((tmp_path / "runs" / run_id / "manifest.json").read_text())

    assert manifest["git_revision"] == "a" * 40
    expected_digests = {
        role: hashlib.sha256(bytes(guide_response(guides, role, forge="github").body)).hexdigest()
        for role in ("implementer", "worker")
    }
    assert manifest["robomate"] == {
        "version": manifest["robomate_version"],
        "revision": "a" * 40,
        "path": "/src/robomate",
        "dirty": True,
        "guides": {
            "path": str(guides),
            "source": "editable",
            "digests": expected_digests,
        },
    }


def test_done_manifest_keeps_the_sources_recorded_at_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#814: the done rewrite keeps the served snapshot, not post-run files."""

    path = tmp_path / "hub.db"
    initialize_database(path)
    guides = tmp_path / "guides"
    guides.mkdir()
    (guides / "worker.md").write_text("# Worker\n", encoding="utf-8", newline="\n")
    forge = guides / "forge"
    forge.mkdir()
    (forge / "github.md").write_text("# GitHub\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(store_module, "_robomate_source", lambda: ("a" * 40, "/src", False))
    store = HubStore(path, guides_dir=guides, guides_source="editable")
    store.start_workflow("Manifest snapshot")
    run_id = store.get_state()["workflow"]["run_id"]
    manifest_path = tmp_path / "runs" / run_id / "manifest.json"
    started = json.loads(manifest_path.read_text())

    (guides / "worker.md").write_text("# Changed after start\n", encoding="utf-8", newline="\n")
    finish_run(store, "Done", actor="alice", session=None)

    done = json.loads(manifest_path.read_text())
    assert done["robomate"] == started["robomate"]
    assert done["git_revision"] == started["git_revision"] == "a" * 40
    assert done["status"] == "done"


def test_a_status_failure_keeps_the_revision_and_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#814 r1-2: a failed `git status` leaves `dirty` unknown, not the revision."""

    root = tmp_path / "robomate"
    store_path = root / "packages" / "hub" / "src" / "agent_hub" / "store.py"
    store_path.parent.mkdir(parents=True)
    store_path.write_text("", encoding="utf-8")
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    (root / ".git").mkdir()
    calls: list[tuple[list[str], dict[str, object]]] = []

    class FakeSubprocess:
        DEVNULL = subprocess.DEVNULL

        @staticmethod
        def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append((argv, kwargs))
            if "rev-parse" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="a" * 40 + "\n", stderr="")
            raise subprocess.TimeoutExpired(argv, 5)

    monkeypatch.setattr(store_module, "__file__", str(store_path))
    monkeypatch.setattr(store_module, "subprocess", FakeSubprocess)
    monkeypatch.setattr(store_module, "source_revision", lambda _: "a" * 40)
    monkeypatch.setattr(store_module, "_GIT_REVISION", None)
    monkeypatch.setattr(store_module, "_GIT_REVISION_PATH", None)
    monkeypatch.setattr(store_module, "_GIT_REVISION_DIRTY", None)

    assert store_module._robomate_source() == ("a" * 40, str(root), None)
    assert calls[0][1]["stdin"] is subprocess.DEVNULL
    assert calls[0][1]["encoding"] == "utf-8"


def test_manifest_records_each_agents_bridge_source(tmp_path: Path) -> None:
    """#814: each agent's manifest entry says where its bridge ran from."""

    path = tmp_path / "hub.db"
    initialize_database(path)
    store = HubStore(path)
    store.start_workflow("Manifest bridge source")
    run_id = store.get_state()["workflow"]["run_id"]
    alice_source = {
        "version": "0.1.0",
        "checkout": "/bridge/alice",
        "revision": "c" * 40,
        "dirty": True,
    }
    store.join_orchestrator("alice", "session-1", AgentProfile(), bridge_source=alice_source)
    source = {
        "version": "0.1.0",
        "checkout": "/bridge/robomate",
        "revision": "b" * 40,
        "dirty": False,
    }
    store.register_worker("bob", bridge_source=source)
    task = store.assign_task("bob", "implementer", "Build", "Do work")
    store.submit_result(
        task.id,
        "bob",
        {
            "outcome": "completed",
            "summary": "done",
            "pr_url": "https://github.com/octo/sandbox/pull/7",
            "head_sha": "a" * 40,
        },
    )
    finish_run(store, "Done", actor="alice", session=None)

    manifest = json.loads((tmp_path / "runs" / run_id / "manifest.json").read_text())

    (worker,) = manifest["agents"]
    assert worker["bridge"] == source
    assert manifest["bridges"] == {"alice": alice_source, "bob": source}


def test_on_done_release_vs_standby(tmp_path: Path) -> None:
    """on_done release frees workers when the queue is empty; standby keeps them."""

    for on_done, expect_released in (("release", True), ("standby", False)):
        path = tmp_path / f"on-done-{on_done}.db"
        initialize_database(path)
        store = HubStore(path)
        store.start_workflow("Policy run", {"on_done": on_done})
        store.register_worker("bob")
        bob = store.agent_by_name("bob")
        assert bob is not None
        assert bob.status is AgentStatus.IDLE
        finish_run(store, "Done", actor="alice", session=None)
        bob = store.agent_by_name("bob")
        assert bob is not None
        if expect_released:
            assert bob.status is AgentStatus.RELEASED
        else:
            assert bob.status is AgentStatus.IDLE
    # With a queued run waiting, even release keeps workers for the next run.
    path = tmp_path / "on-done-queued.db"
    initialize_database(path)
    store = HubStore(path)
    store.start_workflow("First", {"on_done": "release"})
    store.register_worker("bob")
    store.start_workflow("Second")
    finish_run(store, "Done", actor="alice", session=None)
    bob = store.agent_by_name("bob")
    assert bob is not None
    assert bob.status is AgentStatus.IDLE
    assert store.get_state()["workflow"]["goal"] == "Second"


def test_assignments_carry_run_id(tmp_path: Path) -> None:
    """Assignments carry the run_id so agents can cite it."""

    path = tmp_path / "assign-run-id.db"
    initialize_database(path)
    store = HubStore(path)
    store.start_workflow("Run with task")
    store.register_worker("bob")
    task = store.assign_task("bob", "implementer", "Build", "Do work")
    assert task.run_id is not None
    assert task.run_id == store.get_state()["workflow"]["run_id"]
    assert task.statement_sha256 == store.get_state()["workflow"]["statement_sha256"]


def test_new_run_clears_stale_releases(tmp_path: Path) -> None:
    """A new live run stops returning releases to returning workers (r1-1)."""

    path = tmp_path / "stale-release.db"
    initialize_database(path)
    store = HubStore(path)
    store.start_workflow("Run one")
    store.register_worker("bob", worker_instance_id="bob-1")
    # Default on_done=release with an empty queue releases bob at done.
    finish_run(store, "Done", actor="alice", session=None)
    bob = store.agent_by_name("bob")
    assert bob is not None
    assert bob.status is AgentStatus.RELEASED
    # A new run becomes live; the stale release must not stick.
    store.start_workflow("Run two")
    store.register_worker("bob", worker_instance_id="bob-2")
    agent = store.agent_by_name("bob")
    assert agent is not None and agent.status is AgentStatus.IDLE
    task = store.assign_task("bob", "implementer", "Build", "Do work")
    claimed = store._claim_assignment("bob")
    assert isinstance(claimed, TaskRecord)
    assert claimed.id == task.id


def test_get_statement_returns_bytes_verbatim_and_unknown_is_not_found(tmp_path: Path) -> None:
    """M2 Step 4: stored bytes/SHA equal file's; CRLF preserved; unknown is NotFound."""

    from agent_hub.database import initialize_database
    from agent_hub.store import HubStore, NotFoundError

    path = tmp_path / "stmt.db"
    initialize_database(path)
    store = HubStore(path)
    text = "Fix the typo in README.\r\n"
    store.start_workflow(text, source="submit:file")
    state = store.get_state()
    sha = state["workflow"]["statement_sha256"]
    import hashlib

    assert sha == hashlib.sha256(text.encode("utf-8")).hexdigest()
    got = store.get_statement(sha)
    assert got["statement"] == text
    assert got["sha256"] == sha
    assert got["size"] == len(text.encode("utf-8"))
    with pytest.raises(NotFoundError, match="use statement_sha256 from the assignment"):
        store.get_statement("0" * 64)
    with pytest.raises(ValueError, match="copy statement_sha256 from the assignment"):
        store.get_statement("wrong-sha")


def test_corrupt_statement_explains_how_to_report_it(store: HubStore) -> None:
    queued = store.start_workflow("Work to queue")
    sha = store.get_workflow(queued)["statement_sha256"]
    with database(store.path) as connection:
        connection.execute("UPDATE statement SET bytes = ? WHERE sha256 = ?", (b"\xff", sha))
    with pytest.raises(ValueError, match="report this internal error to the operator"):
        store.get_statement(sha)


def test_get_workflow_returns_row_and_unknown_is_not_found(tmp_path: Path) -> None:
    """#291 r2-2: get_workflow reads the created row; unknown is NotFound."""

    path = tmp_path / "wf.db"
    initialize_database(path)
    store = HubStore(path)
    workflow_id = store.start_workflow("Do work", source="submit:file")
    got = store.get_workflow(workflow_id)
    assert got["id"] == workflow_id
    assert got["run_id"]
    assert got["statement_sha256"]
    assert got["status"] in ("active", "queued")
    with pytest.raises(NotFoundError):
        store.get_workflow("no-such-id")


def test_store_statement_over_cap_is_refused(tmp_path: Path) -> None:
    """M2 Step 4: statement over 12 KiB cap refuses with cap in message."""

    from agent_hub.database import initialize_database
    from agent_hub.store import HubStore, PayloadTooLargeError
    from agent_hub_common import MAX_STATEMENT_BYTES

    path = tmp_path / "cap.db"
    initialize_database(path)
    store = HubStore(path)
    big = "x" * (MAX_STATEMENT_BYTES + 1)
    with pytest.raises(PayloadTooLargeError) as exc_info:
        store.start_workflow(big, source="submit:file")
    assert str(MAX_STATEMENT_BYTES) in str(exc_info.value)
    assert "Shorten" in str(exc_info.value) or "shorten" in str(exc_info.value).lower()


def test_chat_path_rejects_unresolved_allow_no_ci_auto(tmp_path: Path) -> None:
    """r1-2: chat initialize/start must not store unresolved 'auto' (merge reads bool)."""

    from agent_hub.database import initialize_database
    from agent_hub.store import HubStore, InvalidPolicyError

    path = tmp_path / "auto.db"
    initialize_database(path)
    store = HubStore(path)
    with pytest.raises(InvalidPolicyError, match="auto"):
        store.start_workflow("goal text", {"allow_no_ci": "auto"})
    with pytest.raises(InvalidPolicyError, match="auto"):
        store.start_workflow("statement text", {"allow_no_ci": "auto"})
    # Explicit bools still store.
    wid = store.start_workflow("statement text", {"allow_no_ci": True})
    assert wid


@pytest.mark.parametrize("entry", ["start", "promote"])
def test_stale_release_requires_join_worker_on_each_live_run_path(
    tmp_path: Path, entry: str
) -> None:
    clock = FakeClock()
    store = HubStore(tmp_path / "release.db", clock=clock)
    initialize_database(store.path)
    store.start_workflow("First", {"on_done": "release"})
    store.register_worker("bob", worker_instance_id="old")
    finish_run(store, "Done", actor="alice", session=None)
    if entry == "start":
        store.start_workflow("Second")
    else:
        # The old released worker remains absent while other workers run.
        store.start_workflow("Intervening")
        # Exercise a released row at the promotion itself, as when Alice
        # releases an absent worker while the intervening run is active.
        store.release_agent("bob")
        store.register_worker("charlie")
        store.start_workflow("Second")
        finish_run(store, "Done", actor="alice", session=None)
        charlie = store.agent_by_name("charlie")
        assert charlie is not None and charlie.status is AgentStatus.IDLE
        store.assign_task("charlie", "implementer", "Build", "Do work")
    bob = next(a for a in store.get_state()["agents"] if a["name"] == "bob")
    assert bob["status"] == "lost"
    bob_status = next(a for a in store.status_summary()["agents"] if a["name"] == "bob")
    assert bob_status["status"] == "lost" and not bob_status["alive"]
    with pytest.raises(ConflictError, match="must check in again before it can be given work"):
        store.assign_task("bob", "implementer", "Build", "Do work")
    clock.advance(seconds=61)
    if entry == "promote":
        charlie = store.agent_by_name("charlie")
        assert charlie is not None
        store.heartbeat("charlie", charlie.worker_instance_id, None)
    store.sweep(lost_after_s=60)
    with database(store.path) as connection:
        assert (
            connection.execute("SELECT count(*) FROM event WHERE kind = 'agent_lost'").fetchone()[0]
            == 0
        )
        assert (
            connection.execute("SELECT count(*) FROM task WHERE state = 'failed'").fetchone()[0]
            == 0
        )
    store.register_worker("bob", worker_instance_id="new")
    bob = store.agent_by_name("bob")
    assert bob is not None and bob.status is AgentStatus.IDLE
    task = store.assign_task("bob", "implementer", "Build", "Do work")
    claimed = store._claim_assignment("bob")
    assert isinstance(claimed, TaskRecord)
    assert claimed.id == task.id


@pytest.mark.parametrize("queued", [False, True])
def test_joined_workers_remain_assignable_between_runs(tmp_path: Path, queued: bool) -> None:
    path = tmp_path / "joined.db"
    initialize_database(path)
    store = HubStore(path)
    store.start_workflow("First", {"on_done": "release" if queued else "standby"})
    store.register_worker("bob", worker_instance_id="same")
    if queued:
        store.start_workflow("Second")
    finish_run(store, "Done", actor="alice", session=None)
    if not queued:
        store.start_workflow("Second")
    bob = store.agent_by_name("bob")
    assert bob is not None and bob.status is AgentStatus.IDLE
    task = store.assign_task("bob", "implementer", "Build", "Do work")
    claimed = store._claim_assignment("bob")
    assert isinstance(claimed, TaskRecord)
    assert claimed.id == task.id


async def test_held_working_task_is_redelivered_with_flag(store: HubStore) -> None:
    """#326: a worker that lost track gets its held task back, not a timeout."""

    agent = store.register_worker("bob")
    task_id = assign(store)
    claimed = await store.await_assignment(agent.context_id, 2.0)
    assert isinstance(claimed, TaskRecord)
    assert claimed.id == task_id
    assert claimed.already_held is False
    before = store.get_task(task_id)
    assert before is not None

    redelivered = await store.await_assignment(agent.context_id, 0.05)
    assert isinstance(redelivered, TaskRecord)
    assert redelivered.id == task_id
    assert redelivered.already_held is True
    assert redelivered.state is TaskState.WORKING
    # No state or lease change on redelivery: the heartbeat still owns renewal.
    after = store.get_task(task_id)
    assert after is not None
    assert after.state is TaskState.WORKING
    assert after.lease_expires == before.lease_expires


async def test_held_input_required_task_is_redelivered(store: HubStore) -> None:
    """#326: a parked question is also an open held task worth returning."""

    agent = store.register_worker("bob")
    task_id = assign(store)
    claimed = await store.await_assignment(agent.context_id, 2.0)
    assert isinstance(claimed, TaskRecord)
    assert claimed.id == task_id
    store.open_question(task_id, "bob", "Which base?", "q-1")

    redelivered = await store.await_assignment(agent.context_id, 0.05)
    assert isinstance(redelivered, TaskRecord)
    assert redelivered.id == task_id
    assert redelivered.already_held is True
    assert redelivered.state is TaskState.INPUT_REQUIRED


async def test_released_worker_gets_release_despite_held_task(store: HubStore) -> None:
    """#326: release outranks redelivery."""

    agent = store.register_worker("bob")
    task_id = assign(store)
    claimed = await store.await_assignment(agent.context_id, 2.0)
    assert isinstance(claimed, TaskRecord)
    assert claimed.id == task_id
    store.release_agent("bob")

    assert await store.await_assignment(agent.context_id, 0.05) == Released(agent="bob")


def _complete_then_hold(store: HubStore, first_title: str = "First") -> tuple[str, str]:
    """Complete one task, then hold a second: the #326 lost-track shape."""

    store.register_worker("bob")
    first_id = store.assign_task("bob", "implementer", first_title, "Do first").id
    store._claim_assignment("bob")
    store.submit_result(first_id, "bob", TaskState.COMPLETED, "first done")
    second_id = store.assign_task("bob", "implementer", "Second", "Do second").id
    store._claim_assignment("bob")
    return first_id, second_id


def test_report_progress_on_finished_names_held_task(store: HubStore) -> None:
    first_id, second_id = _complete_then_hold(store)
    with pytest.raises(ConflictError) as exc_info:
        store.record_progress(first_id, "bob", "late note")
    message = str(exc_info.value)
    assert "already completed" in message
    assert second_id in message
    assert "Second" in message
    assert "use that task_id" in message


def test_report_progress_on_finished_without_held_points_to_await(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    store._claim_assignment("bob")
    store.submit_result(task_id, "bob", TaskState.COMPLETED, "done")
    with pytest.raises(ConflictError) as exc_info:
        store.record_progress(task_id, "bob", "late note")
    message = str(exc_info.value)
    assert "already completed" in message
    assert "hold no open task" in message
    assert "await_assignment" in message


def test_submit_result_on_finished_names_held_task(store: HubStore) -> None:
    first_id, second_id = _complete_then_hold(store)
    with pytest.raises(ConflictError) as exc_info:
        store.submit_result(first_id, "bob", TaskState.COMPLETED, "again")
    message = str(exc_info.value)
    assert "already completed" in message
    assert second_id in message
    assert "use that task_id" in message


def test_submit_result_on_finished_without_held_points_to_await(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    store._claim_assignment("bob")
    store.submit_result(task_id, "bob", TaskState.COMPLETED, "done")
    with pytest.raises(ConflictError) as exc_info:
        store.submit_result(task_id, "bob", TaskState.COMPLETED, "again")
    message = str(exc_info.value)
    assert "hold no open task" in message
    assert "await_assignment" in message


def test_ask_orchestrator_on_finished_names_held_task(store: HubStore) -> None:
    first_id, second_id = _complete_then_hold(store)
    with pytest.raises(ConflictError) as exc_info:
        store.open_question(first_id, "bob", "late question?", "q-9")
    message = str(exc_info.value)
    assert "already completed" in message
    assert second_id in message
    assert "use that task_id" in message


def test_ask_orchestrator_on_finished_without_held_points_to_await(store: HubStore) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    store._claim_assignment("bob")
    store.submit_result(task_id, "bob", TaskState.COMPLETED, "done")
    with pytest.raises(ConflictError) as exc_info:
        store.open_question(task_id, "bob", "late question?", "q-9")
    assert "await_assignment" in str(exc_info.value)


def test_finished_task_error_names_only_the_callers_task(store: HubStore) -> None:
    """#326: never list other workers' tasks in a finished-task error."""

    store.register_worker("bob")
    store.register_worker("charlie")
    bob_task = store.assign_task("bob", "implementer", "Bob work", "Do it").id
    store._claim_assignment("bob")
    store.submit_result(bob_task, "bob", TaskState.COMPLETED, "bob done")
    charlie_task = store.assign_task("charlie", "implementer", "Charlie work", "Do it").id
    store._claim_assignment("charlie")
    with pytest.raises(ConflictError) as exc_info:
        store.record_progress(bob_task, "bob", "late note")
    message = str(exc_info.value)
    assert "await_assignment" in message
    assert charlie_task not in message
    assert "Charlie work" not in message


async def test_repeated_assignment_paces_until_deadline(
    store: HubStore, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repeat waits the whole requested hold, then returns a reminder (#434)."""
    agent = store.register_worker("bob")
    task_id = assign(store)
    await store.await_assignment(agent.context_id, LIVENESS_S)
    first = await store.await_assignment(agent.context_id, LIVENESS_S)
    assert isinstance(first, TaskRecord) and first.already_held
    before = store.get_task(task_id)
    # Holds normally use real monotonic time (testing-time-and-waits.md).
    # Drive this deadline explicitly and wake the subscription after advancing.
    monkeypatch.setattr(store_module, "monotonic", frozen_clock.monotonic)
    polls = []
    original_claim = HubStore._claim_assignment

    def counted_claim(
        self: HubStore, name: str
    ) -> TaskRecord | Released | dict[str, object] | None:
        polls.append(name)
        return original_claim(self, name)

    monkeypatch.setattr(HubStore, "_claim_assignment", counted_claim)
    pending = asyncio.create_task(store.await_assignment(agent.context_id, 100))
    key = context_key(agent.context_id)
    await wait_until(lambda: store.signals.waiting(key), "repeat hold subscription")
    assert not pending.done()
    after = len(polls)
    frozen_clock.advance(99)
    store.signals.notify(key)
    await wait_until(lambda: len(polls) > after, "repeat rechecked before deadline")
    assert not pending.done()
    frozen_clock.advance(1)
    store.signals.notify(key)
    result = await asyncio.wait_for(pending, LIVENESS_S)
    assert isinstance(result, TaskRecord) and result.id == task_id and result.already_held
    assert store.get_task(task_id) == before
    evidence = store.assess_activity()["agents"]["bob"]
    assert evidence["redelivery_count"] == 2
    assert not evidence["stalled"]
    assert store.get_state()["agents"][0]["redelivery_count"] == 2
    with database(store.path) as connection:
        payloads = [
            json.loads(row[0]) for row in connection.execute("SELECT payload_json FROM event")
        ]
    diagnostics = [p for p in payloads if p.get("diagnostic") == "repeated_assignment"]
    assert len(diagnostics) == 1 and diagnostics[0]["task_id"] == task_id


@pytest.mark.parametrize(
    "action", ["release", "cancel", "question", "reply", "roundtrip", "finish", "lost"]
)
async def test_repeated_assignment_wakes_on_change(
    store: HubStore, action: str, frozen_clock: FrozenClock
) -> None:
    agent = store.register_worker("bob")
    task_id = assign(store)
    await store.await_assignment(agent.context_id, LIVENESS_S)
    question_id = None
    if action == "reply":
        question_id = store.open_question(task_id, "bob", "Which base?", "q1")
    await store.await_assignment(agent.context_id, LIVENESS_S)
    pending = asyncio.create_task(store.await_assignment(agent.context_id, LIVENESS_S))
    await wait_until(lambda: store.signals.waiting(context_key(agent.context_id)), "repeat hold")
    assert not pending.done()
    if action == "lost":
        frozen_clock.advance(181)
        store.sweep(180)
    elif action == "release":
        store.release_agent("bob")
    elif action == "cancel":
        store.cancel_task(task_id)
    elif action == "question":
        store.open_question(task_id, "bob", "Which base?", "q1")
    elif action == "roundtrip":
        question_id = store.open_question(task_id, "bob", "Which base?", "q1")
        store.reply(task_id, "main", question_id)
    elif action == "reply":
        assert question_id is not None
        store.reply(task_id, "main", question_id)
    else:
        store.submit_result(
            task_id,
            "bob",
            {"outcome": "blocked", "summary": "Need input", "blocker": "Operator decision"},
        )
    result = await asyncio.wait_for(pending, LIVENESS_S)
    if action == "release":
        assert result == Released(agent="bob")
    elif action in ("cancel", "finish", "lost"):
        assert result is None
    else:
        assert isinstance(result, TaskRecord)
        assert result.state == (
            TaskState.WORKING if action in ("reply", "roundtrip") else TaskState.INPUT_REQUIRED
        )
    if action in ("release", "cancel", "finish", "lost"):
        assert "redelivery_count" not in store.assess_activity()["agents"]["bob"]


async def test_terminal_rollback_preserves_worker_diagnostics(
    store: HubStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """r1-2: failed terminal writes cannot erase the in-memory evidence."""
    agent = store.register_worker("bob")
    task_id = assign(store)
    await store.await_assignment(agent.context_id, 0)
    await store.await_assignment(agent.context_id, 0)
    await store.await_assignment(agent.context_id, 0)
    store.record_failed_task_call(agent)
    before = store.assess_activity()["agents"]["bob"]
    original_database = database

    @contextmanager
    def rollback(path: Path) -> Iterator[Connection]:
        with original_database(path) as connection:
            yield connection
            raise RuntimeError("simulated terminal transaction rollback")

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "database", rollback)
        with pytest.raises(RuntimeError, match="simulated terminal transaction rollback"):
            store.cancel_task(task_id)
    assert store.assess_activity()["agents"]["bob"] == before
    held = store.get_task(task_id)
    assert held is not None and held.state == TaskState.WORKING
    store.cancel_task(task_id)
    evidence = store.assess_activity()["agents"]["bob"]
    assert "redelivery_count" not in evidence
    assert "failed_task_call_count" not in evidence


def test_pre_change_short_commits_still_read_back(store: HubStore) -> None:
    """#371: rows stored before commits validation still load via get_state/get_task.

    The read path returns the stored JSON verbatim without re-validating it as
    ImplementerResult, so a short SHA stored before the change keeps reading.
    """
    store.register_worker("bob")
    task_id = assign(store)
    short_result = {
        "outcome": "completed",
        "pr_url": "https://github.com/org/repo/pull/1",
        "head_sha": "0123456789abcdef0123456789abcdef01234567",
        "commits": ["a29763c"],
        "summary": "stored before #371",
    }
    with database(store.path) as connection:
        connection.execute(
            "UPDATE task SET state = 'completed', result_json = ? WHERE id = ?",
            (json.dumps(short_result), task_id),
        )
    task = store.get_task(task_id)
    assert task is not None and task.result is not None
    assert task.result["commits"] == ["a29763c"]
    # Compact get_state drops stored result lists (#1059); full=True is verbatim.
    state = store.get_state(full=True)
    assert state["tasks"][0]["result"]["commits"] == ["a29763c"]


def test_pre_change_duplicate_findings_still_read_back(store: HubStore) -> None:
    """#478: rows stored before duplicate validation still load via get_state/get_task.

    The read path returns the stored JSON verbatim without re-validating it as
    ReviewerResult, so the duplicate r1-1 stored by run 20261111_8b63f8c6 keeps reading.
    """
    store.register_worker("bob")
    sha = "0123456789abcdef0123456789abcdef01234567"
    task_id = store.assign_task("bob", "reviewer", "Review", "Review it", pr_head_sha=sha).id
    dup_result = {
        "verdict": "changes_requested",
        "reviewed_head_sha": sha,
        "blocking_findings": [
            {"id": "r1-1", "text": "First"},
            {"id": "r1-1", "text": "duplicate-guard"},
        ],
        "summary": "stored before #478",
    }
    with database(store.path) as connection:
        connection.execute(
            "UPDATE task SET state = 'completed', result_json = ? WHERE id = ?",
            (json.dumps(dup_result), task_id),
        )
    task = store.get_task(task_id)
    assert task is not None and task.result is not None
    assert task.result["blocking_findings"] == dup_result["blocking_findings"]
    # Compact get_state drops stored result lists (#1059); full=True is verbatim.
    state = store.get_state(full=True)
    assert state["tasks"][0]["result"]["blocking_findings"] == dup_result["blocking_findings"]


def test_get_state_compact_completed_tasks_match_full(store: HubStore) -> None:
    """#1059: compact get_state trims terminal tasks; full restores them.

    Equivalence: every non-task field and every open task is identical, a
    terminal task keeps its identity and outcome fields, and full=True
    returns the stored task summary verbatim.
    """
    store.register_worker("bob")
    done_id = assign(store)
    store.submit_result(
        done_id,
        "bob",
        {
            "outcome": "completed",
            "pr_url": "https://github.com/org/repo/pull/1",
            "head_sha": HEAD,
            "commits": [HEAD],
            "tests": [{"command": "pytest tests/test_store.py", "status": "passed"}],
            "summary": "Implemented it.",
        },
    )
    open_id = assign(store)
    compact = store.get_state()
    full = store.get_state(full=True)
    for key in ("workflow", "agents", "queue", "previous_run", "run_id"):
        assert compact[key] == full[key]
    by_id = {task["id"]: task for task in full["tasks"]}
    compact_by_id = {task["id"]: task for task in compact["tasks"]}
    # Open tasks are never trimmed.
    assert compact_by_id[open_id] == by_id[open_id]
    trimmed = compact_by_id[done_id]
    assert trimmed["state"] == "completed"
    assert trimmed["assignee"] == "bob"
    assert trimmed["role"] == "implementer"
    assert trimmed["result"]["outcome"] == "completed"
    assert trimmed["result"]["head_sha"] == HEAD
    # Title stays: the orchestrator guide matches/scans task titles before
    # every assign_task (r1-2).
    assert trimmed["title"] == by_id[done_id]["title"]
    for dropped in (
        "workflow_id",
        "lease_expires",
        "lease_duration_s",
        "created",
        "updated",
        "run_id",
        "statement_sha256",
        "branch",
        "start_from",
        "closeout_context",
    ):
        assert dropped not in trimmed
    # Stored lists, pr_url (workflow.pr_url carries it) and the typed summary
    # (in the acked task_completed event) are full-only.
    for dropped in ("commits", "tests", "pr_url", "summary"):
        assert dropped not in trimmed["result"]
    assert by_id[done_id]["result"]["commits"] == [HEAD]
    assert by_id[done_id]["result"]["tests"][0]["command"] == "pytest tests/test_store.py"
    assert "instructions" not in trimmed and "instructions" not in by_id[done_id]


def test_get_state_compact_covers_reviewer_blocked_canceled_and_finished_run(
    store: HubStore,
) -> None:
    """#1059 r1-4: compact keeps each result type's outcome fields.

    Removing verdict/reviewed_head_sha/review_url/blocker/status from the
    compact projection, or disabling compaction for the most recent
    terminal run, fails this test.
    """
    store.register_worker("bob")
    store.register_worker("charlie")
    review_id = store.assign_task(
        "charlie", "reviewer", "Review #1", "Review it", pr_head_sha=HEAD
    ).id
    store.submit_result(
        review_id,
        "charlie",
        {
            "verdict": "changes_requested",
            "pr_url": "https://github.com/org/repo/pull/1",
            "review_url": "https://github.com/org/repo/pull/1#pullrequestreview-9",
            "reviewed_head_sha": HEAD,
            "blocking_findings": [{"id": "r1-1", "text": "Broken thing"}],
            "nonblocking_findings": [],
            "summary": "Needs changes.",
        },
    )
    blocked_id = assign(store)
    store.submit_result(
        blocked_id,
        "bob",
        {"outcome": "blocked", "blocker": "Waiting on the forge.", "summary": "Blocked."},
    )
    canceled_id = assign(store)
    store.set_task_state(canceled_id, TaskState.CANCELED, "No longer needed.")
    compact = {task["id"]: task for task in store.get_state()["tasks"]}
    full = {task["id"]: task for task in store.get_state(full=True)["tasks"]}
    assert compact[review_id]["result"] == {
        "verdict": "changes_requested",
        "reviewed_head_sha": HEAD,
        "review_url": "https://github.com/org/repo/pull/1#pullrequestreview-9",
    }
    assert full[review_id]["result"]["blocking_findings"][0]["text"] == "Broken thing"
    assert compact[blocked_id]["result"] == {
        "outcome": "blocked",
        "blocker": "Waiting on the forge.",
    }
    assert compact[canceled_id]["result"] == {
        "status": "canceled",
        "summary": "No longer needed.",
    }
    for task_id in (review_id, blocked_id, canceled_id):
        assert compact[task_id]["title"] == full[task_id]["title"]
        assert "workflow_id" not in compact[task_id]

    # Finished run: get_state falls back to the most recent terminal
    # workflow, whose tasks are compacted too (full=True restores).
    finish_run(store, "Done", actor="alice", session=None)
    finished = {task["id"]: task for task in store.get_state()["tasks"]}
    finished_full = {task["id"]: task for task in store.get_state(full=True)["tasks"]}
    assert finished[blocked_id]["result"] == {
        "outcome": "blocked",
        "blocker": "Waiting on the forge.",
    }
    assert finished[blocked_id]["title"] == finished_full[blocked_id]["title"]
    assert "workflow_id" not in finished[blocked_id]
    assert finished_full[blocked_id]["result"]["summary"] == "Blocked."


@pytest.mark.parametrize("finish", ["result", "loss"])
async def test_reply_hold_wakes_when_task_finishes(
    store: HubStore, frozen_clock: FrozenClock, finish: str
) -> None:
    store.register_worker("bob")
    task_id = assign(store)
    question = store.open_question(task_id, "bob", "Which base?", "q-long")
    pending = asyncio.create_task(store.await_reply(task_id, question, 1800))
    await wait_until(lambda: store.signals.waiting(task_key(task_id)), "reply hold")
    if finish == "result":
        store.submit_result(
            task_id,
            "bob",
            {"outcome": "blocked", "summary": "Need input", "blocker": "Operator decision"},
        )
    else:
        frozen_clock.advance(181)
        store.sweep(180)
    try:
        await wait_until(pending.done, "terminal task wakes reply hold")
        assert await pending is None
    finally:
        pending.cancel()


async def test_takeover_fences_already_held_assignment_wait(store: HubStore) -> None:
    agent = store.register_worker("bob", worker_instance_id="old")
    pending = asyncio.create_task(store.await_assignment(agent.context_id, 1800))
    await wait_until(lambda: store.signals.waiting(context_key(agent.context_id)), "old hold")
    store.register_worker("bob", worker_instance_id="new", takeover=True)
    try:
        await wait_until(pending.done, "superseded assignment hold ends")
        with pytest.raises(ConflictError, match="superseded"):
            await pending
    finally:
        pending.cancel()


async def test_takeover_fences_already_held_reply_wait(store: HubStore) -> None:
    store.register_worker("bob", worker_instance_id="old")
    task_id = assign(store)
    question = store.open_question(task_id, "bob", "Which base?", "q-takeover")
    pending = asyncio.create_task(
        store.await_reply(task_id, question, 1800, worker_instance_id="old")
    )
    await wait_until(lambda: store.signals.waiting(task_key(task_id)), "old reply hold")
    store.register_worker("bob", worker_instance_id="new", takeover=True)
    try:
        await wait_until(pending.done, "superseded reply hold ends")
        with pytest.raises(ConflictError, match="superseded"):
            await pending
    finally:
        pending.cancel()


def _gate_report(pr_url: str, head: str) -> GateReport:
    return GateReport(
        pr_url=pr_url,
        pr_state=PrState.OPEN,
        expected_head_sha=head,
        current_head_sha=head,
        head_matches=True,
        ci=CiStatus.PENDING,
        checks=[Check("test", "pending", ""), Check("windows", "pending", "")],
        base_ref="main",
        base_sha="b" * 40,
        main_sha="c" * 40,
        base_behind_main=False,
        mergeable=Mergeable.CLEAN,
        merge_state_status="CLEAN",
    )


def test_status_summary_projects_run_activity_notes_and_latest_gate_reading(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    """#653: the operator headline's facts are additive; no migration is needed."""

    path = tmp_path / "hub.db"
    initialize_database(path)
    store = HubStore(path)
    frozen_clock.install(store)
    store.start_workflow(
        "Address issue `RoboNater/robomate#653` and deliver it.", source="submit:stdin"
    )
    store.register_worker("bob", CLAUDE)
    task = store.assign_task("bob", "implementer", "IMPLEMENT", "secret instructions")
    note = "ansi \x1b[2J, CR \r, NUL \x00, then a long tail " + "x" * 400
    store.record_progress(task.id, "bob", note)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "bob.jsonl").write_text("{}\n", encoding="utf-8")
    head = "a" * 40
    pr = "https://github.com/RoboNater/robomate/pull/653"
    store.record_gate_reading(pr, head, report=_gate_report(pr, head), elapsed_s=0)
    frozen_clock.advance(90)

    summary = store.status_summary()

    run = summary["run"]
    assert run["issue"] == "653"
    assert run["statement_source"] == "submit:stdin"
    assert run["pr_url"] == pr
    assert run["head_sha"] == head
    assert run["age_s"] == pytest.approx(90, abs=1)
    assert run["current_task"] == {
        "id": task.id,
        "role": "implementer",
        "assignee": "bob",
        "state": "submitted",
        "head_sha": None,
        "review_round": None,
    }
    assert run["last_task"] is None
    assert run["review_rounds_used"] == 0
    gate = summary["gate"]
    assert gate is not None
    assert gate["ci"] == "pending"
    assert [check["name"] for check in gate["checks"]] == ["test", "windows"]
    assert gate["pr_url"] == pr
    assert gate["head_matches"] is True and gate["base_behind_main"] is False
    assert gate["mergeable"] == "clean" and gate["merge_state_status"] == "CLEAN"
    assert gate["age_s"] == pytest.approx(90, abs=1)
    bob = next(agent for agent in summary["agents"] if agent["name"] == "bob")
    assert bob["current_task_role"] == "implementer"
    assert bob["latest_note"] == note
    assert bob["last_progress_at"] is not None
    assert bob["last_progress_age_s"] == pytest.approx(90, abs=1)
    # Terminal display gets escapes, never the raw control bytes.
    assert "\x1b" not in bob["latest_note_escaped"]
    assert "\x00" not in bob["latest_note_escaped"]
    assert "\\u001b" in bob["latest_note_escaped"]
    assert bob["session_log"] == str(sessions / "bob.jsonl")


def test_status_summary_includes_the_hub_named_run_branch(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    """#671: status carries the run branch for a read-only PR lookup."""

    path = tmp_path / "hub.db"
    initialize_database(path)
    store = HubStore(path, hub_name="hub")
    frozen_clock.install(store)
    store.start_workflow(
        "Address issue `RoboNater/robomate#671` and deliver it.", source="submit:stdin"
    )
    store.register_worker("bob")
    store.assign_task("bob", "implementer", "IMPLEMENT", "Do it")

    run = store.status_summary()["run"]
    assert run.get("branch") == "robomate/hub/bob/671"
    assert run["pr_url"] is None


def test_status_summary_reports_no_gate_reading_and_only_progress_notes(store: HubStore) -> None:
    """#653: a question is never the note, and a run with no gate reading says so."""

    store.register_worker("bob")
    task = store.assign_task("bob", "implementer", "Fix", "Do it")
    store.record_progress(task.id, "bob", "the progress note")
    store.open_question(task.id, "bob", "secret question", "q653")

    summary = store.status_summary()

    assert summary["gate"] is None
    bob = next(agent for agent in summary["agents"] if agent["name"] == "bob")
    assert bob["latest_note"] == "the progress note"
    assert "secret question" not in str(summary)


def test_status_summary_names_the_current_review_round_and_last_terminal_task(
    store: HubStore,
) -> None:
    """#653: the step is the open task's role and round, else the last terminal task."""

    from agent_hub_common import (
        Finding,
        ImplementerOutcome,
        ImplementerResult,
        ReviewerResult,
        ReviewerVerdict,
    )

    head = "a" * 40
    pr = "https://github.com/RoboNater/robomate/pull/653"
    store.register_worker("bob")
    store.register_worker("charlie", AgentProfile(harness="codex"))
    implement = store.assign_task("bob", "implementer", "IMPLEMENT", "Do it")
    store.submit_result(
        implement.id,
        "bob",
        ImplementerResult(
            outcome=ImplementerOutcome.COMPLETED, pr_url=pr, head_sha=head, summary="PR open"
        ),
    )
    first = store.assign_task("charlie", "reviewer", "REVIEW", "Review it", pr_head_sha=head)
    store.submit_result(
        first.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.CHANGES_REQUESTED,
            pr_url=pr,
            reviewed_head_sha=head,
            blocking_findings=[Finding(id="r1-1", text="Fix it")],
            summary="Changes requested",
        ),
    )
    current = store.assign_task("charlie", "reviewer", "REVIEW", "Review again", pr_head_sha=head)

    summary = store.status_summary()
    assert summary["run"]["review_rounds_used"] == 1
    assert summary["run"]["current_task"]["id"] == current.id
    assert summary["run"]["current_task"]["role"] == "reviewer"
    assert summary["run"]["current_task"]["review_round"] == 2
    # The delivery binding stores the PR key case-folded, as it always has.
    assert summary["run"]["pr_url"] == pr.lower()
    assert summary["run"]["head_sha"] == head

    store.submit_result(
        current.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.APPROVED,
            pr_url=pr,
            reviewed_head_sha=head,
            summary="Approved",
        ),
    )
    summary = store.status_summary()
    assert summary["run"]["current_task"] is None
    assert summary["run"]["last_task"]["role"] == "reviewer"
    assert summary["run"]["last_task"]["state"] == "completed"
    assert summary["run"]["approved_sha"] == head


def _row_workflow_id(store: HubStore, table: str, row_id: int) -> str | None:
    with database(store.path) as connection:
        row = connection.execute(
            f"SELECT workflow_id FROM {table} WHERE id = ?", (row_id,)
        ).fetchone()
        return None if row is None or row["workflow_id"] is None else str(row["workflow_id"])


def test_writer_attribution_covers_every_insertion_path(store: HubStore) -> None:
    """M4 Step 6a (#723): every writer names its workflow; hub-level stays NULL."""

    workflow_id = store.get_state()["workflow"]["id"]
    store.register_worker("bob")
    with database(store.path) as connection:
        checkin_msg = connection.execute(
            "SELECT workflow_id FROM message WHERE task_id IS NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert checkin_msg["workflow_id"] == workflow_id
        checkin_event = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'agent_checked_in' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert checkin_event["workflow_id"] == workflow_id

    task = store.assign_task("bob", "implementer", "Build", "Do work")
    with database(store.path) as connection:
        msg = connection.execute(
            "SELECT workflow_id FROM message WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task.id,),
        ).fetchone()
        assert msg["workflow_id"] == workflow_id

    store.record_progress(task.id, "bob", "working")
    with database(store.path) as connection:
        assert (
            connection.execute(
                "SELECT workflow_id FROM event WHERE kind = 'task_progress'"
                " ORDER BY id DESC LIMIT 1"
            ).fetchone()["workflow_id"]
            == workflow_id
        )

    qid = store.open_question(task.id, "bob", "Need input?", "q1")
    with database(store.path) as connection:
        assert (
            connection.execute(
                "SELECT workflow_id FROM event WHERE kind = 'worker_question'"
                " ORDER BY id DESC LIMIT 1"
            ).fetchone()["workflow_id"]
            == workflow_id
        )

    assert store.reply(task.id, "Proceed", qid) is True
    with database(store.path) as connection:
        reply = connection.execute(
            "SELECT workflow_id FROM message WHERE task_id = ? AND direction = 'from_alice'"
            " ORDER BY id DESC LIMIT 1",
            (task.id,),
        ).fetchone()
        assert reply["workflow_id"] == workflow_id

    store.submit_result(task.id, "bob", TaskState.COMPLETED, summary="Done")
    with database(store.path) as connection:
        assert (
            connection.execute(
                "SELECT workflow_id FROM event WHERE kind = 'task_completed'"
                " ORDER BY id DESC LIMIT 1"
            ).fetchone()["workflow_id"]
            == workflow_id
        )

    decision_id = store.log_decision("Chose X", "Because Y", actor="alice", session=None)
    assert _row_workflow_id(store, "decision", decision_id) == workflow_id

    # Terminal transition retains its own workflow even when it activates the queue.
    store.register_worker("charlie")
    queued_id = store.start_workflow("Second run", policy={})
    from delivery_support import finish_run as _finish_for_writer

    _finish_for_writer(store, "Done", actor="alice", session=None)
    with database(store.path) as connection:
        done_decision = connection.execute(
            "SELECT workflow_id FROM decision WHERE summary = 'Done' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        # The done decision belongs to the finished run, not the newly active one.
        live = store.get_state()["workflow"]["id"]
        assert live == queued_id
        assert done_decision["workflow_id"] != live

    # Event records expose workflow/run additively: drain, probe, lease.
    while True:
        pending = store.lease_next_event()
        if pending is None:
            break
        assert pending.workflow_id is not None or pending.kind.value == "host_paused"
        if pending.workflow_id is not None:
            assert pending.run_id is not None
        store.ack_event(pending.delivery_id)
    with database(store.path) as connection:
        run_id = connection.execute(
            "SELECT run_id FROM workflow WHERE id = ?", (queued_id,)
        ).fetchone()["run_id"]
    probe = store.append_event(EventKind.TASK_PROGRESS, {"note": "probe"}, workflow_id=queued_id)
    leased = store.lease_next_event()
    assert leased is not None
    assert leased.id == probe.id
    assert leased.workflow_id == queued_id
    assert leased.run_id == run_id


def test_taskless_messages_need_live_run_for_attribution(tmp_path: Path) -> None:
    """Taskless run messages land in the correct run; hub-only stays NULL."""

    path = tmp_path / "taskless.db"
    initialize_database(path)
    lonely = HubStore(path)
    lonely.register_worker("solo")
    with database(path) as connection:
        assert (
            connection.execute("SELECT workflow_id FROM message WHERE task_id IS NULL").fetchone()[
                "workflow_id"
            ]
            is None
        )
        assert (
            connection.execute(
                "SELECT workflow_id FROM event WHERE kind = 'agent_checked_in'"
            ).fetchone()["workflow_id"]
            is None
        )
    lonely.start_workflow("First")
    lonely.register_worker("bob")
    with database(path) as connection:
        rows = connection.execute(
            "SELECT workflow_id FROM message WHERE task_id IS NULL ORDER BY id"
        ).fetchall()
        assert rows[-1]["workflow_id"] is not None


def test_old_question_answer_after_new_run_keeps_old_workflow(store: HubStore) -> None:
    """Answering an old question after a new run starts attributes to the old run."""

    store.register_worker("bob")
    store.assign_task("bob", "implementer", "Build", "Do work")
    qid = store.ask_user("Merge?", None, actor="alice", session="s1")
    old_workflow = store.get_state()["workflow"]["id"]
    # Queue a new run while the old question is still open; the answer lands
    # after the queued run's creation but must still attribute to the old run,
    # never silently to whatever workflow is live now.
    queued_id = store.start_workflow("Second run")
    assert queued_id != old_workflow
    result = store.answer_operator_question(qid, "yes")
    assert result["question_id"] == qid
    with database(store.path) as connection:
        event = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'user_answered' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert event["workflow_id"] == old_workflow


def test_source_event_attribution_rejects_other_run_and_recorded(store: HubStore) -> None:
    """Terminal/other-run and hub-only recorded events cannot source new work."""

    store.register_worker("bob")
    task = store.assign_task("bob", "implementer", "Build", "Do work")
    store.submit_result(task.id, "bob", TaskState.COMPLETED, summary="Done")
    with database(store.path) as connection:
        completed_event = connection.execute(
            "SELECT id, workflow_id FROM event WHERE kind = 'task_completed'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
    from delivery_support import finish_run as _finish

    _finish(store, "Done", actor="alice", session=None)
    store.start_workflow("Next")
    store.register_worker("bob", worker_instance_id="bob-2")
    with pytest.raises(ConflictError, match="another run"):
        store.assign_task(
            "bob", "implementer", "Build", "Do work", source_event_id=completed_event["id"]
        )
    recorded = store.append_event(
        EventKind.AGENT_RELEASED,
        {"agent": "bob", "released_by": "alice"},
        workflow_id=None,
        state=__import__("agent_hub_common", fromlist=["EventState"]).EventState.RECORDED,
    )
    with pytest.raises(ConflictError, match="hub-only"):
        store.assign_task("bob", "implementer", "Build", "Do work", source_event_id=recorded.id)


def test_operator_notice_upserts_one_and_clears_without_touching_workflow(
    store: HubStore,
) -> None:
    """#1160: warning notices update one row, stay off the workflow, and clear."""

    workflow_id = store.get_state()["workflow"]["id"]
    first = store.raise_operator_notice(
        workflow_id,
        "bob",
        "fast_exit",
        exit_code=1,
        last_harness_error="You've hit your session limit",
        attempts=2,
        next_retry_at="2026-09-11T12:30:00+00:00",
    )
    assert first["agent"] == "bob" and first["exit_code"] == 1
    assert first["last_harness_error"] == "You've hit your session limit"
    assert first["attempts"] == 2 and first["next_retry_at"] == "2026-09-11T12:30:00+00:00"
    assert store.get_state()["workflow"]["status"] == "active"
    assert store.open_operator_questions() == []
    summary = store.status_summary()
    assert summary["workflow"]["status"] == "active"
    assert [notice["id"] for notice in summary["operator_notices"]] == [first["id"]]
    assert [notice["id"] for notice in store.open_operator_notices()] == [first["id"]]

    updated = store.raise_operator_notice(
        workflow_id,
        "bob",
        "fast_exit",
        exit_code=1,
        last_harness_error="still limited",
        attempts=3,
        next_retry_at="2026-09-11T12:35:00+00:00",
    )
    assert updated["id"] == first["id"] and updated["attempts"] == 3
    assert updated["last_harness_error"] == "still limited"
    assert len(store.status_summary()["operator_notices"]) == 1

    cleared = store.clear_operator_notice(workflow_id, "bob", "fast_exit")
    assert cleared["cleared"] is True and cleared["notice_ids"] == [first["id"]]
    with database(store.path) as connection:
        row = connection.execute(
            "SELECT cleared, cleared_reason FROM operator_notice WHERE id = ?",
            (first["id"],),
        ).fetchone()
    assert row["cleared"] is not None and row["cleared_reason"] == "recovered"
    assert store.status_summary()["operator_notices"] == []
    assert store.get_state()["workflow"]["status"] == "active"
    assert store.clear_operator_notice(workflow_id, "bob", "fast_exit")["cleared"] is False


def test_operator_notice_refuses_a_non_live_workflow(store: HubStore) -> None:
    workflow_id = store.get_state()["workflow"]["id"]
    with database(store.path) as connection:
        connection.execute("UPDATE workflow SET status = 'done' WHERE id = ?", (workflow_id,))
    with pytest.raises(ConflictError, match="is not live"):
        store.raise_operator_notice(
            workflow_id,
            "bob",
            "fast_exit",
            exit_code=1,
            last_harness_error="limit",
            attempts=2,
            next_retry_at="2026-09-11T12:30:00+00:00",
        )


def test_open_operator_notices_only_returns_the_live_workflow(store: HubStore) -> None:
    """#1160 r1-2: a finished run's notice never lingers into status or inbox."""

    workflow_id = store.get_state()["workflow"]["id"]
    raised = store.raise_operator_notice(
        workflow_id,
        "bob",
        "fast_exit",
        exit_code=1,
        last_harness_error="limit",
        attempts=2,
        next_retry_at="2026-09-11T12:30:00+00:00",
    )
    assert [notice["id"] for notice in store.open_operator_notices()] == [raised["id"]]
    assert [notice["id"] for notice in store.open_operator_notices(workflow_id)] == [raised["id"]]
    with database(store.path) as connection:
        connection.execute("UPDATE workflow SET status = 'done' WHERE id = ?", (workflow_id,))
    assert store.open_operator_notices() == []
    assert store.open_operator_notices(workflow_id) == []
    assert store.status_summary()["operator_notices"] == []


def test_agent_released_record_from_release_agent(store: HubStore) -> None:
    """Exactly one run-attributed recorded row per changed agent; none twice."""

    store.register_worker("bob")
    store.register_worker("charlie")
    workflow_id = store.get_state()["workflow"]["id"]
    store.release_agent("bob", actor="alice")
    with database(store.path) as connection:
        rows = connection.execute(
            "SELECT kind, state, workflow_id, payload_json FROM event"
            " WHERE kind = 'agent_released' ORDER BY id"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["state"] == "recorded"
        assert rows[0]["workflow_id"] == workflow_id
        import json as _json

        payload = _json.loads(rows[0]["payload_json"])
        assert set(payload.keys()) == {"agent", "released_by"}
        assert payload == {"agent": "bob", "released_by": "alice"}
        # Distinct from the closeout missing reason the same transaction maintains.
        missing = connection.execute(
            "SELECT missing_reason FROM closeout_expected WHERE workflow_id = ? AND author = ?",
            (workflow_id, "bob"),
        ).fetchone()
        # No collection requested, so no expected row; the release itself is stored.
        assert missing is None or missing["missing_reason"] in (None, "agent_released")
    # Already released writes nothing.
    store.release_agent("bob", actor="alice")
    with database(store.path) as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM event WHERE kind = 'agent_released'"
            ).fetchone()[0]
            == 1
        )


def test_agent_released_record_from_done_sweep(tmp_path: Path) -> None:
    """on_done: release writes one recorded row per changed agent."""

    path = tmp_path / "sweep.db"
    initialize_database(path)
    sweep_store = HubStore(path)
    sweep_store.start_workflow("Run")
    sweep_store.register_worker("bob")
    sweep_store.register_worker("charlie")
    workflow_id = sweep_store.get_state()["workflow"]["id"]
    from delivery_support import finish_run as _finish

    _finish(sweep_store, "Done", actor="alice", session=None)
    with database(path) as connection:
        rows = connection.execute(
            "SELECT payload_json, state, workflow_id FROM event"
            " WHERE kind = 'agent_released' ORDER BY id"
        ).fetchall()
        assert len(rows) == 2
        for row in rows:
            assert row["state"] == "recorded"
            assert row["workflow_id"] == workflow_id
            import json as _json

            payload = _json.loads(row["payload_json"])
            assert set(payload.keys()) == {"agent", "released_by"}
            assert payload["released_by"] == "done policy"
        agents = {_json.loads(r["payload_json"])["agent"] for r in rows}
        assert agents == {"bob", "charlie"}


def test_agent_released_no_live_run_is_hub_scoped(tmp_path: Path) -> None:
    """A release with no live run stores NULL and stays hub-scoped."""

    path = tmp_path / "hubscoped.db"
    initialize_database(path)
    lonely = HubStore(path)
    lonely.register_worker("bob")
    lonely.release_agent("bob", actor="alice")
    with database(path) as connection:
        row = connection.execute(
            "SELECT workflow_id, state FROM event WHERE kind = 'agent_released'"
        ).fetchone()
        assert row["workflow_id"] is None
        assert row["state"] == "recorded"


def test_recorded_state_is_never_leased_delivered_or_acked(store: HubStore) -> None:
    """The delivery lease never selects recorded rows; ack is a no-op."""

    from agent_hub_common import EventState as _State

    # Drain any queued rows from fixture setup so the recorded row stands alone.
    while True:
        pending = store.lease_next_event()
        if pending is None:
            break
        store.ack_event(pending.delivery_id)
    assert store.pending_events() == 0
    with database(store.path) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM event WHERE state = 'queued'").fetchone()[0]
            == 0
        )
    recorded = store.append_event(
        EventKind.AGENT_RELEASED,
        {"agent": "bob", "released_by": "alice"},
        workflow_id=store.get_state()["workflow"]["id"],
        state=_State.RECORDED,
    )
    assert recorded.state.value == "recorded"
    assert store.pending_events() == 0
    # A recorded row is never leased even when it is the only row.
    assert store.lease_next_event() is None
    assert store.ack_event("missing-delivery-id") is False
    # Queued rows still lease normally.
    queued = store.append_event(EventKind.TASK_PROGRESS, {"note": "hi"})
    assert store.pending_events() == 1
    leased2 = store.lease_next_event()
    assert leased2 is not None and leased2.id == queued.id
    assert store.ack_event(leased2.delivery_id) is True


def test_two_runs_with_overlapping_timestamps_keep_attribution(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    """Equal and backward wall times never steer attribution (M4 Step 6a, #723)."""

    path = tmp_path / "tworuns.db"
    initialize_database(path)
    two = HubStore(path)
    frozen_clock.install(two)

    # Run 1 writes at T0.
    two.start_workflow("First")
    two.register_worker("bob")
    run1 = two.get_state()["workflow"]["id"]
    t1 = two.assign_task("bob", "implementer", "First", "Do first")
    two.record_progress(t1.id, "bob", "run1-progress")
    d1 = two.log_decision("Run1 decision", "Because", actor="alice", session=None)
    two.submit_result(t1.id, "bob", TaskState.COMPLETED, summary="Done1")
    # Taskless check-in message for run 1 is already written by join_worker above.

    # Run 2 writes at the same wall time (equal), then earlier (backward).
    from delivery_support import finish_run as _finish_two

    _finish_two(two, "Done1", actor="alice", session=None)
    two.start_workflow("Second")
    run2 = two.get_state()["workflow"]["id"]
    assert run2 != run1
    # Equal: do not advance; run 2's created/ts equal run 1's last write.
    two.register_worker("bob", worker_instance_id="bob-2")
    t2 = two.assign_task("bob", "implementer", "Second", "Do second")
    two.record_progress(t2.id, "bob", "run2-progress")
    d2 = two.log_decision("Run2 decision", "Because", actor="alice", session=None)
    with database(path) as connection:
        max_ts1 = connection.execute(
            "SELECT MAX(ts) AS m FROM event WHERE workflow_id = ?", (run1,)
        ).fetchone()["m"]
        min_ts2_equal = connection.execute(
            "SELECT MIN(ts) AS m FROM event WHERE workflow_id = ?", (run2,)
        ).fetchone()["m"]
        assert max_ts1 is not None and min_ts2_equal is not None
        assert min_ts2_equal == max_ts1  # equal wall times across runs
    # Backward: drive run 2's next writes at an earlier wall time.
    earlier = frozen_clock() - timedelta(seconds=3600)
    two.clock = lambda: earlier
    # Use a progress note at the earlier time on run 2's task.
    two.record_progress(t2.id, "bob", "run2-backward-progress")
    two.log_decision("Run2 backward", "Because", actor="alice", session=None)
    with database(path) as connection:
        backward_ts = connection.execute(
            "SELECT ts FROM event WHERE payload_json LIKE '%run2-backward-progress%'"
        ).fetchone()["ts"]
        assert backward_ts < max_ts1  # strictly earlier, yet still attributed to run 2

    with database(path) as connection:
        # Every event, decision, task message and taskless message carries its own run.
        for wid in (run1, run2):
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM event WHERE workflow_id = ?", (wid,)
                ).fetchone()[0]
                > 0
            )
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM decision WHERE workflow_id = ?", (wid,)
                ).fetchone()[0]
                > 0
            )
        # Task messages follow their task's run, not the wall clock.
        for tid, wid in ((t1.id, run1), (t2.id, run2)):
            msg_wf = connection.execute(
                "SELECT workflow_id FROM message WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                (tid,),
            ).fetchone()["workflow_id"]
            assert msg_wf == wid
            evt_wf = connection.execute(
                "SELECT workflow_id FROM event WHERE payload_json LIKE ? ORDER BY id DESC LIMIT 1",
                (f"%{tid}%",),
            ).fetchone()
            assert evt_wf is not None and evt_wf["workflow_id"] == wid
        # Taskless check-ins: one per run, each attributed to its live run at write time.
        checkins = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'agent_checked_in' ORDER BY id"
        ).fetchall()
        assert [r["workflow_id"] for r in checkins] == [run1, run2]
        # Decisions never cross runs even though run 2 wrote earlier wall times.
        assert (
            connection.execute("SELECT workflow_id FROM decision WHERE id = ?", (d1,)).fetchone()[
                "workflow_id"
            ]
            == run1
        )
        assert (
            connection.execute("SELECT workflow_id FROM decision WHERE id = ?", (d2,)).fetchone()[
                "workflow_id"
            ]
            == run2
        )


def _drain(store: HubStore) -> None:
    while True:
        pending = store.lease_next_event()
        if pending is None:
            break
        store.ack_event(pending.delivery_id)


async def test_idle_nudge_after_approval_with_no_followup_task(store: HubStore) -> None:
    store.register_worker("bob")
    _drain(store)
    assert await store.wait_for_event(0) is None
    run_id = seed_delivery(store, closeout=False)
    task_id = assign(store)
    assert await store.wait_for_event(0) is None
    store.submit_result(task_id, "bob", TaskState.COMPLETED, "No further work needed")

    completed = await store.wait_for_event(0)
    assert completed is not None and completed.kind == EventKind.TASK_COMPLETED
    due = await store.wait_for_event(0, ack=completed.delivery_id)
    assert due is not None and due.kind == EventKind.ORCHESTRATOR_ACTION_DUE
    assert due.run_id == run_id
    assert due.payload == {
        "workflow_id": due.workflow_id,
        "run_id": run_id,
        "reason": "gate_recheck_due",
        "pr_url": DELIVERY_PR,
        "head_sha": DELIVERY_HEAD,
    }
    assert await store.wait_for_event(0) is None  # One outstanding nudge.
    with pytest.raises(ConflictError, match="cannot source new work"):
        store.assign_task("bob", "implementer", "Build", "Do it", source_event_id=due.id)
    store.expire_event_leases(due.delivery_id)
    store.register_worker("charlie")
    checkin = await store.wait_for_event(0)
    assert checkin is not None and checkin.kind == EventKind.AGENT_CHECKED_IN
    repeat = await store.wait_for_event(0, ack=checkin.delivery_id)
    assert repeat is not None and repeat.id == due.id and repeat.delivery_attempts == 2


async def test_idle_nudge_requires_approval_for_a_bound_pr(store: HubStore) -> None:
    store.register_worker("bob")
    _drain(store)
    task_id = assign(store)
    store.submit_result(
        task_id,
        "bob",
        {
            "outcome": "completed",
            "summary": "Opened the PR for review",
            "pr_url": DELIVERY_PR,
            "head_sha": DELIVERY_HEAD,
        },
    )
    run = store.status_summary()["run"]
    assert run["pr_url"] == DELIVERY_PR and run["approved_sha"] is None
    completed = await store.wait_for_event(0)
    assert completed is not None and completed.kind == EventKind.TASK_COMPLETED
    assert await store.wait_for_event(0, ack=completed.delivery_id) is None


async def test_idle_nudge_after_passing_gate_with_inactive_watch(store: HubStore) -> None:
    seed_delivery(store, closeout=False)
    passed = DeliveredForge(PrState.OPEN).reading(DELIVERY_PR, DELIVERY_HEAD)
    pending = replace(passed, ci=CiStatus.PENDING)
    store.record_gate_reading(DELIVERY_PR, DELIVERY_HEAD, report=pending, elapsed_s=0)
    assert store.active_ci_watches()
    assert await store.wait_for_event(0) is None

    store.record_gate_reading(DELIVERY_PR, DELIVERY_HEAD, report=passed, elapsed_s=0)
    with database(store.path) as connection:
        assert connection.execute("SELECT active FROM ci_watch").fetchone()[0] == 0
    settled = await store.wait_for_event(0)
    assert settled is not None and settled.kind == EventKind.CI_SETTLED
    due = await store.wait_for_event(0, ack=settled.delivery_id)
    assert due is not None and due.kind == EventKind.ORCHESTRATOR_ACTION_DUE
    assert due.payload["reason"] == "gate_recheck_due"

    merged_url = DELIVERY_PR.replace("octo/sandbox", "Octo/Sandbox")
    merged = DeliveredForge().reading(merged_url, DELIVERY_HEAD)
    store.record_gate_reading(merged_url, DELIVERY_HEAD, report=merged, elapsed_s=0)
    assert await store.wait_for_event(0, ack=due.delivery_id) is None


async def test_idle_nudge_after_expired_watch_and_authorized_continuation(
    store: HubStore, frozen_clock: FrozenClock
) -> None:
    seed_delivery(store, closeout=False)
    pending = replace(
        DeliveredForge(PrState.OPEN).reading(DELIVERY_PR, DELIVERY_HEAD), ci=CiStatus.PENDING
    )
    store.record_gate_reading(DELIVERY_PR, DELIVERY_HEAD, report=pending, elapsed_s=0)
    [watch] = store.active_ci_watches()
    assert watch.deadline is not None
    frozen_clock.advance((watch.deadline - frozen_clock()).total_seconds() + 1)
    store.record_ci_watch_poll(watch, None)
    expired = await store.wait_for_event(0)
    assert expired is not None and expired.kind == EventKind.CI_WATCH_EXPIRED
    assert store.active_ci_watches() == []

    question = store.ask_user(
        "Continue past the wall-time limit?", None, actor="alice", session=None
    )
    assert await store.wait_for_event(0, ack=expired.delivery_id) is None
    store.answer_operator_question(question, "Continue")
    answer = await store.wait_for_event(0)
    assert answer is not None and answer.kind == EventKind.USER_ANSWERED
    assert await store.wait_for_event(0, ack=answer.delivery_id) is None

    store.set_workflow_status(
        WorkflowStatus.ACTIVE, "Continue as authorized", actor="alice", session=None
    )
    due = await store.wait_for_event(0)
    assert due is not None and due.kind == EventKind.ORCHESTRATOR_ACTION_DUE
    assert due.payload["reason"] == "gate_recheck_due"


async def test_idle_nudge_respects_escalation_with_an_approved_head(store: HubStore) -> None:
    seed_delivery(store, closeout=False)
    question = store.ask_user("Hold this run?", None, actor="alice", session=None)
    assert await store.wait_for_event(0) is None
    store.answer_operator_question(question, "Continue")
    answer = await store.wait_for_event(0)
    assert answer is not None and answer.kind == EventKind.USER_ANSWERED
    assert await store.wait_for_event(0, ack=answer.delivery_id) is None

    store.set_workflow_status(WorkflowStatus.ACTIVE, "Resume", actor="alice", session=None)
    due = await store.wait_for_event(0)
    assert due is not None and due.kind == EventKind.ORCHESTRATOR_ACTION_DUE
    store.expire_event_leases(due.delivery_id)
    store.ask_user("Hold again?", None, actor="alice", session=None)
    assert await store.wait_for_event(0) is None  # Suppress the earlier nudge too.


def test_attribution_work_submitted(tmp_path: Path) -> None:
    path = tmp_path / "worksubmitted.db"
    initialize_database(path)
    store = HubStore(path)
    store.start_workflow("First")
    queued = store.start_workflow("Second statement", emit_work_submitted=True)
    with database(path) as connection:
        row = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'work_submitted' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row["workflow_id"] == queued


def test_attribution_set_task_state_message(store: HubStore) -> None:
    store.register_worker("bob")
    task = store.assign_task("bob", "implementer", "Build", "Do work")
    wid = task.workflow_id
    store.set_task_state(task.id, TaskState.CANCELED, "No longer needed")
    with database(store.path) as connection:
        msg = connection.execute(
            "SELECT workflow_id FROM message WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task.id,),
        ).fetchone()
        assert msg["workflow_id"] == wid


def test_attribution_ci_settled_and_expired(tmp_path: Path, frozen_clock: FrozenClock) -> None:
    from agent_hub.merge_gate import Check, CiStatus, GateReport, Mergeable, PrState

    def pending_report(pr: str, head: str) -> GateReport:
        return GateReport(
            pr_url=pr,
            pr_state=PrState.OPEN,
            expected_head_sha=head,
            current_head_sha=head,
            head_matches=True,
            ci=CiStatus.PENDING,
            checks=[Check("t", "pending", "")],
            base_ref="main",
            base_sha="b" * 40,
            main_sha="c" * 40,
            base_behind_main=False,
            mergeable=Mergeable.UNKNOWN,
            merge_state_status="UNKNOWN",
        )

    def pass_report(pr: str, head: str) -> GateReport:
        return GateReport(
            pr_url=pr,
            pr_state=PrState.OPEN,
            expected_head_sha=head,
            current_head_sha=head,
            head_matches=True,
            ci=CiStatus.PASS,
            checks=[Check("t", "pass", "")],
            base_ref="main",
            base_sha="b" * 40,
            main_sha="c" * 40,
            base_behind_main=False,
            mergeable=Mergeable.CLEAN,
            merge_state_status="CLEAN",
        )

    path = tmp_path / "ci.db"
    initialize_database(path)
    ci_store = HubStore(path)
    frozen_clock.install(ci_store)
    ci_store.start_workflow(DEFAULT_GOAL, policy={"max_wall_minutes": 60})
    wid = ci_store.get_state()["workflow"]["id"]
    pr = "https://github.com/octo/sandbox/pull/7"
    head = "a" * 40
    ci_store.record_gate_reading(pr, head, report=pending_report(pr, head), elapsed_s=0)
    ci_store.record_gate_reading(pr, head, report=pass_report(pr, head), elapsed_s=0)
    with database(path) as connection:
        settled = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'ci_settled' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert settled is not None and settled["workflow_id"] == wid
    # Expired: create a watch then expire it directly (writer under test).
    ci_store.record_gate_reading(pr, head, report=pending_report(pr, head), elapsed_s=0)
    deadline = frozen_clock() - timedelta(seconds=1)
    with database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        ci_store._expire_ci_watch(connection, wid, pr, head, deadline)
    with database(path) as connection:
        expired = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'ci_watch_expired' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert expired is not None and expired["workflow_id"] == wid


def test_attribution_closeout_report(tmp_path: Path) -> None:
    path = tmp_path / "closeoutattr.db"
    initialize_database(path)
    store = HubStore(path)
    store.start_workflow("Run")
    store.register_worker("bob", worker_instance_id="bob-instance")
    task = store.assign_task("bob", "implementer", "Build", "Do")
    store.submit_result(task.id, "bob", TaskState.COMPLETED, summary="Done")
    run_id = store.get_state()["run_id"]
    wid = store.get_state()["workflow"]["id"]
    store.request_closeout_reports(run_id, "alice", "alice-session", 100)
    body = {
        "summary": "Did work",
        "outstanding_items": [],
        "lessons": ["L"],
        "claims": [{"text": "C", "verification": "unverified"}],
    }
    store.submit_closeout_report(run_id, "bob", "bob-instance", "worker", body)
    with database(path) as connection:
        row = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'closeout_report_submitted'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row["workflow_id"] == wid
        assert store.agent_by_name("bob") is not None


def test_attribution_lease_expired(tmp_path: Path, frozen_clock: FrozenClock) -> None:
    path = tmp_path / "lease.db"
    initialize_database(path)
    store = HubStore(path)
    frozen_clock.install(store)
    store.start_workflow("Run")
    store.register_worker("bob")
    wid = store.get_state()["workflow"]["id"]
    store.assign_task("bob", "implementer", "Build", "Do", lease_min=1)
    frozen_clock.advance(120)
    emitted = store.sweep(60)
    assert any(e.kind == EventKind.LEASE_EXPIRED for e in emitted)
    with database(path) as connection:
        row = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'lease_expired' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row["workflow_id"] == wid


def test_attribution_agent_lost_branches(tmp_path: Path, frozen_clock: FrozenClock) -> None:
    # Task branch: lost agent with an open task attributes to the task's run.
    path = tmp_path / "losttask.db"
    initialize_database(path)
    store = HubStore(path)
    frozen_clock.install(store)
    store.start_workflow("Run")
    store.register_worker("bob", worker_instance_id="bob-1")
    wid = store.get_state()["workflow"]["id"]
    store.assign_task("bob", "implementer", "Build", "Do")
    frozen_clock.advance(400)
    emitted = store.sweep(60)
    assert any(e.kind == EventKind.AGENT_LOST for e in emitted)
    with database(path) as connection:
        row = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'agent_lost' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row["workflow_id"] == wid

    # Live fallback: idle agent with no task attributes to the live run.
    path2 = tmp_path / "lostlive.db"
    initialize_database(path2)
    live_store = HubStore(path2)
    frozen_clock.install(live_store)
    live_store.start_workflow("Run")
    live_store.register_worker("solo", worker_instance_id="solo-1")
    live_wid = live_store.get_state()["workflow"]["id"]
    frozen_clock.advance(400)
    live_store.sweep(60)
    with database(path2) as connection:
        row = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'agent_lost' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row["workflow_id"] == live_wid

    # No live run: hub-scoped NULL.
    path3 = tmp_path / "losthub.db"
    initialize_database(path3)
    hub_store = HubStore(path3)
    frozen_clock.install(hub_store)
    hub_store.register_worker("ghost", worker_instance_id="ghost-1")
    frozen_clock.advance(400)
    hub_store.sweep(60)
    with database(path3) as connection:
        row = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'agent_lost' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row["workflow_id"] is None


def test_attribution_stall_events_and_decisions(tmp_path: Path, frozen_clock: FrozenClock) -> None:
    path = tmp_path / "stallattr.db"
    initialize_database(path)
    store = HubStore(path, detect_host_pauses=False)
    frozen_clock.install(store)
    store.start_workflow(DEFAULT_GOAL, policy={"stall_after_min": 1, "stall_action_after_min": 3})
    wid = store.get_state()["workflow"]["id"]
    agent = store.register_worker("bob")
    instance = str(agent.worker_instance_id)
    store.note_worker_call("bob", instance, "join")
    task = store.assign_task("bob", "implementer", "Fix", "Do it")
    frozen_clock.advance(70)
    store.heartbeat("bob", instance, task.id)
    # Make progress stale but keep heartbeat fresh: advance past stall threshold.
    frozen_clock.advance(70)
    with database(path) as connection:
        decisions_before = connection.execute("SELECT COUNT(*) FROM decision").fetchone()[0]
    stalled = store.sweep_stalls()
    assert any(e.kind == EventKind.AGENT_STALLED for e in stalled)
    with database(path) as connection:
        row = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'agent_stalled' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row["workflow_id"] == wid
        # No decision is written for agent_stalled itself.
        assert connection.execute("SELECT COUNT(*) FROM decision").fetchone()[0] == decisions_before
    # Stall action: advance past action threshold to ask the operator.
    frozen_clock.advance(4 * 60)
    second = store.sweep_stalls()
    assert any(e.kind == EventKind.STALL_ACTION for e in second)
    with database(path) as connection:
        action = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'stall_action'"
            " AND payload_json LIKE '%operator_question%' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert action is not None and action["workflow_id"] == wid
        qrow = connection.execute(
            "SELECT id, workflow_id FROM operator_question ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert qrow["workflow_id"] == wid
        drow = connection.execute(
            "SELECT workflow_id FROM decision ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert drow["workflow_id"] == wid
    # Recovery: worker makes progress, next sweep withdraws the hub question.
    store.record_progress(task.id, "bob", "recovered-progress")
    store.note_worker_call("bob", instance, "progress")
    third = store.sweep_stalls()
    with database(path) as connection:
        withdrawn = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'stall_action'"
            " AND payload_json LIKE '%question_withdrawn%' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert withdrawn is not None and withdrawn["workflow_id"] == wid
        wdecision = connection.execute(
            "SELECT workflow_id FROM decision WHERE summary LIKE 'Withdrew operator question%'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert wdecision is not None and wdecision["workflow_id"] == wid
        qcheck = connection.execute(
            "SELECT withdrawn FROM operator_question WHERE id = ?", (qrow["id"],)
        ).fetchone()
        assert qcheck["withdrawn"] is not None
    assert any(
        e.kind == EventKind.STALL_ACTION and e.payload.get("action") == "question_withdrawn"
        for e in third
    )


def test_attribution_ask_withdraw_and_superseded(tmp_path: Path) -> None:
    path = tmp_path / "askattr.db"
    initialize_database(path)
    store = HubStore(path)
    store.start_workflow("Run")
    wid = store.get_state()["workflow"]["id"]
    store.register_worker("bob")
    # ask_user decision.
    qid = store.ask_user("Merge?", None, actor="alice", session="s1")
    with database(path) as connection:
        drow = connection.execute(
            "SELECT workflow_id FROM decision ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert drow["workflow_id"] == wid
    # Resume before next assignment: answer and clear escalation.
    store.answer_operator_question(qid, "yes")
    store.set_workflow_status(WorkflowStatus.ACTIVE, "resume", actor="alice", session="s1")
    # Task-wait withdraw decision.
    task = store.assign_task("bob", "implementer", "Build", "Do")
    tq = store.ask_user("Wait?", None, actor="alice", session="s1", waiting_on_task_id=task.id)
    store.submit_result(task.id, "bob", TaskState.COMPLETED, summary="Done")
    with database(path) as connection:
        ev = connection.execute(
            "SELECT id FROM event WHERE kind = 'task_completed' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    store.withdraw_question(tq, "Moot", ev["id"], actor="alice", session="s1")
    # Resume again before superseded-assignment path (assign refused while escalated).
    store.set_workflow_status(WorkflowStatus.ACTIVE, "resume", actor="alice", session="s1")
    with database(path) as connection:
        wrow = connection.execute(
            "SELECT workflow_id FROM decision WHERE summary LIKE 'Withdrew%'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert wrow["workflow_id"] == wid
    # Superseded-assignment decision: reuse a source event after cancel.
    _drain(store)
    # assign_task only needs the source row to exist; no lease required.
    src2 = store.append_event(EventKind.TASK_PROGRESS, {"note": "src2"}, workflow_id=wid)
    t_a = store.assign_task("bob", "implementer", "A", "Do A", source_event_id=src2.id)
    store.cancel_task(t_a.id)
    t_b = store.assign_task("bob", "implementer", "B", "Do B", source_event_id=src2.id)
    assert t_b.id != t_a.id
    with database(path) as connection:
        srow = connection.execute(
            "SELECT workflow_id FROM decision WHERE summary LIKE 'Assigned task%'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert srow["workflow_id"] == wid


async def test_attribution_repeated_diagnostic(store: HubStore, frozen_clock: FrozenClock) -> None:
    agent = store.register_worker("bob")
    wid = store.get_state()["workflow"]["id"]
    store.assign_task("bob", "implementer", "Build", "Do")
    await store.await_assignment(agent.context_id, 0.2)
    await store.await_assignment(agent.context_id, 0.2)
    # Third hold triggers the repeated_assignment diagnostic (count==2).
    await store.await_assignment(agent.context_id, 0.2)
    with database(store.path) as connection:
        rows = connection.execute(
            "SELECT workflow_id, payload_json FROM event WHERE payload_json LIKE"
            " '%repeated_assignment%'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["workflow_id"] == wid


def test_attribution_host_paused_stays_null(tmp_path: Path) -> None:
    from agent_hub.store import HubStore as _HS

    path = tmp_path / "pauseattr.db"
    initialize_database(path)
    store = _HS(path, detect_host_pauses=True)

    class _Clocks:
        def __init__(self) -> None:
            from datetime import UTC, datetime

            self.now = datetime(2026, 9, 11, 12, tzinfo=UTC)

        def __call__(self) -> datetime:
            from datetime import datetime as _DT

            assert isinstance(self.now, _DT)
            return self.now

        def monotonic(self) -> float:
            return 0.0

        def step(self, wall_s: float, mono_s: float) -> None:
            from datetime import timedelta

            self.now = self.now + timedelta(seconds=wall_s)

    clocks = _Clocks()
    store.clock = clocks
    store.monotonic_clock = clocks.monotonic
    store.register_worker("bob", worker_instance_id="bob-1")
    assert store.sweep(180) == []
    clocks.step(4 * 3600, 10)
    events = store.sweep(180)
    assert [e.kind for e in events] == [EventKind.HOST_PAUSED]
    with database(path) as connection:
        row = connection.execute(
            "SELECT workflow_id FROM event WHERE kind = 'host_paused'"
        ).fetchone()
        assert row["workflow_id"] is None
