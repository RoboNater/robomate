import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from agent_hub.activity import HOLD_GRACE_S
from agent_hub.database import database
from agent_hub.store import DEFAULT_GOAL, HubStore
from agent_hub_common import (
    MAX_MESSAGE_PART_BYTES,
    MAX_TYPED_RESULT_BYTES,
    UNKNOWN,
    EventKind,
    MetaKeys,
    ModelSource,
    TaskState,
)
from conftest import BASE_URL, TOKEN, join_worker, message, rpc, sse_results
from fastapi import FastAPI
from timing import LIVENESS_S, FrozenClock, wait_until


async def post(
    client: httpx.AsyncClient,
    method: str,
    params: dict[str, Any],
    status_code: int = 200,
) -> Any:
    response = await client.post("/a2a", json=rpc(method, params))
    assert response.status_code == status_code
    return response.json()


async def assigned_context(client: httpx.AsyncClient, store: HubStore) -> tuple[str, str]:
    """Check Bob in, give him a task, and return his context and task ids."""

    context_id = await join_worker(client, "bob")
    task = store.assign_task("bob", "implementer", "Fix #1", "Open a PR")
    stream = await client.post(
        "/a2a", json=rpc("message/stream", message("NEXT", context_id=context_id))
    )
    assert sse_results(stream)[0]["id"] == task.id
    return context_id, task.id


async def test_join_worker_returns_the_context_the_worker_must_use(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    body = await post(
        client,
        "message/send",
        message(
            "READY",
            metadata={
                MetaKeys.AGENT: "bob",
                MetaKeys.CAPABILITIES: ["python"],
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-proto-checkin-1",
            },
        ),
    )

    result = body["result"]
    agent = hub_store.agent_by_name("bob")
    assert result["kind"] == "message"
    assert result["metadata"][MetaKeys.AGENT] == "bob"
    assert agent is not None and result["contextId"] == agent.context_id


async def test_a_second_live_worker_with_the_same_name_gets_conflict(
    client: httpx.AsyncClient,
) -> None:
    await join_worker(client, "bob", worker_instance_id="bob-1")

    body = await post(
        client,
        "message/send",
        message(
            "READY",
            metadata={
                MetaKeys.AGENT: "bob",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-duplicate-bob",
                MetaKeys.WORKER_INSTANCE_ID: "bob-2",
            },
        ),
        status_code=409,
    )

    assert body["error"]["code"] == -32600
    assert "live worker instance" in body["error"]["message"]


async def test_heartbeat_is_an_immediate_message_send_intent(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id = await join_worker(client, "bob", worker_instance_id="bob-1")
    before = hub_store.agent_by_name("bob")
    assert before is not None

    body = await post(
        client,
        "message/send",
        message(
            "HEARTBEAT",
            context_id=context_id,
            metadata={
                MetaKeys.KIND: "heartbeat",
                MetaKeys.AGENT: "bob",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.WORKER_INSTANCE_ID: "bob-1",
            },
        ),
    )

    after = hub_store.agent_by_name("bob")
    assert body["result"]["metadata"] == {
        MetaKeys.KIND: "heartbeat_ack",
        MetaKeys.AGENT: "bob",
        MetaKeys.ACCEPTED: True,
    }
    assert after is not None and after.last_heartbeat >= before.last_heartbeat


async def test_a_detach_heartbeat_frees_the_instance_for_an_immediate_join_worker(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id = await join_worker(client, "bob", worker_instance_id="bob-1")
    before = hub_store.agent_by_name("bob")
    assert before is not None

    body = await post(
        client,
        "message/send",
        message(
            "HEARTBEAT",
            context_id=context_id,
            metadata={
                MetaKeys.KIND: "heartbeat",
                MetaKeys.AGENT: "bob",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.WORKER_INSTANCE_ID: "bob-1",
                MetaKeys.DETACH: True,
            },
        ),
    )

    assert body["result"]["metadata"][MetaKeys.ACCEPTED] is True
    detached = hub_store.agent_by_name("bob")
    # A detach is not a liveness signal.
    assert detached is not None and detached.last_heartbeat == before.last_heartbeat
    assert await join_worker(client, "bob", worker_instance_id="bob-2") == context_id


@asynccontextmanager
async def peer(app: FastAPI, host: str) -> AsyncIterator[httpx.AsyncClient]:
    """A client whose connection the app sees arriving from `host`.

    Borrows the lifespan the `client` fixture already entered.
    """

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(host, 50123)),
        base_url=BASE_URL,
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as connected:
        yield connected


def heartbeat(context_id: str, instance_id: str) -> dict[str, Any]:
    return message(
        "HEARTBEAT",
        context_id=context_id,
        metadata={
            MetaKeys.KIND: "heartbeat",
            MetaKeys.AGENT: "bob",
            MetaKeys.SCHEMA_VERSION: 1,
            MetaKeys.WORKER_INSTANCE_ID: instance_id,
        },
    )


async def test_join_worker_and_heartbeat_record_the_observed_peer_address(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#126: check-in sets both addresses; a heartbeat moves only the latest."""

    async with peer(app, "192.0.2.10") as windows:
        context_id = await join_worker(windows, "bob", worker_instance_id="bob-1")
    bob = hub_store.agent_by_name("bob")
    assert bob is not None
    assert (bob.checkin_remote_addr, bob.last_remote_addr) == ("192.0.2.10", "192.0.2.10")

    async with peer(app, "192.0.2.20") as moved:
        body = await post(moved, "message/send", heartbeat(context_id, "bob-1"))
    assert body["result"]["metadata"][MetaKeys.ACCEPTED] is True

    bob = hub_store.agent_by_name("bob")
    assert bob is not None
    assert (bob.checkin_remote_addr, bob.last_remote_addr) == ("192.0.2.10", "192.0.2.20")
    [state] = hub_store.get_state()["agents"]
    assert (state["checkin_remote_addr"], state["last_remote_addr"]) == (
        "192.0.2.10",
        "192.0.2.20",
    )


async def test_a_header_claiming_an_address_is_ignored(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    claims = {
        "X-Forwarded-For": "203.0.113.7",
        "X-Real-IP": "203.0.113.7",
        "Forwarded": "for=203.0.113.7",
    }
    async with peer(app, "192.0.2.10") as windows:
        windows.headers.update(claims)
        context_id = await join_worker(windows, "bob", worker_instance_id="bob-1")
        await post(windows, "message/send", heartbeat(context_id, "bob-1"))

    bob = hub_store.agent_by_name("bob")
    assert bob is not None
    assert (bob.checkin_remote_addr, bob.last_remote_addr) == ("192.0.2.10", "192.0.2.10")


async def test_a_superseded_heartbeat_leaves_the_live_address_alone(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    async with peer(app, "192.0.2.10") as windows:
        context_id = await join_worker(windows, "bob", worker_instance_id="bob-1")
    async with peer(app, "192.0.2.99") as stale:
        body = await post(stale, "message/send", heartbeat(context_id, "bob-0"))

    assert body["result"]["metadata"][MetaKeys.ACCEPTED] is False
    bob = hub_store.agent_by_name("bob")
    assert bob is not None and bob.last_remote_addr == "192.0.2.10"


async def test_worker_calls_require_the_current_instance_id(
    client: httpx.AsyncClient,
) -> None:
    context_id = await join_worker(client, "bob", worker_instance_id="bob-1")
    params = message("NEXT", context_id=context_id)
    params["message"]["metadata"].pop(MetaKeys.WORKER_INSTANCE_ID)

    body = await post(client, "message/stream", params, status_code=400)

    assert body["error"]["code"] == -32602
    assert "worker_instance_id" in body["error"]["message"]


async def test_stale_worker_request_routes_recovery_to_the_operator(
    client: httpx.AsyncClient,
) -> None:
    context_id = await join_worker(client, "bob", worker_instance_id="bob-current")
    body = await post(client, "message/stream", message("NEXT", context_id=context_id))
    assert body["error"]["code"] == -32602
    assert "stop using this session and ask the operator" in body["error"]["message"]


async def test_invalid_closeout_envelope_explains_how_to_resubmit(
    client: httpx.AsyncClient,
) -> None:
    context_id = await join_worker(client, "bob")
    body = await post(
        client,
        "message/send",
        message(
            "private invalid report",
            context_id=context_id,
            metadata={MetaKeys.KIND: "closeout_report", MetaKeys.SCHEMA_VERSION: 1},
        ),
    )
    assert body["error"]["code"] == -32602
    detail = body["error"]["message"]
    assert "call submit_closeout_report with the requested run_id" in detail
    assert "a report object without credentials" in detail
    assert "private invalid report" not in detail


async def test_a2a_internal_error_explains_how_to_report_it(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(store: HubStore, task_id: str) -> None:
        raise RuntimeError("private storage error")

    monkeypatch.setattr(HubStore, "get_task", fail)
    body = await post(client, "tasks/get", {"id": "test-task"})
    assert body["error"]["code"] == -32603
    assert "report the failed call to the operator" in body["error"]["message"]
    assert "private storage error" not in body["error"]["message"]


async def test_a_message_with_no_task_must_be_the_join_worker(client: httpx.AsyncClient) -> None:
    body = await post(client, "message/send", message("hello", metadata={MetaKeys.AGENT: "bob"}))

    assert body["error"]["code"] == -32602
    assert "READY" in body["error"]["message"]


async def test_join_worker_needs_the_agent_name(client: httpx.AsyncClient) -> None:
    body = await post(
        client,
        "message/send",
        message(
            "READY",
            metadata={
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-proto-checkin-2",
            },
        ),
    )

    assert body["error"]["code"] == -32602
    assert "agent" in body["error"]["message"].lower()


async def test_join_worker_records_the_reported_profile(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    body = await post(
        client,
        "message/send",
        message(
            "READY",
            metadata={
                MetaKeys.AGENT: "charlie",
                MetaKeys.CAPABILITIES: ["python", " gh ", "python", ""],
                MetaKeys.HARNESS: "codex",
                MetaKeys.HARNESS_VERSION: "0.154.0",
                MetaKeys.PROVIDER: " openai ",
                MetaKeys.MODEL: "example-codex-model",
                MetaKeys.MODEL_SOURCE: "declared",
                MetaKeys.WORKSPACE_ID: "ws-charlie",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-proto-profile-1",
            },
        ),
    )

    assert "error" not in body
    agent = hub_store.agent_by_name("charlie")
    assert agent is not None
    assert agent.capabilities == ["python", "gh"]
    assert (agent.harness, agent.harness_version, agent.provider) == ("codex", "0.154.0", "openai")
    assert (agent.model, agent.model_source) == ("example-codex-model", ModelSource.DECLARED)
    assert agent.workspace_id == "ws-charlie"


async def test_join_worker_records_a_declared_model_beside_a_configured_one(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    body = await post(
        client,
        "message/send",
        message(
            "READY",
            metadata={
                MetaKeys.AGENT: "bob",
                MetaKeys.MODEL: "claude-opus-5",
                MetaKeys.MODEL_SOURCE: "env",
                MetaKeys.DECLARED_MODEL: " claude-sonnet-5 ",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-proto-declared-1",
            },
        ),
    )

    assert "error" not in body
    agent = hub_store.agent_by_name("bob")
    assert agent is not None
    # The configured model still resolves `model`; the claim is only recorded.
    assert (agent.model, agent.model_source) == ("claude-opus-5", ModelSource.ENV)
    assert agent.declared_model == "claude-sonnet-5"
    event = hub_store.next_event()
    assert event is not None and event.kind is EventKind.AGENT_CHECKED_IN
    assert event.payload["declared_model"] == "claude-sonnet-5"
    assert event.payload["model_mismatch"] is True


async def test_a_join_worker_from_a_worker_that_predates_declared_model_records_unknown(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    metadata: dict[str, Any] = {
        MetaKeys.AGENT: "bob",
        MetaKeys.MODEL: "claude-opus-5",
        MetaKeys.MODEL_SOURCE: "env",
        MetaKeys.SCHEMA_VERSION: 1,
        MetaKeys.OPERATION_ID: "op-proto-declared-absent",
    }
    body = await post(client, "message/send", message("READY", metadata=metadata))

    assert "error" not in body
    agent = hub_store.agent_by_name("bob")
    assert agent is not None and agent.declared_model == UNKNOWN
    event = hub_store.next_event()
    assert event is not None and event.payload["model_mismatch"] is False


async def test_a_join_worker_without_a_profile_records_unknown(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    # A source with no model describes nothing, so it is dropped too.
    metadata: dict[str, Any] = {
        MetaKeys.AGENT: "bob",
        MetaKeys.HARNESS: "",
        MetaKeys.MODEL_SOURCE: "env",
        MetaKeys.SCHEMA_VERSION: 1,
        MetaKeys.OPERATION_ID: "op-proto-profile-unknown",
    }
    body = await post(client, "message/send", message("READY", metadata=metadata))

    assert "error" not in body
    agent = hub_store.agent_by_name("bob")
    assert agent is not None
    assert (agent.harness, agent.harness_version, agent.provider, agent.model) == (
        UNKNOWN,
        UNKNOWN,
        UNKNOWN,
        UNKNOWN,
    )
    assert agent.model_source is ModelSource.UNKNOWN
    assert agent.capabilities == []
    assert agent.workspace_id is None


@pytest.mark.parametrize(
    ("profile", "complaint"),
    [
        ({MetaKeys.HARNESS: ["codex"]}, MetaKeys.HARNESS),
        ({MetaKeys.DECLARED_MODEL: 7}, MetaKeys.DECLARED_MODEL),
        ({MetaKeys.MODEL: "m"}, MetaKeys.MODEL_SOURCE),
        ({MetaKeys.MODEL: "m", MetaKeys.MODEL_SOURCE: "unknown"}, MetaKeys.MODEL_SOURCE),
        ({MetaKeys.MODEL: "m", MetaKeys.MODEL_SOURCE: "guessed"}, MetaKeys.MODEL_SOURCE),
        ({MetaKeys.CAPABILITIES: "python"}, MetaKeys.CAPABILITIES),
    ],
)
async def test_a_malformed_profile_is_refused(
    client: httpx.AsyncClient, hub_store: HubStore, profile: dict[str, Any], complaint: str
) -> None:
    metadata = {
        MetaKeys.AGENT: "bob",
        MetaKeys.SCHEMA_VERSION: 1,
        MetaKeys.OPERATION_ID: "op-proto-profile-malformed",
        **profile,
    }
    body = await post(client, "message/send", message("READY", metadata=metadata))

    assert body["error"]["code"] == -32602
    assert complaint in body["error"]["message"]
    assert hub_store.agent_by_name("bob") is None


@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)
async def test_next_holds_until_alice_assigns(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id = await join_worker(client, "bob")
    order: list[str] = []

    async def alice() -> str:
        await wait_until(
            lambda: bool(
                (w := hub_store.activity.worker("bob", "test-worker-instance")) and w.holds
            ),
            "worker to hold on NEXT",
        )
        order.append("assigned")
        return hub_store.assign_task("bob", "implementer", "Fix #1", "Open a PR").id

    async def worker() -> httpx.Response:
        response = await client.post(
            "/a2a",
            json=rpc(
                "message/stream",
                message(
                    "NEXT",
                    context_id=context_id,
                    metadata={MetaKeys.TIMEOUT_S: LIVENESS_S},
                ),
            ),
        )
        order.append("received")
        return response

    response, task_id = await asyncio.gather(worker(), alice())

    result = sse_results(response)[0]
    assert response.headers["content-type"].startswith("text/event-stream")
    assert order == ["assigned", "received"]
    assert result["kind"] == "task"
    assert result["id"] == task_id
    assert result["status"]["state"] == "working"
    # The first message of the returned task is the assignment's instructions.
    assert result["status"]["message"]["parts"][0]["text"] == "Open a PR"
    assert result["metadata"][MetaKeys.ROLE] == "implementer"


async def test_next_returns_a_timeout_marker_when_nothing_is_assigned(
    client: httpx.AsyncClient,
) -> None:
    context_id = await join_worker(client, "bob")

    response = await client.post(
        "/a2a",
        json=rpc(
            "message/stream",
            message("NEXT", context_id=context_id, metadata={MetaKeys.TIMEOUT_S: 0.05}),
        ),
    )

    result = sse_results(response)[0]
    assert result["metadata"][MetaKeys.TIMEOUT] is True


async def test_next_reports_release(client: httpx.AsyncClient, hub_store: HubStore) -> None:
    context_id = await join_worker(client, "bob")
    hub_store.release_agent("bob")

    response = await client.post(
        "/a2a", json=rpc("message/stream", message("NEXT", context_id=context_id))
    )

    result = sse_results(response)[0]
    assert result["metadata"][MetaKeys.RELEASE] is True


async def test_next_rejects_an_unknown_context(client: httpx.AsyncClient) -> None:
    body = await post(client, "message/stream", message("NEXT", context_id="nope"))

    assert body["error"]["code"] == -32602


async def test_progress_is_acknowledged_and_queued_for_alice(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)
    while hub_store.next_event():
        pass

    body = await post(
        client,
        "message/send",
        message(
            "branch pushed",
            context_id=context_id,
            task_id=task_id,
            metadata={
                MetaKeys.KIND: "progress",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-proto-prog-ack",
            },
        ),
    )

    event = hub_store.next_event()
    assert body["result"]["metadata"][MetaKeys.KIND] == "progress_ack"
    assert event is not None and event.kind is EventKind.TASK_PROGRESS
    assert event.payload["note"] == "branch pushed"


@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)
async def test_a_question_holds_until_alice_replies(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)
    while hub_store.next_event():
        pass

    async def alice() -> None:
        event = await hub_store.wait_for_event(LIVENESS_S)
        assert event is not None and event.kind is EventKind.WORKER_QUESTION
        hub_store.reply(event.payload["task_id"], "main", message_id=event.payload["message_id"])

    async def worker() -> httpx.Response:
        return await client.post(
            "/a2a",
            json=rpc(
                "message/stream",
                message(
                    "Which base branch?",
                    context_id=context_id,
                    task_id=task_id,
                    metadata={MetaKeys.KIND: "question", MetaKeys.TIMEOUT_S: LIVENESS_S},
                ),
            ),
        )

    response, _ = await asyncio.gather(worker(), alice())

    result = sse_results(response)[0]
    task = hub_store.get_task(task_id)
    assert result["parts"][0]["text"] == "main"
    assert task is not None and task.state is TaskState.WORKING


async def test_an_unanswered_question_times_out_and_stays_parked(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)

    response = await client.post(
        "/a2a",
        json=rpc(
            "message/stream",
            message(
                "Which base branch?",
                context_id=context_id,
                task_id=task_id,
                metadata={MetaKeys.KIND: "question", MetaKeys.TIMEOUT_S: 0.05},
            ),
        ),
    )

    task = hub_store.get_task(task_id)
    assert sse_results(response)[0]["metadata"][MetaKeys.TIMEOUT] is True
    assert task is not None and task.state is TaskState.INPUT_REQUIRED


async def test_a_retried_question_still_receives_a_reply_sent_in_the_gap(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)
    while hub_store.next_event():
        pass
    ask = rpc(
        "message/stream",
        message(
            "Which base branch?",
            context_id=context_id,
            task_id=task_id,
            metadata={MetaKeys.KIND: "question", MetaKeys.TIMEOUT_S: 0.05},
        ),
    )

    timed_out = await client.post("/a2a", json=ask)
    # Alice answers after the hold elapsed but before the worker calls again.
    event = hub_store.next_event()
    assert event is not None and event.kind is EventKind.WORKER_QUESTION
    hub_store.reply(task_id, "main", message_id=event.payload["message_id"])
    retried = await client.post("/a2a", json=ask)

    marker = sse_results(timed_out)[0]
    assert marker["metadata"][MetaKeys.TIMEOUT] is True
    # The marker names the id the retry has to be sent under.
    assert marker["metadata"][MetaKeys.RETRY_AS_MESSAGE_ID] == ask["params"]["message"]["messageId"]
    assert sse_results(retried)[0]["parts"][0]["text"] == "main"
    assert hub_store.next_event() is None


async def test_a_released_worker_can_take_work_after_a_fresh_join(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    await join_worker(client, "bob")
    hub_store.release_agent("bob")

    context_id = await join_worker(client, "bob")
    task = hub_store.assign_task("bob", "implementer", "Fix #1", "Open a PR")
    response = await client.post(
        "/a2a", json=rpc("message/stream", message("NEXT", context_id=context_id))
    )

    result = sse_results(response)[0]
    assert result["id"] == task.id
    assert result["status"]["state"] == "working"


async def test_a_streaming_call_on_a_task_must_be_a_question(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)

    body = await post(
        client,
        "message/stream",
        message("hi", context_id=context_id, task_id=task_id, metadata={MetaKeys.KIND: "progress"}),
    )

    assert body["error"]["code"] == -32602


async def test_an_oversized_message_part_is_rejected_with_a_reference_hint(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)

    body = await post(
        client,
        "message/send",
        message(
            "x" * MAX_MESSAGE_PART_BYTES,
            context_id=context_id,
            task_id=task_id,
            metadata={
                MetaKeys.KIND: "progress",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-oversized-part",
            },
        ),
        status_code=400,
    )

    assert body["error"]["code"] == -32602
    assert f"maximum is {MAX_MESSAGE_PART_BYTES} bytes" in body["error"]["message"]
    assert "GitHub" in body["error"]["message"]
    assert hub_store.get_task(task_id).state is TaskState.WORKING  # type: ignore[union-attr]


async def test_a_result_ends_the_task_and_carries_its_artifacts(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)
    while hub_store.next_event():
        pass

    body = await post(
        client,
        "message/send",
        message(
            "PR ready for review",
            context_id=context_id,
            task_id=task_id,
            metadata={
                MetaKeys.KIND: "result",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-proto-res-1",
                MetaKeys.RESULT: {
                    "outcome": "completed",
                    "summary": "PR ready for review",
                    "pr_url": "https://example.test/pr/1",
                    "head_sha": "0123456789abcdef0123456789abcdef01234567",
                },
            },
        ),
    )

    result = body["result"]
    event = hub_store.next_event()
    assert result["status"]["state"] == "completed"
    assert "https://example.test/pr/1" in result["artifacts"][0]["parts"][0]["text"]
    assert event is not None and event.kind is EventKind.TASK_COMPLETED
    assert event.payload["summary"] == "PR ready for review"


async def test_a_result_with_short_commits_is_rejected_naming_commits(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#371: short commits SHAs are rejected at submit time with the field named."""
    context_id, task_id = await assigned_context(client, hub_store)

    body = await post(
        client,
        "message/send",
        message(
            "done",
            context_id=context_id,
            task_id=task_id,
            metadata={
                MetaKeys.KIND: "result",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-proto-short-commits",
                MetaKeys.RESULT: {
                    "outcome": "completed",
                    "summary": "Done",
                    "pr_url": "https://example.test/pr/1",
                    "head_sha": "0123456789abcdef0123456789abcdef01234567",
                    "commits": ["a29763c"],
                },
            },
        ),
        status_code=400,
    )

    assert body["error"]["code"] == -32602
    assert "commits" in body["error"]["message"]
    assert hub_store.get_task(task_id).state is TaskState.WORKING  # type: ignore[union-attr]


async def test_a_reviewer_result_with_duplicate_ids_is_rejected(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#478: duplicate finding IDs are rejected at submit time, task stays WORKING."""
    context_id = await join_worker(client, "bob")
    task = hub_store.assign_task(
        "bob",
        "reviewer",
        "Review #1",
        "Review it",
        pr_head_sha="0123456789abcdef0123456789abcdef01234567",
    )
    stream = await client.post(
        "/a2a", json=rpc("message/stream", message("NEXT", context_id=context_id))
    )
    assert sse_results(stream)[0]["id"] == task.id

    body = await post(
        client,
        "message/send",
        message(
            "done",
            context_id=context_id,
            task_id=task.id,
            metadata={
                MetaKeys.KIND: "result",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-proto-dup-findings",
                MetaKeys.RESULT: {
                    "verdict": "changes_requested",
                    "summary": "Duplicate r1-1",
                    "reviewed_head_sha": "0123456789abcdef0123456789abcdef01234567",
                    "blocking_findings": [
                        {"id": "r1-1", "text": "First"},
                        {"id": "r1-1", "text": "duplicate-guard"},
                    ],
                },
            },
        ),
        status_code=400,
    )

    assert body["error"]["code"] == -32602
    assert "duplicate finding id" in body["error"]["message"]
    assert hub_store.get_task(task.id).state is TaskState.WORKING  # type: ignore[union-attr]


async def test_an_oversized_typed_result_is_rejected_with_a_compaction_hint(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)

    body = await post(
        client,
        "message/send",
        message(
            "done",
            context_id=context_id,
            task_id=task_id,
            metadata={
                MetaKeys.KIND: "result",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-oversized-result",
                MetaKeys.RESULT: {
                    "outcome": "completed",
                    "summary": "Done",
                    "pr_url": "https://example.test/pr/1",
                    "head_sha": "0123456789abcdef0123456789abcdef01234567",
                    "commits": ["x" * MAX_TYPED_RESULT_BYTES],
                },
            },
        ),
        status_code=400,
    )

    assert body["error"]["code"] == -32602
    assert f"maximum is {MAX_TYPED_RESULT_BYTES} bytes" in body["error"]["message"]
    assert "compact metadata" in body["error"]["message"]
    assert hub_store.get_task(task_id).state is TaskState.WORKING  # type: ignore[union-attr]


async def test_a_result_between_part_and_result_caps_keeps_its_full_summary(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)
    summary = "x" * (MAX_MESSAGE_PART_BYTES + 1024)

    body = await post(
        client,
        "message/send",
        message(
            "done",
            context_id=context_id,
            task_id=task_id,
            metadata={
                MetaKeys.KIND: "result",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-result-large-summary",
                MetaKeys.RESULT: {
                    "outcome": "completed",
                    "summary": summary,
                    "pr_url": "https://example.test/pr/1",
                    "head_sha": "0123456789abcdef0123456789abcdef01234567",
                },
            },
        ),
    )

    assert body["result"]["status"]["state"] == "completed"
    task = hub_store.get_task(task_id)
    assert task is not None and task.result is not None
    assert task.result["summary"] == summary
    assert hub_store.task_history(task_id)[-1].parts[0]["text"].startswith("Typed result recorded")


async def test_a_failed_result_is_reported_as_such(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)

    body = await post(
        client,
        "message/send",
        message(
            "tests will not pass",
            context_id=context_id,
            task_id=task_id,
            metadata={
                MetaKeys.KIND: "result",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-proto-res-2",
                MetaKeys.RESULT: {
                    "outcome": "failed",
                    "summary": "tests will not pass",
                },
            },
        ),
    )

    assert body["result"]["status"]["state"] == "failed"


@pytest.mark.parametrize(
    ("bad_result", "guidance"),
    [
        ("not a dict", "must be an object; use submit_result with the schema"),
        (None, "is required; use submit_result with the object"),
        (
            {"outcome": "invalid_outcome", "summary": "bad"},
            "Check the result shape in your assigned role guide",
        ),
    ],
)
async def test_a_result_requires_typed_result(
    client: httpx.AsyncClient, hub_store: HubStore, bad_result: Any, guidance: str
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)

    meta: dict[str, Any] = {
        MetaKeys.KIND: "result",
        MetaKeys.SCHEMA_VERSION: 1,
        MetaKeys.OPERATION_ID: "op-proto-res-bad",
    }
    if bad_result is not None:
        meta[MetaKeys.RESULT] = bad_result

    body = await post(
        client,
        "message/send",
        message(
            "done",
            context_id=context_id,
            task_id=task_id,
            metadata=meta,
        ),
        status_code=400,
    )

    assert body["error"]["code"] == -32602
    assert guidance in body["error"]["message"]


async def test_a_legacy_task_result_without_a_discriminator_points_to_the_guide(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)
    with database(hub_store.path) as connection:
        connection.execute("UPDATE task SET role = 'legacy' WHERE id = ?", (task_id,))
    body = await post(
        client,
        "message/send",
        message(
            "done",
            context_id=context_id,
            task_id=task_id,
            metadata={
                MetaKeys.KIND: "result",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "legacy-result",
                MetaKeys.RESULT: {"summary": "Done"},
            },
        ),
        status_code=400,
    )
    assert body["error"]["code"] == -32602
    assert "read get_role_guide for your assigned role" in body["error"]["message"]


@pytest.mark.parametrize("version", [None, 2, "private-version-content"])
async def test_mutation_schema_error_explains_wire_requirement(
    client: httpx.AsyncClient, hub_store: HubStore, version: int | str | None
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)
    meta: dict[str, Any] = {
        MetaKeys.KIND: "result",
        MetaKeys.OPERATION_ID: "version-check",
        MetaKeys.RESULT: {"outcome": "failed", "summary": "Blocked."},
    }
    if version is not None:
        meta[MetaKeys.SCHEMA_VERSION] = version
    body = await post(
        client,
        "message/send",
        message("done", context_id=context_id, task_id=task_id, metadata=meta),
        status_code=400,
    )
    assert body["error"]["code"] == -32602
    detail = body["error"]["message"]
    assert "must be integer 1" in detail and "check the bridge and hub versions" in detail
    assert "private-version-content" not in detail
    if version == 2:
        assert "got 2" in detail


HEAD = "0123456789abcdef0123456789abcdef01234567"


async def assigned_rebase(client: httpx.AsyncClient, store: HubStore) -> tuple[str, dict[str, Any]]:
    """Check Bob in, give him a rebase bound to HEAD, and return what NEXT delivered."""

    context_id = await join_worker(client, "bob")
    store.assign_task("bob", "rebase", "Rebase #7", "Bring #7 up to date", pr_head_sha=HEAD)
    stream = await client.post(
        "/a2a", json=rpc("message/stream", message("NEXT", context_id=context_id))
    )
    return context_id, sse_results(stream)[0]


async def test_a_rebase_assignment_carries_the_head_it_is_bound_to(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    _, task = await assigned_rebase(client, hub_store)

    assert task["metadata"][MetaKeys.ROLE] == "rebase"
    assert task["metadata"][MetaKeys.PR_HEAD_SHA] == HEAD
    assert task["status"]["message"]["metadata"][MetaKeys.PR_HEAD_SHA] == HEAD


def rebase_result(result: dict[str, Any], operation_id: str) -> dict[str, Any]:
    return {
        MetaKeys.KIND: "result",
        MetaKeys.SCHEMA_VERSION: 1,
        MetaKeys.OPERATION_ID: operation_id,
        MetaKeys.RESULT: result,
    }


async def test_a_rebase_result_is_validated_as_a_rebase(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task = await assigned_rebase(client, hub_store)
    # No pr_url: an implementer result would be refused for that; a rebase
    # of an existing PR needs none.
    result = {"outcome": "completed", "head_sha": HEAD, "summary": "Rebased, no conflicts"}

    body = await post(
        client,
        "message/send",
        message(
            "Rebased",
            context_id=context_id,
            task_id=task["id"],
            metadata=rebase_result(result, "op-rebase-1"),
        ),
    )

    stored = hub_store.get_task(task["id"])
    assert body["result"]["status"]["state"] == "completed"
    assert stored is not None and stored.result is not None
    assert stored.result["conflict_files"] == []
    assert stored.result["resolution_summary"] is None


async def test_a_rebase_claiming_conflicts_must_explain_them(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task = await assigned_rebase(client, hub_store)
    result = {
        "outcome": "completed",
        "head_sha": HEAD,
        "conflict_files": ["packages/hub/src/agent_hub/database.py"],
        "summary": "Rebased",
    }

    body = await post(
        client,
        "message/send",
        message(
            "Rebased",
            context_id=context_id,
            task_id=task["id"],
            metadata=rebase_result(result, "op-rebase-2"),
        ),
        status_code=400,
    )

    stored = hub_store.get_task(task["id"])
    assert "resolution_summary" in body["error"]["message"]
    assert stored is not None and stored.state is TaskState.WORKING


async def test_a_worker_cannot_act_on_another_workers_task(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    _, task_id = await assigned_context(client, hub_store)
    charlie = await join_worker(client, "charlie")

    body = await post(
        client,
        "message/send",
        message(
            "mine now",
            context_id=charlie,
            task_id=task_id,
            metadata={
                MetaKeys.KIND: "progress",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-act-1",
            },
        ),
    )

    assert body["error"]["code"] == -32602
    assert "not assigned" in body["error"]["message"]


@pytest.mark.parametrize("kind", ["progress", "result", "question"])
@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("other_task", [False, True])
async def test_bad_task_id_suggests_only_callers_open_task(
    client: httpx.AsyncClient, hub_store: HubStore, kind: str, held: bool, other_task: bool
) -> None:
    context = await join_worker(client, "bob")
    own = hub_store.assign_task("bob", "implementer", "Bob's task", "work") if held else None
    if other_task:
        await join_worker(client, "charlie")
        target = hub_store.assign_task("charlie", "implementer", "Secret title", "work").id
    else:
        target = "missing-task"
    method = "message/stream" if kind == "question" else "message/send"
    body = await post(
        client,
        method,
        message(
            "test",
            context_id=context,
            task_id=target,
            metadata={MetaKeys.KIND: kind, MetaKeys.SCHEMA_VERSION: 1},
        ),
    )
    error = body["error"]
    if other_task:
        assert error["code"] == -32602
        assert f"task {target} is not assigned to bob" in error["message"]
        assert "Secret title" not in error["message"]
    else:
        assert error["code"] == -32001
        assert f"task {target} not found" in error["message"]
    if own:
        assert f'You hold open task {own.id} ("Bob\'s task"); use that task_id.' in error["message"]
    else:
        assert "You hold no open task; call await_assignment." in error["message"]


async def test_tasks_get_returns_the_task_with_its_transcript(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)
    hub_store.record_progress(task_id, "bob", "branch pushed")

    body = await post(client, "tasks/get", {"id": task_id, "historyLength": 1})

    result = body["result"]
    assert result["id"] == task_id
    assert result["contextId"] == context_id
    assert [part["text"] for part in result["history"][0]["parts"]] == ["branch pushed"]


async def test_tasks_get_reports_an_unknown_task(client: httpx.AsyncClient) -> None:
    body = await post(client, "tasks/get", {"id": "missing"})

    assert body["error"]["code"] == -32001


async def test_tasks_cancel_ends_an_open_task_once(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    _, task_id = await assigned_context(client, hub_store)

    canceled = await post(client, "tasks/cancel", {"id": task_id})
    again = await post(client, "tasks/cancel", {"id": task_id})

    assert canceled["result"]["status"]["state"] == "canceled"
    assert again["error"]["code"] == -32002


async def test_unknown_methods_and_malformed_bodies_are_rejected(
    client: httpx.AsyncClient,
) -> None:
    unknown = await post(client, "tasks/resubscribe", {"id": "t"})
    unparsable = await client.post(
        "/a2a", content=b"{not json", headers={"Content-Type": "application/json"}
    )
    shapeless = await client.post("/a2a", json=[1, 2, 3])
    missing_params = await client.post(
        "/a2a", json={"jsonrpc": "2.0", "id": 1, "method": "tasks/get"}
    )

    assert unknown["error"]["code"] == -32601
    assert unparsable.json()["error"]["code"] == -32700
    assert shapeless.json()["error"]["code"] == -32600
    assert missing_params.json()["error"]["code"] == -32602


async def test_a_requested_timeout_is_clamped_to_the_configured_ceiling(
    client: httpx.AsyncClient,
) -> None:
    context_id = await join_worker(client, "bob")

    # The ceiling is 1s in the test settings; without clamping this would hang.
    response = await client.post(
        "/a2a",
        json=rpc(
            "message/stream",
            message("NEXT", context_id=context_id, metadata={MetaKeys.TIMEOUT_S: 9000}),
        ),
        timeout=10,
    )

    assert sse_results(response)[0]["metadata"][MetaKeys.TIMEOUT] is True


async def test_a_non_numeric_timeout_is_rejected(client: httpx.AsyncClient) -> None:
    context_id = await join_worker(client, "bob")

    body = await post(
        client,
        "message/stream",
        message("NEXT", context_id=context_id, metadata={MetaKeys.TIMEOUT_S: "soon"}),
    )

    assert body["error"]["code"] == -32602


@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)
@pytest.mark.parametrize("state", [TaskState.CANCELED, TaskState.FAILED])
async def test_manual_override_returns_terminal_task_to_question_stream(
    client: httpx.AsyncClient, hub_store: HubStore, state: TaskState
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)
    pending = asyncio.create_task(
        client.post(
            "/a2a",
            json=rpc(
                "message/stream",
                message(
                    "Which?",
                    context_id=context_id,
                    task_id=task_id,
                    metadata={MetaKeys.KIND: "question", MetaKeys.TIMEOUT_S: LIVENESS_S},
                ),
            ),
        )
    )
    await wait_until(
        lambda: (
            (t := hub_store.get_task(task_id)) is not None and t.state == TaskState.INPUT_REQUIRED
        ),
        "task to reach INPUT_REQUIRED",
    )
    hub_store.set_task_state(task_id, state, "Superseded")
    result = sse_results(await asyncio.wait_for(pending, LIVENESS_S))[0]
    assert result["kind"] == "task"
    assert result["status"]["state"] == state.value
    assert result["status"]["message"]["parts"][0]["text"] == "Superseded"
    assert result["status"]["message"]["metadata"] == {
        MetaKeys.KIND: "state_override",
        MetaKeys.STATE: state.value,
    }
    assert result["metadata"][MetaKeys.RESULT]["summary"] == "Superseded"


async def test_second_next_returns_held_task_with_already_held(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#326: a lost worker gets its held task back instead of timing out."""

    context_id, task_id = await assigned_context(client, hub_store)
    response = await client.post(
        "/a2a", json=rpc("message/stream", message("NEXT", context_id=context_id))
    )
    redelivered = sse_results(response)[0]
    assert redelivered["id"] == task_id
    assert redelivered["metadata"][MetaKeys.ALREADY_HELD] is True
    assert redelivered["status"]["message"]["metadata"][MetaKeys.ALREADY_HELD] is True


async def test_first_next_has_no_already_held_flag(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#326: fresh assignments stay unflagged; wire `hub.schema_version` stays 1."""

    context_id = await join_worker(client, "bob")
    hub_store.assign_task("bob", "implementer", "Fix #1", "Open a PR")
    response = await client.post(
        "/a2a", json=rpc("message/stream", message("NEXT", context_id=context_id))
    )
    assigned = sse_results(response)[0]
    assert MetaKeys.ALREADY_HELD not in (assigned.get("metadata") or {})
    assert "hub.schema_version" not in (assigned.get("metadata") or {})


async def test_progress_on_finished_task_names_held_task(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#326: finished-task errors name only the caller's held task."""

    context_id, first_id = await assigned_context(client, hub_store)
    first = hub_store.get_task(first_id)
    assert first is not None
    hub_store.submit_result(first_id, "bob", first.state.COMPLETED, "done")
    second = hub_store.assign_task("bob", "implementer", "Second", "Do second")
    # Drain the claim so the second task is held as working.
    second_response = await client.post(
        "/a2a", json=rpc("message/stream", message("NEXT", context_id=context_id))
    )
    assert sse_results(second_response)[0]["id"] == second.id
    body = await post(
        client,
        "message/send",
        message(
            "late note",
            context_id=context_id,
            task_id=first_id,
            metadata={
                MetaKeys.KIND: "progress",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-proto-held-prog",
            },
        ),
    )
    assert "already completed" in body["error"]["message"]
    assert second.id in body["error"]["message"]
    assert "use that task_id" in body["error"]["message"]


async def test_progress_on_finished_task_without_held_points_to_next(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, task_id = await assigned_context(client, hub_store)
    task = hub_store.get_task(task_id)
    assert task is not None
    hub_store.submit_result(task_id, "bob", task.state.COMPLETED, "done")
    body = await post(
        client,
        "message/send",
        message(
            "late note",
            context_id=context_id,
            task_id=task_id,
            metadata={
                MetaKeys.KIND: "progress",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-proto-noheld-prog",
            },
        ),
    )
    assert "hold no open task" in body["error"]["message"]
    assert "await_assignment" in body["error"]["message"]


async def test_result_on_finished_task_names_held_task(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, first_id = await assigned_context(client, hub_store)
    first = hub_store.get_task(first_id)
    assert first is not None
    hub_store.submit_result(first_id, "bob", first.state.COMPLETED, "done")
    second = hub_store.assign_task("bob", "implementer", "Second", "Do second")
    second_response = await client.post(
        "/a2a", json=rpc("message/stream", message("NEXT", context_id=context_id))
    )
    assert sse_results(second_response)[0]["id"] == second.id
    body = await post(
        client,
        "message/send",
        message(
            "again",
            context_id=context_id,
            task_id=first_id,
            metadata={
                MetaKeys.KIND: "result",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "op-proto-held-res",
                MetaKeys.RESULT: {"outcome": "failed", "summary": "again"},
            },
        ),
    )
    assert "already completed" in body["error"]["message"]
    assert second.id in body["error"]["message"]


async def test_rejected_task_calls_record_diagnostic_counts(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    context_id, held_id = await assigned_context(client, hub_store)
    other_context = await join_worker(client, "charlie")
    other = hub_store.assign_task("charlie", "implementer", "Other", "Private")
    assert other_context != context_id
    for task_id in ("mistyped-id", other.id):
        response = await client.post(
            "/a2a",
            json=rpc(
                "message/send",
                message(
                    "Still working",
                    context_id=context_id,
                    task_id=task_id,
                    metadata={MetaKeys.KIND: "progress"},
                ),
            ),
        )
        assert "error" in response.json()
    evidence = hub_store.assess_activity()["agents"]["bob"]
    assert evidence["failed_task_call_count"] == 2
    assert evidence["task_id"] == held_id
    assert not evidence["stalled"]
    assert "failed_task_call_count" not in hub_store.assess_activity()["agents"]["charlie"]


@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)
async def test_paced_next_preserves_hold_lease_and_stall_progress(
    client: httpx.AsyncClient, app: FastAPI, frozen_clock: FrozenClock
) -> None:
    hub_store: HubStore = app.state.store
    hub_store.start_workflow(DEFAULT_GOAL, policy={"stall_after_min": 1})
    context_id, task_id = await assigned_context(client, hub_store)
    next_request = rpc(
        "message/stream",
        message("NEXT", context_id=context_id, metadata={MetaKeys.TIMEOUT_S: LIVENESS_S}),
    )
    # First recovery is immediate even with a long hold requested.
    first = await asyncio.wait_for(client.post("/a2a", json=next_request), LIVENESS_S)
    assert sse_results(first)[0]["metadata"][MetaKeys.ALREADY_HELD]
    pending = asyncio.create_task(client.post("/a2a", json=next_request))
    await wait_until(
        lambda: hub_store.assess_activity()["agents"]["bob"].get("holding") == "await_assignment",
        "paced NEXT worker hold",
    )
    assert not pending.done()
    frozen_clock.advance(61)
    evidence = hub_store.assess_activity()["agents"]["bob"]
    assert evidence["holding"] == "await_assignment"
    assert evidence["reasons"] == ["no_task_progress"]
    assert evidence["redelivery_count"] == 2
    # A hold exempts expiry; heartbeats still renew the lease as before.
    agent = hub_store.agent_by_context(context_id)
    assert agent is not None
    before_task = hub_store.get_task(task_id)
    assert before_task is not None
    before = before_task.lease_expires
    assert hub_store.heartbeat("bob", agent.worker_instance_id, task_id)
    after_task = hub_store.get_task(task_id)
    assert after_task is not None and after_task.lease_expires != before
    hub_store.release_agent("bob")
    response = await asyncio.wait_for(pending, LIVENESS_S)
    assert sse_results(response)[0]["metadata"][MetaKeys.RELEASE]
    assert hub_store.assess_activity()["agents"]["bob"].get("holding") is None


async def test_invalid_worker_harness_mode_does_not_register(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    reply = await post(
        client,
        "message/send",
        message(
            "READY",
            metadata={
                MetaKeys.AGENT: "bob",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "invalid-mode",
                MetaKeys.HARNESS_MODE: "Print",
            },
        ),
    )
    assert reply["error"]["code"] == -32602
    assert MetaKeys.HARNESS_MODE in reply["error"]["message"]
    assert hub_store.agent_by_name("bob") is None


@pytest.mark.hub_settings(default_wait_s=900, max_wait_s=1600)
@pytest.mark.parametrize("question", [False, True], ids=["next", "question"])
@pytest.mark.parametrize("requested", [None, 1800, 20], ids=["omitted", "high", "low"])
@pytest.mark.parametrize(
    ("ad", "limit"),
    [
        (None, 100),
        ({"mode": "headless", "client_budget_s": 65}, 50),
        ({"mode": "headless", "client_budget_s": 1900}, 1600),
    ],
    ids=["old-client", "low-budget", "high-budget"],
)
async def test_worker_negotiated_hold_matches_the_activity_deadline(
    client: httpx.AsyncClient,
    hub_store: HubStore,
    monkeypatch: pytest.MonkeyPatch,
    question: bool,
    requested: float | None,
    ad: dict[str, Any] | None,
    limit: float,
) -> None:
    registration: dict[str, Any] = {
        MetaKeys.AGENT: "bob",
        MetaKeys.HARNESS: "codex",
        MetaKeys.HARNESS_SOURCE: "install",
        MetaKeys.SCHEMA_VERSION: 1,
        MetaKeys.OPERATION_ID: "hold-cap",
    }
    if ad is not None:
        registration[MetaKeys.WAIT_ADVERTISEMENT] = ad
    result = (await post(client, "message/send", message("READY", metadata=registration)))["result"]
    assert result["metadata"][MetaKeys.WAIT_PROFILE]["max_hold_s"] == limit

    context = result["contextId"]
    instance = result["metadata"][MetaKeys.WORKER_INSTANCE_ID]
    task_id = None
    meta: dict[str, Any] = {}
    expected = min(900 if requested is None else requested, limit)
    durations = []

    def capture(self: HubStore, timeout_s: float) -> None:
        activity = self.activity.worker("bob", instance)
        assert activity is not None
        hold = activity.active_hold(self.clock())
        assert hold is not None
        assert hold.kind == ("ask_orchestrator" if question else "await_assignment")
        durations.append((timeout_s, (hold.deadline - hold.started).total_seconds()))

    async def record_assignment(
        self: HubStore, context_id: str, timeout_s: float, **kw: Any
    ) -> None:
        capture(self, timeout_s)

    async def record_reply(
        self: HubStore, task_id: str, question_id: int, timeout_s: float, **kw: Any
    ) -> None:
        capture(self, timeout_s)

    if question:
        task = hub_store.assign_task("bob", "implementer", "title", "instructions")
        assert (await hub_store.await_assignment(context, timeout_s=0)) is not None
        task_id = task.id
        meta[MetaKeys.KIND] = "question"
        meta[MetaKeys.SCHEMA_VERSION] = 1
        monkeypatch.setattr(HubStore, "await_reply", record_reply)
    else:
        monkeypatch.setattr(HubStore, "await_assignment", record_assignment)
    if requested is not None:
        meta[MetaKeys.TIMEOUT_S] = requested
    response = await client.post(
        "/a2a",
        json=rpc(
            "message/stream",
            message(
                "Question?" if question else "NEXT",
                context_id=context,
                task_id=task_id,
                metadata=meta,
            ),
        ),
    )
    assert sse_results(response)[0]["metadata"][MetaKeys.TIMEOUT] is True
    assert durations == [(expected, expected + HOLD_GRACE_S)]


@pytest.mark.parametrize("timeout", [True, -1, "1", float("inf"), float("nan")])
async def test_a2a_rejects_invalid_hold_timeouts(client: httpx.AsyncClient, timeout: Any) -> None:
    import json

    context = await join_worker(client, "bob")
    body = rpc(
        "message/stream",
        message("NEXT", context_id=context, metadata={MetaKeys.TIMEOUT_S: timeout}),
    )
    # Use raw JSON to exercise the server's handling of non-finite values.
    response = await client.post("/a2a", content=json.dumps(body))
    assert response.json()["error"]["code"] == -32602
    assert MetaKeys.TIMEOUT_S in response.json()["error"]["message"]


async def test_invalid_worker_advertisement_does_not_register(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    reply = await post(
        client,
        "message/send",
        message(
            "READY",
            metadata={
                MetaKeys.AGENT: "bob",
                MetaKeys.SCHEMA_VERSION: 1,
                MetaKeys.OPERATION_ID: "invalid-ad",
                MetaKeys.WAIT_ADVERTISEMENT: {"mode": "headless", "client_budget_s": True},
            },
        ),
    )
    assert reply["error"]["code"] == -32602
    assert MetaKeys.WAIT_ADVERTISEMENT in reply["error"]["message"]
    assert hub_store.agent_by_name("bob") is None
