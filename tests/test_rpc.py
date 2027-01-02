"""The `/rpc` route: JSON-RPC envelope, validation, error codes, holds, and callers."""

import asyncio
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import httpx
import pytest
from agent_hub import create_app
from agent_hub.activity import HOLD_GRACE_S
from agent_hub.database import database
from agent_hub.gitlab_gate import GitLabGate, GlabResult
from agent_hub.merge_gate import CiStatus, GateReport, GhResult, MergeGate, MergeGateError, PrState
from agent_hub.orchestrator import OrchestratorOps
from agent_hub.rpc import (
    ACTOR_HEADER,
    CONFLICT,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    MERGE_GATE_UNAVAILABLE,
    METHOD_NOT_FOUND,
    NOT_FOUND,
    OPERATOR_HEADER,
    OPERATOR_REQUIRED,
    PAYLOAD_TOO_LARGE,
    SESSION_HEADER,
    SUPERSEDE_METHOD,
    RpcDispatcher,
    RpcError,
    require_operator,
)
from agent_hub.signals import EVENT_KEY
from agent_hub.store import TAKEOVER_REFUSED_REMEDY, DuplicateAgentError, EventRecord, HubStore
from agent_hub.sweeper import poll_ci_watches
from agent_hub.worktrees import WorktreeManager
from agent_hub_common import (
    MAX_MESSAGE_PART_BYTES,
    AgentProfile,
    EventKind,
    HubSettings,
    MetaKeys,
    ReviewerResult,
    ReviewerVerdict,
)
from conftest import (
    BASE_URL,
    CALLER_HEADERS,
    SESSION,
    TOKEN,
    MonotonicClock,
    join_worker,
    message,
    rpc,
)
from delivery_support import DeliveredForge, seed_delivery
from fastapi import FastAPI
from starlette.types import Message, Receive, Scope, Send
from timing import LIVENESS_S, FrozenClock, wait_until


def prepare_rpc_delivery(app: FastAPI, store: HubStore) -> str:
    cast(RpcDispatcher, app.state.rpc).ops.gate = DeliveredForge()
    return seed_delivery(store)


PR = "https://github.com/octo/sandbox/pull/7"
HEAD = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture(autouse=True)
def orchestrator_guides(settings: HubSettings) -> None:
    settings.guides_dir.mkdir(exist_ok=True)
    root = Path(__file__).resolve().parents[1] / "guides"
    for relative in ("orchestrator.md", "forge/orchestrator-github.md"):
        target = settings.guides_dir / relative
        target.parent.mkdir(exist_ok=True)
        target.write_bytes((root / relative).read_bytes())


async def call(
    client: httpx.AsyncClient, method: str, headers: dict[str, str] | None = None, **params: Any
) -> dict[str, Any]:
    response = await client.post("/rpc", json=rpc(method, params), headers=headers)
    assert response.status_code == 200
    return cast(dict[str, Any], response.json())


async def bare_call(
    app: FastAPI, method: str, headers: dict[str, str] | None = None, **params: Any
) -> dict[str, Any]:
    """Call with the bearer token and only the given headers, not the session's."""

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=BASE_URL,
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as bare:
        response = await bare.post("/rpc", json=rpc(method, params), headers=headers)
    assert response.status_code == 200
    return cast(dict[str, Any], response.json())


def error_of(body: dict[str, Any]) -> tuple[int, str]:
    assert "result" not in body, body
    return body["error"]["code"], body["error"]["message"]


async def test_rpc_requires_the_bearer_token(app: FastAPI) -> None:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as bare,
    ):
        assert (await bare.post("/rpc", json=rpc("get_state", {}))).status_code == 401
        wrong = {"Authorization": "Bearer wrong"}
        response = await bare.post("/rpc", json=rpc("get_state", {}), headers=wrong)
        assert response.status_code == 401
        good = {"Authorization": f"Bearer {TOKEN}", **CALLER_HEADERS}
        response = await bare.post("/rpc", json=rpc("get_state", {}), headers=good)
        assert response.json()["result"]["workflow"] is None


async def test_hub_status_is_compact_and_reports_open_work(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    dispatcher = cast(RpcDispatcher, app.state.rpc)
    dispatcher.hub_info = {
        "repo_root": "/repo",
        "origin": "git@github.com:example/repo.git",
        "forge": "github",
        "url": "http://hub.test",
        "default_branch": "main",
    }
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    task = hub_store.assign_task("bob", "implementer", "Build", "secret instructions")
    hub_store.open_question(task.id, "bob", "question text", "q1")
    headers = {ACTOR_HEADER: "alice", SESSION_HEADER: SESSION}
    await call(client, "hub.heartbeat", headers)
    result = (await call(client, "hub.status"))["result"]
    assert {
        key: result[key] for key in ("repo_root", "origin", "forge", "url", "default_branch")
    } == dispatcher.hub_info
    # A hub.json from before checkout scope (#147): its checkout is repo_root.
    assert (result["checkout"], result["name"], result["git_common_dir"]) == ("/repo", None, None)
    assert result["workflow"]["status"] == "active"
    assert result["orchestrator"]["name"] == "alice"
    assert result["orchestrator"]["session"] == SESSION
    assert result["orchestrator"]["last_seen"]
    legacy = ("name", "harness", "model", "status", "alive", "current_task")
    assert [{key: agent[key] for key in legacy} for agent in result["agents"]] == [
        {
            "name": "bob",
            "harness": "codex",
            "model": "gpt-6-sol",
            "status": "busy",
            "alive": True,
            "current_task": task.id,
        }
    ]
    # The stall assessment is additive (#144); bob is waiting on Alice's answer.
    assert result["agents"][0]["stalled"] is False
    assert result["agents"][0]["activity"]["reasons"] == []
    assert result["tasks"] == [
        {
            "id": task.id,
            "role": "implementer",
            "assignee": "bob",
            "state": "input-required",
            "pr_url": None,
            "head_sha": None,
            "workflow_id": task.workflow_id,
        }
    ]
    assert result["pending_questions"] == 1
    assert result["operator_questions"] == 0
    hub_store.ask_user("Operator question text", None, actor="alice", session=SESSION)
    assert (await call(client, "hub.status"))["result"]["operator_questions"] == 1
    assert "secret instructions" not in str(result)
    assert "question text" not in str(result)
    assert error_of(await call(client, "hub.status", unexpected=True)) == (
        INVALID_PARAMS,
        "hub.status takes no params",
    )


@pytest.mark.hub_settings(max_wait_s=1800)
@pytest.mark.parametrize(
    ("mode", "ad", "expected"),
    [
        (
            "print",
            None,
            {
                "harness": "claude-code",
                "mode": "fallback",
                "max_hold_s": 100.0,
                "client_budget_s": None,
            },
        ),
        (
            "print",
            {"mode": "print", "client_budget_s": 1900},
            {
                "harness": "claude-code",
                "mode": "print",
                "max_hold_s": 1780.0,
                "client_budget_s": 1900.0,
            },
        ),
    ],
    ids=["fallback", "full"],
)
async def test_hub_status_reports_the_negotiated_worker_wait_profile(
    app: FastAPI,
    client: httpx.AsyncClient,
    hub_store: HubStore,
    mode: str,
    ad: dict[str, Any] | None,
    expected: dict[str, Any],
) -> None:
    """#775: a joined worker's negotiated profile and launch mode reach status."""

    dispatcher = cast(RpcDispatcher, app.state.rpc)
    dispatcher.hub_info = {
        "repo_root": "/repo",
        "origin": "git@github.com:example/repo.git",
        "forge": "github",
        "url": "http://hub.test",
        "default_branch": "main",
    }
    metadata: dict[str, Any] = {
        MetaKeys.AGENT: "bob",
        MetaKeys.HARNESS: "claude-code",
        MetaKeys.HARNESS_SOURCE: "env",
        MetaKeys.HARNESS_MODE: mode,
        MetaKeys.SCHEMA_VERSION: 1,
        MetaKeys.OPERATION_ID: "status-profile",
        MetaKeys.WORKER_INSTANCE_ID: "bob-1",
    }
    if ad is not None:
        metadata[MetaKeys.WAIT_ADVERTISEMENT] = ad
    response = await client.post(
        "/a2a", json=rpc("message/send", message("READY", metadata=metadata))
    )
    assert response.status_code == 200
    joined = response.json()["result"]
    assert joined["metadata"][MetaKeys.WAIT_PROFILE]["mode"] == expected["mode"]

    result = (await call(client, "hub.status"))["result"]
    bob = next(agent for agent in result["agents"] if agent["name"] == "bob")
    assert bob["wait_profile"] == dict(expected) | {"launch_mode": mode}


@pytest.mark.hub_settings(max_wait_s=1800)
async def test_worker_rejoin_after_restart_without_launch_mode_reports_unknown(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: HubSettings,
    frozen_clock: FrozenClock,
) -> None:
    """#852: a restart gap is visible as unknown, not mistaken for a manual bridge."""

    dispatcher = cast(RpcDispatcher, app.state.rpc)
    dispatcher.hub_info = {
        "repo_root": "/repo",
        "origin": "git@github.com:example/repo.git",
        "forge": "github",
        "url": "http://hub.test",
        "default_branch": "main",
    }
    joined = await client.post(
        "/a2a",
        json=rpc(
            "message/send",
            message(
                "READY",
                metadata={
                    MetaKeys.AGENT: "bob",
                    MetaKeys.HARNESS: "claude-code",
                    MetaKeys.HARNESS_SOURCE: "env",
                    MetaKeys.HARNESS_MODE: "print",
                    MetaKeys.WAIT_ADVERTISEMENT: {"mode": "print", "client_budget_s": 1900},
                    MetaKeys.SCHEMA_VERSION: 1,
                    MetaKeys.OPERATION_ID: "restart-profile",
                    MetaKeys.WORKER_INSTANCE_ID: "bob-1",
                },
            ),
        ),
    )
    assert joined.status_code == 200
    before = (await call(client, "hub.status"))["result"]
    bob = next(agent for agent in before["agents"] if agent["name"] == "bob")
    assert bob["wait_profile"]["launch_mode"] == "print"

    restarted = create_app(settings)
    frozen_clock.install(restarted.state.store)
    cast(RpcDispatcher, restarted.state.rpc).hub_info = dispatcher.hub_info
    async with (
        restarted.router.lifespan_context(restarted),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=restarted),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as rejoined,
    ):
        response = await rejoined.post(
            "/a2a",
            json=rpc(
                "message/send",
                message(
                    "HEARTBEAT",
                    metadata={
                        MetaKeys.KIND: "heartbeat",
                        MetaKeys.AGENT: "bob",
                        MetaKeys.WORKER_INSTANCE_ID: "bob-1",
                        MetaKeys.WAIT_ADVERTISEMENT: {"mode": "print", "client_budget_s": 1900},
                        MetaKeys.SCHEMA_VERSION: 1,
                    },
                ),
            ),
        )
        assert response.status_code == 200
        assert response.json()["result"]["metadata"][MetaKeys.ACCEPTED] is True
        status = (await bare_call(restarted, "hub.status"))["result"]

    bob = next(agent for agent in status["agents"] if agent["name"] == "bob")
    assert bob["wait_profile"].get("launch_mode") == "unknown"
    assert bob["wait_profile"] == {
        "harness": "claude-code",
        "mode": "print",
        "max_hold_s": 1780.0,
        "client_budget_s": 1900.0,
        "launch_mode": "unknown",
    }


@pytest.mark.hub_settings(max_wait_s=1800)
async def test_orchestrator_rejoin_after_restart_without_launch_mode_reports_unknown(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: HubSettings,
    frozen_clock: FrozenClock,
) -> None:
    """#852 r1-3: Alice's restored session names an undeclared launch mode."""

    from agent_hub_common.waits import HARNESS_MODE_HEADER, WAIT_ADVERTISEMENT_HEADER

    joined = await call(
        client,
        "join",
        headers={HARNESS_MODE_HEADER: "print"},
        name="alice",
        profile={"harness": "claude-code", "harness_source": "env"},
    )
    assert joined["result"]["wait_profile"]["harness"] == "claude-code"

    restarted = create_app(settings)
    frozen_clock.install(restarted.state.store)
    cast(RpcDispatcher, restarted.state.rpc).hub_info = {
        "repo_root": "/repo",
        "origin": "git@github.com:example/repo.git",
        "forge": "github",
        "url": "http://hub.test",
        "default_branch": "main",
    }
    async with restarted.router.lifespan_context(restarted):
        heartbeat = await bare_call(
            restarted,
            "hub.heartbeat",
            headers=CALLER_HEADERS
            | {WAIT_ADVERTISEMENT_HEADER: '{"mode":"print","client_budget_s":1900}'},
        )
        assert heartbeat["result"] == {"ok": True}
        status = (await bare_call(restarted, "hub.status"))["result"]

    profile = status["orchestrator"]["wait_profile"]
    assert profile.get("launch_mode") == "unknown"
    assert profile == {
        "harness": "claude-code",
        "mode": "print",
        "max_hold_s": 1780.0,
        "client_budget_s": 1900.0,
        "launch_mode": "unknown",
    }


@pytest.mark.hub_settings(max_wait_s=1800)
async def test_hub_status_reports_the_orchestrator_wait_profile(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#775: Alice's session profile and launch mode are reported for status."""

    from agent_hub_common.waits import HARNESS_MODE_HEADER

    dispatcher = cast(RpcDispatcher, app.state.rpc)
    dispatcher.hub_info = {
        "repo_root": "/repo",
        "origin": "git@github.com:example/repo.git",
        "forge": "github",
        "url": "http://hub.test",
        "default_branch": "main",
    }
    joined = await call(
        client,
        "join",
        headers={HARNESS_MODE_HEADER: "print"},
        name="alice",
        profile={"harness": "claude-code", "harness_source": "env"},
    )
    assert joined["result"]["wait_profile"]["mode"] == "fallback"

    result = (await call(client, "hub.status"))["result"]
    assert result["orchestrator"]["wait_profile"] == {
        "harness": "claude-code",
        "mode": "fallback",
        "max_hold_s": 100.0,
        "client_budget_s": None,
        "launch_mode": "print",
    }


async def test_invalid_orchestrator_harness_mode_is_refused(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#775: the additive launch-mode header keeps the shared identifier vocabulary."""

    from agent_hub_common.waits import HARNESS_MODE_HEADER

    result = await call(
        client,
        "join",
        headers={HARNESS_MODE_HEADER: "Print"},
        name="alice",
        profile={"harness": "claude-code", "harness_source": "env"},
    )
    assert error_of(result) == (
        INVALID_REQUEST,
        f"{HARNESS_MODE_HEADER} must be a lowercase identifier",
    )
    assert hub_store.joined_orchestrator() is None


async def test_hub_status_projection_keeps_an_adversarial_note_and_gate_reading(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore, frozen_clock: FrozenClock
) -> None:
    """#653: raw notes travel in JSON, escaped views are additive, and gate reads show."""

    dispatcher = cast(RpcDispatcher, app.state.rpc)
    dispatcher.hub_info = {
        "repo_root": "/repo",
        "origin": "git@github.com:example/repo.git",
        "forge": "github",
        "url": "http://hub.test",
        "default_branch": "main",
    }
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    task = hub_store.assign_task("bob", "implementer", "Build", "secret instructions")
    note = "ANSI \x1b[2J, CR \r, NUL \x00\nnext line " + "y" * 2000
    hub_store.record_progress(task.id, "bob", note)
    hub_store.record_gate_reading(PR, HEAD, error_code=-32004, elapsed_s=0.5)
    frozen_clock.advance(75)

    result = (await call(client, "hub.status"))["result"]

    bob = next(agent for agent in result["agents"] if agent["name"] == "bob")
    assert bob["latest_note"] == note
    assert bob["current_task_role"] == "implementer"
    assert bob["last_progress_age_s"] == pytest.approx(75, abs=1)
    assert bob["last_progress_at"] is not None
    assert "\x1b" not in bob["latest_note_escaped"]
    assert "\x00" not in bob["latest_note_escaped"]
    assert "\\u001b" in bob["latest_note_escaped"]
    run = result["run"]
    assert run["current_task"]["id"] == task.id
    assert run["current_task"]["role"] == "implementer"
    assert run["age_s"] == pytest.approx(75, abs=1)
    assert result["gate"]["error_code"] == -32004
    assert result["gate"]["pr_url"] == PR
    assert result["gate"]["age_s"] == pytest.approx(75, abs=1)
    assert "secret instructions" not in str(result)


async def test_a_bridge_heartbeating_after_done_reads_as_finished_not_active(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#95: heartbeats keep the bridge connected but are never her activity."""

    # #264: last-call ordering must not depend on WSL wall-clock resync.
    hub_store.clock = MonotonicClock()
    dispatcher = cast(RpcDispatcher, app.state.rpc)
    dispatcher.hub_info = {
        "repo_root": "/repo",
        "origin": "git@github.com:example/repo.git",
        "forge": "github",
        "url": "http://hub.test",
        "default_branch": "main",
    }
    await call(
        client,
        "set_workflow_status",
        status="done",
        summary="Merged",
        run_id=prepare_rpc_delivery(app, hub_store),
    )
    for _ in range(3):
        assert (await call(client, "hub.heartbeat"))["result"] == {"ok": True}
    result = (await call(client, "hub.status"))["result"]
    # The legacy session block is unchanged: `last_seen` is bridge liveness.
    assert set(result["orchestrator"]) == {"name", "session", "last_seen"}
    alice = result["orchestrator_activity"]
    assert alice["state"] == "finished" and alice["bridge"] == "connected"
    assert alice["last_call"] == "set_workflow_status" and alice["last_call_restored"] is False
    assert alice["last_call_actor"] == "alice" and alice["last_call_at"]
    assert alice["stalled"] is False and alice["suppressed"] == "workflow_done"
    with database(hub_store.path) as connection:
        row = connection.execute(
            "SELECT actor, session, kind FROM orchestrator_last_call"
        ).fetchone()
    assert tuple(row) == ("alice", SESSION, "set_workflow_status")


async def test_hub_status_shows_known_review_pr_and_head(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    cast(RpcDispatcher, app.state.rpc).hub_info = {
        "repo_root": "/repo",
        "origin": "git@github.com:example/repo.git",
        "forge": "github",
        "url": "http://hub.test",
        "default_branch": "main",
    }
    hub_store.register_worker("bob", AgentProfile())
    hub_store.register_worker("dave", AgentProfile())
    implement = hub_store.assign_task("bob", "implementer", "Build", "build")
    hub_store.submit_result(
        implement.id,
        "bob",
        {
            "outcome": "completed",
            "summary": "done",
            "pr_url": PR,
            "head_sha": HEAD,
        },
    )
    other_head = "b" * 40
    second = hub_store.assign_task("dave", "implementer", "Update PR", "build")
    hub_store.submit_result(
        second.id,
        "dave",
        {
            "outcome": "completed",
            "summary": "done",
            "pr_url": PR,
            "head_sha": other_head,
        },
    )
    prior_review = hub_store.assign_task(
        "dave", "reviewer", "Prior review", "review", pr_head_sha=other_head
    )
    hub_store.submit_result(
        prior_review.id,
        "dave",
        {
            "verdict": "changes_requested",
            "summary": "needs changes",
            "pr_url": PR,
            "reviewed_head_sha": other_head,
        },
    )
    review = hub_store.assign_task("bob", "reviewer", "Review", "review", pr_head_sha=HEAD)
    unknown = hub_store.assign_task(
        "dave", "reviewer", "Review unknown", "review", pr_head_sha="c" * 40
    )
    result = (await call(client, "hub.status"))["result"]
    assert result["tasks"] == [
        {
            "id": review.id,
            "role": "reviewer",
            "assignee": "bob",
            "state": "submitted",
            "pr_url": PR,
            "head_sha": HEAD,
            "workflow_id": review.workflow_id,
        },
        {
            "id": unknown.id,
            "role": "reviewer",
            "assignee": "dave",
            "state": "submitted",
            "pr_url": None,
            "head_sha": "c" * 40,
            "workflow_id": unknown.workflow_id,
        },
    ]


async def test_bridge_call_rows_are_recorded_as_mcp_for_the_session_actor(
    app: FastAPI,
    hub_store: HubStore,
) -> None:
    app.state.accounting.enabled = True
    headers = {"Authorization": f"Bearer {TOKEN}", ACTOR_HEADER: "alice", SESSION_HEADER: SESSION}
    row = {
        "boundary": "mcp",
        "actor": "alice",
        "tool": "get_state",
        "outcome": "ok",
        "bytes_in": 55,
        "bytes_out": 120,
        "started": "2026-01-01T00:00:00Z",
        "finished": "2026-01-01T00:00:01Z",
        "status": None,
        "content_bytes": 100,
        "repeat_bytes": 0,
        "task_id": None,
    }
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL, headers=headers
        ) as client,
    ):
        assert (await call(client, "hub.record_calls", calls=[row]))["result"] == {
            "recorded": 1,
            "rejected": 0,
        }
        guide = {**row, "tool": "get_role_guide"}
        assert (await call(client, "hub.record_calls", calls=[guide]))["result"] == {
            "recorded": 1,
            "rejected": 0,
        }
        bad = {**row, "actor": "bob"}
        assert (await call(client, "hub.record_calls", calls=[bad, row]))["result"] == {
            "recorded": 1,
            "rejected": 1,
        }
        backwards = {**row, "started": "2026-01-01T00:00:02Z"}
        assert (await call(client, "hub.record_calls", calls=[backwards]))["result"] == {
            "recorded": 1,
            "rejected": 0,
        }
        assert (
            error_of(
                await call(client, "hub.record_calls", headers={SESSION_HEADER: ""}, calls=[row])
            )[0]
            == INVALID_REQUEST
        )
    with database(hub_store.path) as connection:
        rows = connection.execute("SELECT boundary, actor, content_bytes FROM call_log").fetchall()
    assert [tuple(row) for row in rows] == [("mcp", "alice", 100)] * 4


async def test_disabled_hub_identifies_accounting_as_off(
    client: httpx.AsyncClient,
) -> None:
    row = {
        "boundary": "mcp",
        "actor": "alice",
        "tool": "get_state",
        "outcome": "ok",
        "bytes_in": 55,
        "bytes_out": 120,
        "started": "2026-01-01T00:00:00Z",
        "finished": "2026-01-01T00:00:01Z",
        "status": None,
        "content_bytes": 100,
        "repeat_bytes": 0,
        "task_id": None,
    }
    result = await call(
        client,
        "hub.record_calls",
        headers={ACTOR_HEADER: "alice", SESSION_HEADER: SESSION},
        calls=[row],
    )
    assert result["result"] == {"recorded": 0, "rejected": 0, "disabled": True}


async def test_superseded_bridge_can_flush_accounting_without_reclaiming_session(
    app: FastAPI,
    client: httpx.AsyncClient,
    hub_store: HubStore,
) -> None:
    app.state.accounting.enabled = True
    old = {ACTOR_HEADER: "alice", SESSION_HEADER: SESSION}
    newer_session = "0d6f4b5e-1a2b-4c3d-8e9f-a0b1c2d3e4f5"
    new = {ACTOR_HEADER: "alice", SESSION_HEADER: newer_session}
    assert "result" in await call(client, "get_state", old)
    assert "result" in await call(client, "join", new, name="alice", takeover=True)
    row = {
        "boundary": "mcp",
        "actor": "alice",
        "tool": "get_state",
        "outcome": "ok",
        "bytes_in": 55,
        "bytes_out": 120,
        "started": "2026-01-01T00:00:00Z",
        "finished": "2026-01-01T00:00:01Z",
        "status": None,
        "content_bytes": 100,
        "repeat_bytes": 0,
        "task_id": None,
    }
    assert (await call(client, "hub.record_calls", old, calls=[row]))["result"] == {
        "recorded": 1,
        "rejected": 0,
    }
    dispatcher = cast(RpcDispatcher, app.state.rpc)
    assert dispatcher.orchestrator is not None
    assert dispatcher.orchestrator.session == newer_session
    assert error_of(await call(client, "get_state", old))[0] == CONFLICT
    app.state.accounting.flush()
    with database(hub_store.path) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM call_log WHERE boundary = 'mcp'"
        ).fetchone()
    assert count is not None and count[0] == 1


async def test_unknown_methods_and_malformed_requests_are_refused(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    body = await call(client, "no_such_method")
    assert body["id"] == 1
    code, message = error_of(body)
    assert code == METHOD_NOT_FOUND and "tool name supplied by the robomate bridge" in message
    # Operator methods exist only on a hub started by `robomate up`.
    assert error_of(await call(client, "hub.info"))[0] == METHOD_NOT_FOUND

    for payload in (
        [rpc("get_state", {})],  # no batches
        {"jsonrpc": "1.0", "id": 1, "method": "get_state"},
        {"jsonrpc": "2.0", "method": "get_state"},  # notifications have no reply
        {"jsonrpc": "2.0", "id": 1, "method": 7},
    ):
        response = await client.post("/rpc", json=payload)
        code, message = error_of(response.json())
        assert code == INVALID_REQUEST and "send a JSON-RPC 2.0 object" in message
    response = await client.post("/rpc", content=b"{not json")
    code, message = error_of(response.json())
    assert code == INVALID_REQUEST and "send a JSON-RPC 2.0 object" in message

    for params in ([1], None, "x"):
        # r1-1: an explicit null is not "no params"; wait_for_event would hold 100 s.
        for method in ("get_state", "wait_for_event"):
            request = {"jsonrpc": "2.0", "id": 2, "method": method, "params": params}
            assert error_of((await client.post("/rpc", json=request)).json()) == (
                INVALID_PARAMS,
                "params must be an object",
            )
    omitted = {"jsonrpc": "2.0", "id": "a", "method": "get_state"}
    body = (await client.post("/rpc", json=omitted)).json()
    assert body["id"] == "a" and body["result"]["workflow"]["status"] == "active"


async def test_every_json_rpc_id_is_echoed_and_other_ids_are_refused(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    # JSON-RPC 2.0 allows a string, a number, or null (the last two discouraged).
    for request_id in ("a", 7, 1.5, None):
        request = {"jsonrpc": "2.0", "id": request_id, "method": "get_state"}
        body = (await client.post("/rpc", json=request)).json()
        assert body["id"] == request_id and "result" in body, body
        request["method"] = "no_such_method"
        body = (await client.post("/rpc", json=request)).json()
        assert body["id"] == request_id and body["error"]["code"] == METHOD_NOT_FOUND
    for invalid_id in (True, {"a": 1}, [1]):
        invalid = {"jsonrpc": "2.0", "id": invalid_id, "method": "get_state"}
        body = (await client.post("/rpc", json=invalid)).json()
        assert body["id"] is None
        assert error_of(body)[0] == INVALID_REQUEST
    # r2-1: numbers Python parses as non-finite, sent raw since json= refuses them.
    for raw_id in ("1e400", "-1e400", "NaN", "Infinity"):
        raw = f'{{"jsonrpc": "2.0", "id": {raw_id}, "method": "get_state"}}'
        response = await client.post(
            "/rpc", content=raw, headers={"Content-Type": "application/json"}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["id"] is None
        assert error_of(body)[0] == INVALID_REQUEST


@pytest.mark.parametrize(
    ("method", "params", "field"),
    [
        ("check_merge_gate", {"pr_url": PR, "expected_head_sha": "abc"}, "expected_head_sha"),
        ("check_merge_gate", {"pr_url": PR, "expected_head_sha": HEAD + "0"}, "expected_head_sha"),
        (
            "assign_task",
            {
                "agent": "bob",
                "role": "reviewer",
                "title": "Review",
                "instructions": "Read it",
                "event_id": 1,
                "pr_head_sha": "not-a-sha",
            },
            "pr_head_sha",
        ),
        (
            "assign_task",
            {
                "agent": "bob",
                "role": "r",
                "title": "t",
                "instructions": "i",
                "event_id": 1,
                "lease_min": 0,
            },
            "lease_min",
        ),
        ("wait_for_event", {"timeout_s": 1801}, "timeout_s"),
        ("wait_for_event", {"timeout_s": -1}, "timeout_s"),
        ("wait_for_event", {"timeout_s": True}, "timeout_s"),
        ("wait_for_event", {"timeout_s": "NaN"}, "timeout_s"),
        ("set_task_state", {"task_id": "t", "state": "done", "note": "n"}, "state"),
        ("set_workflow_status", {"status": "finished", "summary": "s"}, "status"),
        ("reply", {"task_id": "t", "text": "hi"}, "message_id"),
    ],
)
async def test_params_are_validated_with_the_tool_constraints(
    client: httpx.AsyncClient, hub_store: HubStore, method: str, params: dict[str, Any], field: str
) -> None:
    code, text = error_of(await call(client, method, **params))

    assert code == INVALID_PARAMS
    assert "validation error" in text
    assert f"{field}:" in text
    assert "Correct the arguments using the tool schema" in text
    assert "input_value" not in text
    assert hub_store.tasks() == []


async def test_params_the_operation_does_not_take_are_refused(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    assert error_of(await call(client, "get_state", verbose=True)) == (
        INVALID_PARAMS,
        "unexpected params for get_state: ['verbose']",
    )
    # A bound method's own name for its instance is not a parameter either.
    assert error_of(await call(client, "release_agent", agent="bob", self=1)) == (
        INVALID_PARAMS,
        "unexpected params for release_agent: ['self']",
    )


class FailingGate:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def check(self, pr_url: str, expected_head_sha: str) -> None:
        raise self.error


async def test_errors_map_to_stable_codes_with_the_original_message(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    assert error_of(await call(client, "release_agent", agent="nobody")) == (
        NOT_FOUND,
        "unknown agent: nobody",
    )
    code, text = error_of(await call(client, "start_workflow"))
    assert code == CONFLICT and "wait for it to finish" in text
    code, text = error_of(
        await call(client, "start_workflow", statement="g", policy={"max_review_round": 5})
    )
    assert code == INVALID_PARAMS and "invalid workflow policy" in text

    hub_store.register_worker("bob", AgentProfile())
    event = hub_store.lease_next_event()
    assert event is not None
    code, text = error_of(
        await call(
            client,
            "assign_task",
            agent="bob",
            role="implementer",
            title="Big",
            instructions="x" * MAX_MESSAGE_PART_BYTES,
            event_id=event.id,
        )
    )
    assert code == PAYLOAD_TOO_LARGE and f"maximum is {MAX_MESSAGE_PART_BYTES} bytes" in text

    ops = cast(OrchestratorOps, app.state.orchestrator)
    ops.gate = cast(MergeGate, FailingGate(MergeGateError("the gh CLI is not on PATH")))
    assert error_of(await call(client, "check_merge_gate", pr_url=PR, expected_head_sha=HEAD)) == (
        MERGE_GATE_UNAVAILABLE,
        "the gh CLI is not on PATH",
    )
    ops.gate = cast(MergeGate, FailingGate(RuntimeError("unexpected")))
    assert error_of(await call(client, "check_merge_gate", pr_url=PR, expected_head_sha=HEAD)) == (
        INTERNAL_ERROR,
        "internal hub error; report the failed call to the operator",
    )


SANDBOX_ORIGIN = "git@gitlab-box.local:RoboNater/robomate-glab-sandbox.git"
MR = "https://gitlab-box.local/RoboNater/robomate-glab-sandbox/-/merge_requests/4"


@asynccontextmanager
async def serving(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}", **CALLER_HEADERS},
        ) as connected,
    ):
        yield connected


class RecordingCli:
    """Stands in for gh or glab: records each call and fails it."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def gh(self, args: Sequence[str]) -> GhResult:
        self.calls.append(list(args))
        return GhResult(1, "", "recorded")

    async def glab(self, args: Sequence[str]) -> GlabResult:
        self.calls.append(list(args))
        return GlabResult(1, "", "recorded")


@pytest.mark.parametrize(
    ("hub_info", "url", "first_call"),
    [
        (
            {"hub_id": "h", "origin": SANDBOX_ORIGIN, "forge": "gitlab"},
            MR,
            [
                "api",
                "projects/RoboNater%2Frobomate-glab-sandbox/merge_requests/4"
                "?include_diverged_commits_count=true",
                "--hostname=gitlab-box.local",
            ],
        ),
        (
            {"hub_id": "h", "origin": "git@github.com:octo/sandbox.git", "forge": "github"},
            PR,
            [
                "pr",
                "view",
                PR,
                "--json",
                "state,headRefOid,baseRefName,mergeable,mergeStateStatus,mergeCommit,"
                "body,closingIssuesReferences,url",
            ],
        ),
        (
            None,
            PR,
            [
                "pr",
                "view",
                PR,
                "--json",
                "state,headRefOid,baseRefName,mergeable,mergeStateStatus,mergeCommit,"
                "body,closingIssuesReferences,url",
            ],
        ),
    ],
)
async def test_check_merge_gate_is_dispatched_by_the_hubs_forge(
    settings: HubSettings,
    hub_info: dict[str, str] | None,
    url: str,
    first_call: list[str],
) -> None:
    app = create_app(settings, hub_info=hub_info)
    gate = cast(OrchestratorOps, app.state.orchestrator).gate
    cli = RecordingCli()
    if isinstance(gate, GitLabGate):
        gate.runner = cli.glab
    else:
        assert isinstance(gate, MergeGate)
        gate.runner = cli.gh

    async with serving(app) as client:
        code, text = error_of(
            await call(client, "check_merge_gate", pr_url=url, expected_head_sha=HEAD)
        )

    assert code == MERGE_GATE_UNAVAILABLE and "verify forge access from the hub" in text
    assert cli.calls == [first_call]


@pytest.mark.parametrize(
    "url",
    [
        PR,
        "https://gitlab.com/RoboNater/robomate-glab-sandbox/-/merge_requests/4",
        "https://gitlab-box.local/RoboNater/robomate-glab-scratch/-/merge_requests/4",
        "https://gitlab-box.local:8443/RoboNater/robomate-glab-sandbox/-/merge_requests/4",
        "http://gitlab-box.local/RoboNater/robomate-glab-sandbox/-/merge_requests/4",
    ],
)
async def test_a_gitlab_hub_refuses_another_projects_url_without_calling_glab(
    settings: HubSettings, url: str
) -> None:
    app = create_app(
        settings, hub_info={"hub_id": "h", "origin": SANDBOX_ORIGIN, "forge": "gitlab"}
    )
    gate = cast(GitLabGate, cast(OrchestratorOps, app.state.orchestrator).gate)
    cli = RecordingCli()
    gate.runner = cli.glab

    async with serving(app) as client:
        code, text = error_of(
            await call(client, "check_merge_gate", pr_url=url, expected_head_sha=HEAD)
        )

    assert code == MERGE_GATE_UNAVAILABLE
    assert text.startswith("refusing merge request URL")
    assert cli.calls == []


async def test_a_gitlab_hub_with_an_unsupported_origin_fails_the_gate_closed(
    settings: HubSettings,
) -> None:
    info = {"hub_id": "h", "origin": "https://gitlab-box.local:8443/a/b.git", "forge": "gitlab"}

    async with serving(create_app(settings, hub_info=info)) as client:
        code, text = error_of(
            await call(client, "check_merge_gate", pr_url=MR, expected_head_sha=HEAD)
        )

    assert code == MERGE_GATE_UNAVAILABLE
    assert text.startswith("the GitLab merge gate is unavailable: GitLab on HTTPS port 8443")


GITHUB_ORIGIN = "git@github.com:octo/sandbox.git"


@pytest.mark.parametrize(
    "url",
    [
        "https://gitlab.com/octo/sandbox/pull/7",
        "https://github.com/other/sandbox/pull/7",
        "https://github.com/octo/other/pull/7",
        "https://github.com/octo/sandbox2/pull/7",
        "https://github.com/octo/sandbox/pull/7/files",
        "https://user@github.com/octo/sandbox/pull/7",
        "https://github.com/octo/sandbox/pull/7?x=1",
        "https://github.com/octo/sandbox/pull/7#note",
        "https://github.com:8443/octo/sandbox/pull/7",
        "http://github.com/octo/sandbox/pull/7",
    ],
)
async def test_a_github_hub_refuses_another_repositorys_url_without_calling_gh(
    settings: HubSettings, url: str
) -> None:
    from agent_hub.merge_gate import MergeGate as BoundGate

    app = create_app(settings, hub_info={"hub_id": "h", "origin": GITHUB_ORIGIN, "forge": "github"})
    gate = cast(BoundGate, cast(OrchestratorOps, app.state.orchestrator).gate)
    cli = RecordingCli()
    gate.runner = cli.gh

    async with serving(app) as client:
        code, text = error_of(
            await call(client, "check_merge_gate", pr_url=url, expected_head_sha=HEAD)
        )

    assert code == MERGE_GATE_UNAVAILABLE
    assert text.startswith("refusing pull request URL")
    assert cli.calls == []


async def test_a_github_hub_with_an_unsupported_origin_fails_the_gate_closed(
    settings: HubSettings,
) -> None:
    info = {"hub_id": "h", "origin": "https://github.com:8443/octo/sandbox.git", "forge": "github"}

    async with serving(create_app(settings, hub_info=info)) as client:
        code, text = error_of(
            await call(client, "check_merge_gate", pr_url=PR, expected_head_sha=HEAD)
        )

    assert code == MERGE_GATE_UNAVAILABLE
    assert text.startswith("the GitHub merge gate is unavailable: GitHub on HTTPS port 8443")


@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)
async def test_wait_for_event_holds_the_request_until_an_event_arrives(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    held = asyncio.create_task(call(client, "wait_for_event", timeout_s=LIVENESS_S))
    await wait_until(
        lambda: hub_store.signals.waiting(EVENT_KEY) > 0,
        "wait_for_event hold to register",
    )
    assert not held.done()

    await join_worker(client, "bob")

    body = await asyncio.wait_for(held, LIVENESS_S)
    event = body["result"]["event"]
    assert event["kind"] == "agent_checked_in"
    assert event["payload"]["agent"] == "bob"
    assert event["delivery_attempts"] == 1
    assert hub_store.get_state()["unacked_delivered"][0]["delivery_id"] == event["delivery_id"]


@pytest.mark.parametrize("race_event", [False, True])
@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)
async def test_disconnected_rpc_releases_only_its_hold_and_delivery(
    app: FastAPI,
    client: httpx.AsyncClient,
    hub_store: HubStore,
    monkeypatch: pytest.MonkeyPatch,
    race_event: bool,
) -> None:
    dropped = asyncio.Event()

    async def disconnecting_app(scope: Scope, receive: Receive, send: Send) -> None:
        body_pending = True

        async def receive_or_disconnect() -> Message:
            nonlocal body_pending
            if body_pending:
                message = await receive()
                body_pending = message.get("more_body", False)
                return message
            await dropped.wait()
            return {"type": "http.disconnect"}

        await app(scope, receive_or_disconnect, send)

    await call(client, "hub.heartbeat")
    hub_store.register_worker("bob")
    prior = (await call(client, "wait_for_event", timeout_s=0))["result"]["event"]
    hub_store.register_worker("charlie")
    other = (await call(client, "wait_for_event", timeout_s=0))["result"]["event"]
    original_lease = HubStore.lease_next_event

    def lease_while_disconnecting(
        store: HubStore, lease_s: float | None = None, *, nudge_if_idle: bool = False
    ) -> EventRecord | None:
        event = original_lease(store, lease_s, nudge_if_idle=nudge_if_idle)
        if event is not None:
            dropped.set()
        return event

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=disconnecting_app),
        base_url=BASE_URL,
        headers={"Authorization": f"Bearer {TOKEN}", **CALLER_HEADERS},
    ) as dropping_client:
        held = asyncio.create_task(
            call(
                dropping_client,
                "wait_for_event",
                timeout_s=LIVENESS_S,
                ack=prior["delivery_id"],
            )
        )
        try:
            await wait_until(lambda: hub_store.signals.waiting(EVENT_KEY), "the wait to park")
            if race_event:
                monkeypatch.setattr(HubStore, "lease_next_event", lease_while_disconnecting)
                hub_store.register_worker("dana")
            else:
                dropped.set()
            body = await asyncio.wait_for(held, LIVENESS_S)
            assert error_of(body) == (CONFLICT, "orchestrator call cancelled")
        finally:
            held.cancel()
            await asyncio.gather(held, return_exceptions=True)

    activity = hub_store.status_summary()["orchestrator_activity"]
    assert activity["holding"] is None
    assert activity["bridge"] == "connected"
    assert activity["heartbeat_age_s"] is not None
    assert hub_store.signals.waiting(EVENT_KEY) == 0
    assert not hub_store.ack_event(prior["delivery_id"])
    # Retry as the same session before takeover can expire all leases.
    retried = (await call(client, "wait_for_event", timeout_s=0))["result"]["event"]
    if race_event:
        assert retried is not None
        assert retried["payload"]["agent"] == "dana"
        assert retried["delivery_attempts"] == 2
    else:
        assert retried is None
    outstanding = {
        event["delivery_id"]: event["delivery_expires"]
        for event in hub_store.get_state()["unacked_delivered"]
    }
    assert outstanding[other["delivery_id"]] == other["delivery_expires"]


async def test_wait_for_event_times_out_with_a_null_event(client: httpx.AsyncClient) -> None:
    started = time.monotonic()

    body = await call(client, "wait_for_event", timeout_s=0.2)

    assert body["result"] == {"event": None}
    assert time.monotonic() - started >= 0.2


async def test_active_orchestrator_keeps_delivery_through_merge_gate_and_pacing(
    app: FastAPI,
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
    frozen_clock: FrozenClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cast(OrchestratorOps, app.state.orchestrator).gate = DeliveredForge()
    await join_worker(client, "bob")
    event = (await call(client, "wait_for_event", timeout_s=0))["result"]["event"]

    frozen_clock.advance(settings.event_lease_s * 0.75)
    assert "result" in await call(client, "check_merge_gate", pr_url=PR, expected_head_sha=HEAD)
    frozen_clock.advance(settings.event_lease_s * 0.75)
    assert hub_store.lease_next_event() is None
    assert (await call(client, "wait_for_event", timeout_s=0))["result"]["event"] is None

    frozen_clock.advance(settings.event_lease_s * 0.75)
    [held] = hub_store.get_state()["unacked_delivered"]
    assert held["delivery_id"] == event["delivery_id"]
    assert held["delivery_attempts"] == 1
    ack = await call(client, "wait_for_event", timeout_s=0, ack=event["delivery_id"])
    assert ack["result"]["event"] is None
    assert hub_store.get_state()["unacked_delivered"] == []
    assert "Late ack" not in caplog.text


@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)
@pytest.mark.parametrize("wake_on", ["progress", "ci_settled"])
async def test_connected_pacing_wait_keeps_its_delivery_leased(
    app: FastAPI,
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    wake_on: str,
) -> None:
    class CiForge(DeliveredForge):
        ci = CiStatus.PENDING

        async def check(
            self, pr_url: str, expected_head_sha: str, *, wait: bool = True
        ) -> GateReport:
            return replace(self.reading(pr_url, expected_head_sha), ci=self.ci)

    gate = CiForge(PrState.OPEN)
    await join_worker(client, "bob")
    first = (await call(client, "wait_for_event", timeout_s=0))["result"]["event"]
    if wake_on == "ci_settled":
        app.state.orchestrator.gate = gate
        review = hub_store.assign_task("bob", "reviewer", "Review", "Review it", pr_head_sha=HEAD)
        hub_store.submit_result(
            review.id,
            "bob",
            ReviewerResult(
                verdict=ReviewerVerdict.APPROVED,
                pr_url=PR,
                reviewed_head_sha=HEAD,
                summary="Approved",
            ),
        )
        delivery = await call(client, "wait_for_event", timeout_s=0, ack=first["delivery_id"])
        first = delivery["result"]["event"]
        assert first["kind"] == "task_completed"
        assert first["payload"]["task_id"] == review.id
        reading = await call(client, "check_merge_gate", pr_url=PR, expected_head_sha=HEAD)
        assert reading["result"]["ci"] == "pending"

    half_lease = settings.event_lease_s / 2
    tick = asyncio.Event()
    timer_started = asyncio.Event()
    original_wait = asyncio.wait

    async def wait(
        tasks: Sequence[asyncio.Task[Any]],
        *,
        timeout: float | None = None,
        return_when: str = asyncio.ALL_COMPLETED,
    ) -> tuple[set[asyncio.Task[Any]], set[asyncio.Task[Any]]]:
        if timeout == half_lease and not tick.is_set():
            timer_started.set()
            await tick.wait()
            return set(), set(tasks)
        return await original_wait(tasks, timeout=timeout, return_when=return_when)

    monkeypatch.setattr(asyncio, "wait", wait)
    held = asyncio.create_task(call(client, "wait_for_event", timeout_s=LIVENESS_S))
    try:
        await wait_until(lambda: hub_store.signals.waiting(EVENT_KEY), "the pacing wait to park")
        assert timer_started.is_set()
        frozen_clock.advance(half_lease)
        tick.set()
        await wait_until(
            lambda: (
                hub_store.get_state()["unacked_delivered"][0]["delivery_expires"]
                > first["delivery_expires"]
            ),
            "the connected wait to renew the delivery",
        )
        frozen_clock.advance(half_lease + 1)
        if wake_on == "ci_settled":
            gate.ci = CiStatus.PASS
            await poll_ci_watches(hub_store, gate)
        else:
            hub_store.append_event(EventKind.TASK_PROGRESS, {})
        body = await asyncio.wait_for(held, LIVENESS_S)
        settled = body["result"]["event"]
        assert settled["kind"] == ("ci_settled" if wake_on == "ci_settled" else "task_progress")
        if wake_on == "ci_settled":
            assert settled["payload"]["head_sha"] == HEAD
            assert settled["payload"]["ci"] == "pass"
        assert settled["id"] != first["id"]
        [source] = [
            event
            for event in hub_store.get_state()["unacked_delivered"]
            if event["id"] == first["id"]
        ]
        assert source["delivery_id"] == first["delivery_id"]
        assert source["delivery_attempts"] == 1
        assert hub_store.ack_event(first["delivery_id"])
        assert "Late ack" not in caplog.text
    finally:
        held.cancel()
        await asyncio.gather(held, return_exceptions=True)


async def test_ack_of_an_expired_delivery_still_acks_it(
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
    frozen_clock: FrozenClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #50: an action that outlives the delivery lease is not redone.
    await join_worker(client, "bob")
    delivered = (await call(client, "wait_for_event", timeout_s=0))["result"]["event"]
    frozen_clock.advance(settings.event_lease_s + 1)

    body = await call(client, "wait_for_event", timeout_s=0, ack=delivered["delivery_id"])

    assert body["result"] == {"event": None}
    state = hub_store.get_state()
    assert state["unacked_delivered"] == [] and state["queued_events"] == 0
    assert f"Late ack for event {delivered['id']}" in caplog.text


@pytest.mark.hub_settings(call_accounting=True)
async def test_an_expired_delivery_is_redelivered_without_an_ack(
    client: httpx.AsyncClient, settings: HubSettings, frozen_clock: FrozenClock
) -> None:
    await join_worker(client, "bob")
    first = (await call(client, "wait_for_event", timeout_s=0))["result"]["event"]
    frozen_clock.advance(settings.event_lease_s * 0.75)
    # The bridge can keep sending heartbeats and flushing rows after Alice goes silent.
    assert "result" in await call(client, "hub.heartbeat")
    row = {
        "boundary": "mcp",
        "actor": "alice",
        "tool": "wait_for_event",
        "outcome": "event",
        "bytes_in": 55,
        "bytes_out": 120,
        "started": first["delivered_at"],
        "finished": first["delivered_at"],
        "status": None,
        "content_bytes": 100,
        "repeat_bytes": 0,
        "task_id": None,
    }
    assert (await call(client, "hub.record_calls", calls=[row]))["result"] == {
        "recorded": 1,
        "rejected": 0,
    }
    frozen_clock.advance(settings.event_lease_s * 0.5)

    again = (await call(client, "wait_for_event", timeout_s=0))["result"]["event"]

    assert again is not None
    assert again["id"] == first["id"]
    assert again["delivery_attempts"] == 2
    assert again["delivery_id"] != first["delivery_id"]


async def test_the_callers_session_is_recorded_for_orchestrator_calls(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    dispatcher = cast(RpcDispatcher, app.state.rpc)
    assert dispatcher.orchestrator is None

    headers = {ACTOR_HEADER: "alice", SESSION_HEADER: SESSION.upper()}
    await call(client, "get_state", headers=headers)
    first = dispatcher.orchestrator
    assert first is not None
    assert (first.actor, first.session) == ("alice", SESSION)
    assert first.last_seen.tzinfo is not None

    newer = "0d6f4b5e-1a2b-4c3d-8e9f-a0b1c2d3e4f5"
    assert "result" in await call(
        client, "join", {ACTOR_HEADER: "alice", SESSION_HEADER: newer}, name="alice", takeover=True
    )
    await call(
        client,
        "log_decision",
        {ACTOR_HEADER: "alice", SESSION_HEADER: newer},
        summary="s",
        rationale="r",
    )
    assert dispatcher.orchestrator is not None
    assert dispatcher.orchestrator.session == newer


async def test_heartbeat_fences_old_session_and_releases_delivery(
    app: FastAPI,
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
    frozen_clock: FrozenClock,
) -> None:
    old = {ACTOR_HEADER: "alice", SESSION_HEADER: SESSION}
    new = {
        ACTOR_HEADER: "alice",
        SESSION_HEADER: "0d6f4b5e-1a2b-4c3d-8e9f-a0b1c2d3e4f5",
    }
    hub_store.register_worker("bob", AgentProfile())
    first = (await call(client, "wait_for_event", old, timeout_s=0))["result"]["event"]
    assert first is not None
    assert (await call(client, "hub.heartbeat", old))["result"] == {"ok": True}
    frozen_clock.advance(settings.event_lease_s / 2)
    state = (await call(client, "get_state", old))["result"]
    assert state["unacked_delivered"][0]["delivery_expires"] > first["delivery_expires"]
    assert hub_store.lease_next_event() is None

    assert "result" in await call(client, "join", new, name="alice", takeover=True)
    assert (await call(client, "hub.heartbeat", new))["result"] == {"ok": True}
    again = (await call(client, "wait_for_event", new, timeout_s=0))["result"]["event"]
    assert again["id"] == first["id"] and again["delivery_attempts"] == 2
    assert error_of(await call(client, "get_state", old)) == (
        CONFLICT,
        "superseded by a newer orchestrator session",
    )
    assert error_of(await call(client, "hub.heartbeat", old)) == (
        CONFLICT,
        "superseded by a newer orchestrator session",
    )
    assert error_of(await call(client, "hub.heartbeat", old, detach=True)) == (
        CONFLICT,
        "superseded by a newer orchestrator session",
    )
    assert hub_store.status_summary()["orchestrator_activity"]["bridge"] == "connected"
    assert error_of(await bare_call(app, "hub.heartbeat"))[0] == INVALID_REQUEST
    assert error_of(await call(client, "hub.heartbeat", new, unexpected=True)) == (
        INVALID_PARAMS,
        "hub.heartbeat accepts only detach",
    )
    assert error_of(await call(client, "hub.heartbeat", new, detach="true")) == (
        INVALID_PARAMS,
        "detach must be a boolean",
    )


async def test_superseded_held_call_releases_event_it_received_after_takeover(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    dispatcher = cast(RpcDispatcher, app.state.rpc)
    started = asyncio.Event()
    resume = asyncio.Event()
    original = dispatcher._operations["wait_for_event"]

    async def delayed(**params: Any) -> Any:
        started.set()
        await resume.wait()
        return await original(**params)

    dispatcher._operations["wait_for_event"] = delayed
    old = {ACTOR_HEADER: "alice", SESSION_HEADER: SESSION}
    new = {
        ACTOR_HEADER: "alice",
        SESSION_HEADER: "0d6f4b5e-1a2b-4c3d-8e9f-a0b1c2d3e4f5",
    }
    held = asyncio.create_task(call(client, "wait_for_event", old, timeout_s=0))
    await asyncio.wait_for(started.wait(), LIVENESS_S)
    assert "result" in await call(client, "join", new, name="alice", takeover=True)
    hub_store.register_worker("bob", AgentProfile())
    resume.set()
    assert error_of(await held) == (CONFLICT, "superseded by a newer orchestrator session")
    repeated = (await call(client, "wait_for_event", new, timeout_s=0))["result"]["event"]
    assert repeated["kind"] == "agent_checked_in"
    assert repeated["delivery_attempts"] == 2


async def test_malformed_caller_headers_are_refused(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    for headers in (
        {ACTOR_HEADER: "alice"},
        {SESSION_HEADER: SESSION},
        {ACTOR_HEADER: " ", SESSION_HEADER: SESSION},
        {ACTOR_HEADER: "a" * 129, SESSION_HEADER: SESSION},
        {ACTOR_HEADER: "alice", SESSION_HEADER: "not-a-uuid"},
    ):
        body = await bare_call(app, "log_decision", headers, summary="s", rationale="r")
        assert error_of(body)[0] == INVALID_REQUEST
    assert cast(RpcDispatcher, app.state.rpc).orchestrator is None
    with database(hub_store.path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM decision").fetchone()[0] == 0


def audit_rows(store: HubStore) -> list[tuple[Any, ...]]:
    with database(store.path) as connection:
        rows = connection.execute(
            "SELECT actor, session, method, outcome FROM rpc_audit ORDER BY id"
        ).fetchall()
    return [tuple(row) for row in rows]


async def test_orchestrator_operations_require_the_caller_headers(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#128: the bearer token alone, which every agent holds, names no caller."""

    dispatcher = cast(RpcDispatcher, app.state.rpc)
    dispatcher.hub_info = {
        "repo_root": "/repo",
        "origin": "o",
        "forge": "github",
        "url": BASE_URL,
        "default_branch": "main",
    }
    for method, params in (
        ("get_state", {}),
        ("wait_for_event", {"timeout_s": 0}),
        ("log_decision", {"summary": "s", "rationale": "r"}),
        ("set_workflow_status", {"status": "escalated", "summary": "s"}),
    ):
        code, text = error_of(await bare_call(app, method, **params))
        assert code == INVALID_REQUEST and ACTOR_HEADER in text, method
    assert dispatcher.orchestrator is None
    assert hub_store.get_state()["workflow"]["status"] == "active"
    # Read-only operator views stay open to the bearer token.
    assert "result" in await bare_call(app, "hub.info")
    assert "result" in await bare_call(app, "hub.status")

    logged = await call(client, "log_decision", summary="s", rationale="r")
    assert "result" in logged
    await call(client, "get_state")
    await call(client, "wait_for_event", timeout_s=0)

    refused = f"error {INVALID_REQUEST}"
    assert audit_rows(hub_store) == [
        (None, None, "log_decision", refused),
        (None, None, "set_workflow_status", refused),
        ("alice", SESSION, "log_decision", "ok"),
    ]


async def test_decisions_record_the_caller(client: httpx.AsyncClient, hub_store: HubStore) -> None:
    await call(client, "set_workflow_status", status="paused", summary="Hold")
    await call(client, "log_decision", summary="Plan", rationale="Why", key="k")

    with database(hub_store.path) as connection:
        rows = connection.execute(
            "SELECT summary, actor, session FROM decision ORDER BY id"
        ).fetchall()
    assert [tuple(row) for row in rows] == [("Hold", "alice", SESSION), ("Plan", "alice", SESSION)]
    assert [row[2:] for row in audit_rows(hub_store)] == [
        ("set_workflow_status", "ok"),
        ("log_decision", "ok"),
    ]


async def test_a_session_takeover_leaves_an_audit_row(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    newer = "0d6f4b5e-1a2b-4c3d-8e9f-a0b1c2d3e4f5"
    await call(client, "get_state")
    await call(
        client,
        "join",
        {ACTOR_HEADER: "mallory", SESSION_HEADER: newer},
        name="mallory",
        takeover=True,
    )
    assert error_of(await call(client, "log_decision", summary="s", rationale="r"))[0] == CONFLICT

    assert audit_rows(hub_store) == [
        ("mallory", newer, SUPERSEDE_METHOD, "ok"),
        ("mallory", newer, "join", "ok"),
        ("alice", SESSION, "log_decision", f"error {CONFLICT}"),
    ]
    with database(hub_store.path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM decision").fetchone()[0] == 0


def test_require_operator_accepts_only_the_operator_token() -> None:
    require_operator({OPERATOR_HEADER: " secret "}, "secret")
    for headers, expected in (
        ({}, "secret"),
        ({OPERATOR_HEADER: "wrong"}, "secret"),
        ({OPERATOR_HEADER: "secret"}, None),
    ):
        with pytest.raises(RpcError) as raised:
            require_operator(headers, expected)
        assert raised.value.code == OPERATOR_REQUIRED


async def test_ask_user_holds_the_question_and_escalates_once(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#129: each question is kept, and every ask leaves a decision naming the asker."""

    first = await call(client, "ask_user", question="Merge or wait?", options=["merge", "wait"])
    second = await call(client, "ask_user", question="And the follow-up?")
    assert first["result"] == {"question_id": 1}
    assert second["result"] == {"question_id": 2}
    assert hub_store.get_state()["workflow"]["status"] == "escalated"
    with database(hub_store.path) as connection:
        decisions = connection.execute(
            "SELECT summary, rationale, actor, session FROM decision ORDER BY id"
        ).fetchall()
        asked = connection.execute(
            "SELECT actor, session, answer, answered, answered_by FROM operator_question"
        ).fetchall()
    assert [tuple(row) for row in decisions] == [
        ("Asked the operator question 1", "Workflow status set to escalated", "alice", SESSION),
        (
            "Asked the operator question 2",
            "Workflow already escalated; question added",
            "alice",
            SESSION,
        ),
    ]
    assert [tuple(row) for row in asked] == [("alice", SESSION, None, None, None)] * 2
    assert [row[2:] for row in audit_rows(hub_store)] == [("ask_user", "ok"), ("ask_user", "ok")]

    # Read with the bearer token alone: no caller headers, and no audit rows.
    listed = (await bare_call(app, "hub.questions"))["result"]["questions"]
    assert [(q["question_id"], q["question"], q["options"], q["actor"]) for q in listed] == [
        (1, "Merge or wait?", ["merge", "wait"], "alice"),
        (2, "And the follow-up?", None, "alice"),
    ]
    assert (await bare_call(app, "hub.operator_answer", question_id=1))["result"] == {
        "question_id": 1,
        "question": "Merge or wait?",
        "status": "unanswered",
        "answer": None,
        "answered": None,
        "workflow_id": hub_store.get_state()["workflow"]["id"],
        "run_id": hub_store.get_state()["run_id"],
        "workflow_status": "escalated",
        "terminal": False,
    }
    assert len(audit_rows(hub_store)) == 2


OPERATOR_TOKEN = "operator-secret-for-tests"
OPERATOR = {OPERATOR_HEADER: OPERATOR_TOKEN}


async def test_hub_report_requires_operator_and_has_no_read_side_effects(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    run_id = hub_store.get_state()["run_id"]
    assert error_of(await bare_call(app, "hub.report", OPERATOR))[0] == OPERATOR_REQUIRED
    cast(RpcDispatcher, app.state.rpc).operator_token = OPERATOR_TOKEN
    with database(hub_store.path) as connection:
        before = list(connection.iterdump())
    for headers in (None, CALLER_HEADERS, {OPERATOR_HEADER: "wrong"}):
        assert error_of(await bare_call(app, "hub.report", headers))[0] == OPERATOR_REQUIRED
    for params in ({"run_id": None}, {"run_id": 1}, {"run_id": "../report.md"}, {"extra": True}):
        assert error_of(await bare_call(app, "hub.report", OPERATOR, **params))[0] == INVALID_PARAMS
    response = await bare_call(app, "hub.report", OPERATOR, run_id="19990101_deadbeef")
    assert error_of(response)[0] == NOT_FOUND
    result = (await bare_call(app, "hub.report", OPERATOR, run_id=run_id))["result"]
    assert result["markdown"].startswith("# Draft run report")
    assert run_id in result["markdown"]
    with database(hub_store.path) as connection:
        assert list(connection.iterdump()) == before


async def test_hub_answer_needs_the_operator_and_answers_once(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#130: only the operator answers, once, and the orchestrator hears of it."""

    cast(RpcDispatcher, app.state.rpc).operator_token = OPERATOR_TOKEN
    code, message = error_of(await bare_call(app, "hub.answer", question_id=1, answer="yes"))
    assert code == OPERATOR_REQUIRED and "ask the operator to run" in message
    await call(client, "ask_user", question="Merge?")

    # The bearer token every agent holds is not enough, nor are an
    # orchestrator's caller headers or a wrong operator token.
    for headers in (None, CALLER_HEADERS, {OPERATOR_HEADER: "wrong"}):
        body = await bare_call(app, "hub.answer", headers, question_id=1, answer="yes")
        assert error_of(body)[0] == OPERATOR_REQUIRED
    assert (await bare_call(app, "hub.operator_answer", question_id=1))["result"][
        "status"
    ] == "unanswered"

    answered = await bare_call(app, "hub.answer", OPERATOR, question_id=1, answer="yes")
    assert answered["result"]["question_id"] == 1
    read = (await bare_call(app, "hub.operator_answer", question_id=1))["result"]
    assert read == {
        "question_id": 1,
        "question": "Merge?",
        "status": "answered",
        "answer": "yes",
        "answered": answered["result"]["answered"],
        "workflow_id": hub_store.get_state()["workflow"]["id"],
        "run_id": hub_store.get_state()["run_id"],
        "workflow_status": "escalated",
        "terminal": False,
    }
    with database(hub_store.path) as connection:
        row = connection.execute(
            "SELECT answer, answered, answered_by FROM operator_question WHERE id = 1"
        ).fetchone()
    assert tuple(row) == ("yes", read["answered"], "operator")
    assert (await bare_call(app, "hub.questions"))["result"] == {"questions": []}

    event = (await call(client, "wait_for_event", timeout_s=0))["result"]["event"]
    assert event["kind"] == EventKind.USER_ANSWERED.value
    assert event["payload"] == {"question_id": 1, "answer": "yes"}

    again = await bare_call(app, "hub.answer", OPERATOR, question_id=1, answer="no")
    assert error_of(again) == (CONFLICT, "operator question 1 is already answered")
    assert (await bare_call(app, "hub.operator_answer", question_id=1))["result"]["answer"] == "yes"
    assert [row[:3] for row in audit_rows(hub_store)][-5:] == [
        (None, None, "hub.answer"),
        ("alice", SESSION, "hub.answer"),
        (None, None, "hub.answer"),
        ("operator", None, "hub.answer"),
        ("operator", None, "hub.answer"),
    ]
    assert [row[3] for row in audit_rows(hub_store)][-2:] == ["ok", f"error {CONFLICT}"]


async def test_hub_answer_refuses_bad_params_unknown_ids_and_no_operator_token(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    body = await bare_call(app, "hub.answer", OPERATOR, question_id=1, answer="yes")
    code, message = error_of(body)
    assert code == OPERATOR_REQUIRED and "restore operator CLI access" in message

    cast(RpcDispatcher, app.state.rpc).operator_token = OPERATOR_TOKEN
    await call(client, "ask_user", question="Merge?")
    unknown = await bare_call(app, "hub.answer", OPERATOR, question_id=9, answer="yes")
    assert error_of(unknown) == (NOT_FOUND, "unknown operator question: 9")
    for params in (
        {},
        {"question_id": 1},
        {"question_id": "1", "answer": "yes"},
        {"question_id": True, "answer": "yes"},
        {"question_id": 1, "answer": 3},
        {"question_id": 1, "answer": "yes", "x": 2},
        {"question_id": 1, "answer": "  "},
    ):
        body = await bare_call(app, "hub.answer", OPERATOR, **params)
        assert error_of(body)[0] == INVALID_PARAMS, params
    oversized = "x" * (MAX_MESSAGE_PART_BYTES + 1)
    body = await bare_call(app, "hub.answer", OPERATOR, question_id=1, answer=oversized)
    assert error_of(body)[0] == PAYLOAD_TOO_LARGE


async def test_operator_notice_rpc_upserts_and_clears_without_changing_workflow(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#1160: bearer-only raise/clear, one active notice, visible in status/inbox."""

    cast(RpcDispatcher, app.state.rpc).hub_info = {
        "repo_root": "/repo",
        "origin": "o",
        "forge": "github",
        "url": BASE_URL,
        "default_branch": "main",
    }
    workflow_id = hub_store.get_state()["workflow"]["id"]
    params = {
        "workflow_id": workflow_id,
        "agent": "bob",
        "kind": "fast_exit",
        "exit_code": 1,
        "last_harness_error": "You've hit your session limit",
        "attempts": 2,
        "next_retry_at": "2026-09-11T12:30:00+00:00",
    }
    raised = (await bare_call(app, "hub.raise_operator_notice", **params))["result"]
    assert raised["id"] > 0 and raised["agent"] == "bob"
    assert raised["exit_code"] == 1 and raised["attempts"] == 2
    assert raised["last_harness_error"] == "You've hit your session limit"
    assert (await bare_call(app, "hub.status"))["result"]["workflow"]["status"] == "active"

    status = (await bare_call(app, "hub.status"))["result"]
    assert [notice["id"] for notice in status["operator_notices"]] == [raised["id"]]
    questions = (await bare_call(app, "hub.questions"))["result"]
    assert questions["questions"] == []
    assert [notice["id"] for notice in questions["notices"]] == [raised["id"]]
    assert audit_rows(hub_store)[-1][2] == "hub.raise_operator_notice"

    updated = (await bare_call(app, "hub.raise_operator_notice", **(params | {"attempts": 3})))[
        "result"
    ]
    assert updated["id"] == raised["id"] and updated["attempts"] == 3
    assert len(hub_store.open_operator_notices()) == 1

    for bad in (
        params | {"agent": "bad name"},
        params | {"exit_code": True},
        params | {"attempts": 0},
        params | {"extra": 1},
        {key: value for key, value in params.items() if key != "attempts"},
        params | {"workflow_id": "missing"},
    ):
        body = await bare_call(app, "hub.raise_operator_notice", **bad)
        assert "result" not in body, bad

    cleared = (
        await bare_call(
            app,
            "hub.clear_operator_notice",
            workflow_id=workflow_id,
            agent="bob",
            kind="fast_exit",
            reason="launcher_stopped",
        )
    )["result"]
    assert cleared["cleared"] is True
    with database(hub_store.path) as connection:
        row = connection.execute(
            "SELECT cleared_reason FROM operator_notice WHERE id = ?", (raised["id"],)
        ).fetchone()
    assert row["cleared_reason"] == "launcher_stopped"
    assert hub_store.status_summary()["workflow"]["status"] == "active"
    assert (await bare_call(app, "hub.questions"))["result"] == {"questions": []}
    assert hub_store.status_summary()["operator_notices"] == []
    for bad_clear in (
        {"workflow_id": workflow_id},
        {"workflow_id": workflow_id, "agent": "bob", "kind": "fast_exit", "reason": 1},
        {"workflow_id": workflow_id, "agent": "bob", "kind": "fast_exit", "extra": 1},
    ):
        assert (
            error_of(await bare_call(app, "hub.clear_operator_notice", **bad_clear))[0]
            == INVALID_PARAMS
        )


async def test_hub_questions_hides_notices_from_finished_runs(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#1160 r1-2: inbox notices belong to the current live workflow only."""

    workflow_id = hub_store.get_state()["workflow"]["id"]
    hub_store.raise_operator_notice(
        workflow_id,
        "bob",
        "fast_exit",
        exit_code=1,
        last_harness_error="limit",
        attempts=2,
        next_retry_at="2026-09-11T12:30:00+00:00",
    )
    active = (await bare_call(app, "hub.questions"))["result"]
    assert [notice["agent"] for notice in active["notices"]] == ["bob"]
    with database(hub_store.path) as connection:
        connection.execute("UPDATE workflow SET status = 'done' WHERE id = ?", (workflow_id,))
    assert (await bare_call(app, "hub.questions"))["result"] == {"questions": []}


async def test_operator_question_reads_refuse_bad_params_and_unknown_ids(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    assert error_of(await bare_call(app, "hub.operator_answer", question_id=9)) == (
        NOT_FOUND,
        "unknown operator question: 9",
    )
    for params in ({}, {"question_id": "1"}, {"question_id": True}, {"question_id": 1, "x": 2}):
        body = await bare_call(app, "hub.operator_answer", **params)
        assert error_of(body)[0] == INVALID_PARAMS
    assert error_of(await bare_call(app, "hub.questions", x=1))[0] == INVALID_PARAMS


async def test_ask_user_requires_the_caller_headers(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    body = await bare_call(app, "ask_user", question="Merge?")
    assert error_of(body)[0] == INVALID_REQUEST
    with database(hub_store.path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM operator_question").fetchone()[0] == 0


async def test_wait_for_event_delivers_user_answered(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    hub_store.append_event(EventKind.USER_ANSWERED, {"question_id": 1, "answer": "merge"})

    event = (await call(client, "wait_for_event", timeout_s=LIVENESS_S))["result"]["event"]
    assert event["kind"] == "user_answered"
    assert event["payload"] == {"question_id": 1, "answer": "merge"}


async def test_escalation_is_left_only_once_the_operator_has_answered(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#132: only ask_user escalates, and the operator's answers end it."""

    cast(RpcDispatcher, app.state.rpc).operator_token = OPERATOR_TOKEN
    hub_store.register_worker("bob", AgentProfile())
    assign: dict[str, Any] = {
        "agent": "bob",
        "role": "implementer",
        "title": "Build",
        "instructions": "Do it",
        "event_id": 1,
    }
    gate = {"pr_url": PR, "expected_head_sha": HEAD}

    body = await call(client, "set_workflow_status", status="escalated", summary="Help")
    code, text = error_of(body)
    assert code == INVALID_PARAMS and "ask_user" in text
    assert hub_store.get_state()["workflow"]["status"] == "active"

    await call(client, "ask_user", question="Merge?")
    await call(client, "ask_user", question="And then?")
    for status in ("active", "done"):
        params = {"run_id": hub_store.get_state()["run_id"]} if status == "done" else {}
        body = await call(client, "set_workflow_status", status=status, summary="Go on", **params)
        assert error_of(body) == (
            CONFLICT,
            (
                "done is refused while the workflow is escalated: "
                "operator questions 1, 2 are open; "
                "wait for user_answered events, then resume with set_workflow_status(active)"
                if status == "done"
                else "workflow is escalated with open operator questions 1, 2; "
                "wait for their user_answered events before changing its status"
            ),
        )
    for method, params in (("assign_task", assign), ("check_merge_gate", gate)):
        assert error_of(await call(client, method, **params)) == (
            CONFLICT,
            f"{method} is refused while the workflow is escalated: "
            "operator questions 1, 2 are open; wait for user_answered events, "
            "then resume with set_workflow_status(active)",
        )
    assert hub_store.tasks() == []

    await bare_call(app, "hub.answer", OPERATOR, question_id=1, answer="yes")
    body = await call(client, "set_workflow_status", status="active", summary="Go on")
    assert error_of(body)[0] == CONFLICT and "questions 2;" in error_of(body)[1]
    await bare_call(app, "hub.answer", OPERATOR, question_id=2, answer="ship it")
    assert (await call(client, "set_workflow_status", status="active", summary="Go on"))[
        "result"
    ] == {"ok": True}
    assert "result" in await call(client, "assign_task", **assign)

    # A later escalation names only its own questions.
    await call(client, "ask_user", question="Again?")
    await bare_call(app, "hub.answer", OPERATOR, question_id=3, answer="no")
    await call(client, "set_workflow_status", status="paused", summary="Hold")
    with database(hub_store.path) as connection:
        rows = connection.execute(
            "SELECT summary, rationale, actor, session FROM decision"
            " WHERE rationale LIKE 'Workflow status set to %' ORDER BY id"
        ).fetchall()
    assert [tuple(row) for row in rows] == [
        ("Asked the operator question 1", "Workflow status set to escalated", "alice", SESSION),
        (
            "Go on",
            "Workflow status set to active; operator answered questions 1, 2",
            "alice",
            SESSION,
        ),
        ("Asked the operator question 3", "Workflow status set to escalated", "alice", SESSION),
        (
            "Hold",
            "Workflow status set to paused; operator answered questions 3",
            "alice",
            SESSION,
        ),
    ]


async def test_a_legacy_escalation_without_questions_can_be_resumed(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """#132: a workflow escalated by set_workflow_status before the guard is not stuck."""

    with database(hub_store.path) as connection:
        connection.execute("UPDATE workflow SET status = 'escalated'")
    body = await call(client, "check_merge_gate", pr_url=PR, expected_head_sha=HEAD)
    assert error_of(body) == (
        CONFLICT,
        "check_merge_gate is refused while the workflow is escalated: "
        "no operator question is open; resume with set_workflow_status(active)",
    )

    await call(client, "set_workflow_status", status="active", summary="Resume")
    assert hub_store.get_state()["workflow"]["status"] == "active"
    with database(hub_store.path) as connection:
        row = connection.execute("SELECT summary, rationale, actor FROM decision").fetchone()
    assert tuple(row) == ("Resume", "Workflow status set to active", "alice")


async def test_assign_task_refuses_standing_role_mismatch_with_invalid_params(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    from agent_hub_common import StandingRole

    hub_store.register_worker("bob", AgentProfile(), standing_role=StandingRole.IMPLEMENTER)
    hub_store.register_worker("dave", AgentProfile(), standing_role=StandingRole.WORKER)
    event = hub_store.lease_next_event()
    assert event is not None

    code, text = error_of(
        await call(
            client,
            "assign_task",
            agent="bob",
            role="reviewer",
            title="Review #238",
            instructions="Review it",
            event_id=event.id,
            pr_head_sha=HEAD,
        )
    )
    assert code == INVALID_PARAMS
    assert "implementer" in text and "reviewer" in text
    assert "compatible standing role in get_state" in text

    ok_rebase = await call(
        client,
        "assign_task",
        agent="bob",
        role="rebase",
        title="Rebase #238",
        instructions="Rebase it",
        event_id=event.id,
        pr_head_sha=HEAD,
    )
    assert "result" in ok_rebase

    event2 = hub_store.lease_next_event()
    assert event2 is not None

    ok_general = await call(
        client,
        "assign_task",
        agent="dave",
        role="reviewer",
        title="Review #238",
        instructions="Review it",
        event_id=event2.id,
        pr_head_sha=HEAD,
    )
    assert "result" in ok_general


@pytest.mark.parametrize("role", ["reviewer", "rebase"])
async def test_assign_task_requires_pr_head_sha_for_reviewer_and_rebase(
    client: httpx.AsyncClient, hub_store: HubStore, role: str
) -> None:
    from agent_hub_common import MetaKeys

    hub_store.register_worker("bob", AgentProfile())
    event = hub_store.lease_next_event()
    assert event is not None

    code, text = error_of(
        await call(
            client,
            "assign_task",
            agent="bob",
            role=role,
            title=f"{role} #280",
            instructions="Work on it",
            event_id=event.id,
        )
    )
    assert code == INVALID_PARAMS
    assert f"pr_head_sha is required for {role} tasks" in text
    assert "pass the full head SHA" in text
    assert hub_store.tasks() == []

    ok = await call(
        client,
        "assign_task",
        agent="bob",
        role=role,
        title=f"{role} #280",
        instructions="Work on it",
        event_id=event.id,
        pr_head_sha=HEAD,
    )
    assert ok["result"]["pr_head_sha"] == HEAD
    metadata = hub_store.task_history(ok["result"]["id"])[0].parts[0]["metadata"]
    assert metadata[MetaKeys.PR_HEAD_SHA] == HEAD


async def test_worker_join_records_bridge_source_and_warns_on_commit_mismatch(
    app: FastAPI,
    client: httpx.AsyncClient,
    hub_store: HubStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#814: a bridge's own commit is recorded and a mismatch is named."""

    monkeypatch.setattr("agent_hub.protocol._robomate_revision", lambda: "a" * 40)
    source = {
        "version": "0.1.0",
        "checkout": "/bridge/robomate",
        "revision": "b" * 40,
        "dirty": False,
    }
    metadata: dict[str, Any] = {
        MetaKeys.AGENT: "bob",
        MetaKeys.STANDING_ROLE: "implementer",
        MetaKeys.SCHEMA_VERSION: 1,
        MetaKeys.OPERATION_ID: "bridge-source-join",
        MetaKeys.WORKER_INSTANCE_ID: "bob-bridge-1",
        MetaKeys.BRIDGE_SOURCE: source,
    }

    response = await client.post(
        "/a2a", json=rpc("message/send", message("READY", metadata=metadata))
    )

    joined = response.json()["result"]
    compatibility = joined["metadata"][MetaKeys.BRIDGE_COMPATIBILITY]
    assert (
        f"bridge revision mismatch (bridge {'b' * 40}, hub {'a' * 40})" in compatibility["warning"]
    )
    assert "verify the bridge install matches the hub" in compatibility["warning"]
    agent = hub_store.agent_by_name("bob")
    assert agent is not None and agent.bridge_source == source


async def test_orchestrator_join_resume_hash_and_explicit_takeover(
    app: FastAPI,
    client: httpx.AsyncClient,
    hub_store: HubStore,
) -> None:
    import hashlib

    hub_store.register_worker("bob")
    delivered = (await call(client, "wait_for_event", timeout_s=0))["result"]["event"]
    bridge_source = {
        "version": "0.1.0",
        "checkout": "/bridge/robomate",
        "revision": "c" * 40,
        "dirty": True,
    }
    first = (
        await call(
            client,
            "join",
            name="alice",
            profile={"model": "known-model"},
            bridge_source=bridge_source,
        )
    )["result"]
    alice = hub_store.agent_by_name("alice")
    assert alice is not None and alice.bridge_source == bridge_source
    assert first["guide_sha256"] == hashlib.sha256(first["guide"].encode()).hexdigest()
    assert first["state"]["workflow"]["status"] == "active"
    assert hub_store.status_summary()["agents"][0]["standing_role"] == "orchestrator"
    with pytest.raises(DuplicateAgentError, match="registered as orchestrator"):
        hub_store.register_worker("alice", takeover=True)
    assert first["resume_procedure"] and "get_state" in first["resume_procedure"]
    assert first["unacked_delivered"][0]["id"] == delivered["id"]
    again = (await call(client, "join", name="alice"))["result"]
    assert again["guide"] == f"unchanged ({first['guide_sha256']})"
    assert (
        next(a for a in hub_store.agents() if a.name == "alice").standing_role.value
        == "orchestrator"
    )
    other = {ACTOR_HEADER: "replacement", SESSION_HEADER: "0d6f4b5e-1a2b-4c3d-8e9f-a0b1c2d3e4f5"}
    wrong_actor = {ACTOR_HEADER: "replacement", SESSION_HEADER: SESSION}
    code, message = error_of(await call(client, "get_state", wrong_actor))
    assert code == CONFLICT and "use the operator-assigned name and session" in message
    code, message = error_of(await call(client, "join", other, name="replacement"))
    assert code == CONFLICT and "ask the operator to confirm recovery" in message
    assert error_of(await call(client, "get_state", other))[0] == CONFLICT
    assert hub_store.lease_next_event() is None
    replacement = await call(client, "join", other, name="replacement", takeover=True)
    assert "result" in replacement
    assert next(a for a in hub_store.agents() if a.name == "alice").status.value == "released"
    assert error_of(await call(client, "join", name="alice", takeover=True))[0] == CONFLICT
    assert error_of(await call(client, "hub.heartbeat"))[0] == CONFLICT
    replay = (await call(client, "wait_for_event", other, timeout_s=0))["result"]["event"]
    assert replay["id"] == delivered["id"] and replay["delivery_attempts"] == 2
    assert error_of(await bare_call(app, "join", name="alice"))[0] == INVALID_REQUEST


@pytest.mark.parametrize(
    ("restarted", "takeover", "claimant_name"),
    [
        pytest.param(False, True, "alice", id="attached"),
        pytest.param(False, True, "replacement", id="different-name"),
        pytest.param(True, False, "alice", id="restarted-same-session"),
        pytest.param(True, True, "alice", id="restarted-new-session"),
    ],
)
async def test_orchestrator_join_checks_held_workspace_and_profile(
    app: FastAPI,
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
    frozen_clock: FrozenClock,
    tmp_path: Path,
    restarted: bool,
    takeover: bool,
    claimant_name: str,
) -> None:
    workspace = tmp_path / "alice"
    workspace.mkdir()
    other_workspace = tmp_path / "replacement"
    other_workspace.mkdir()
    worktrees = Mock(spec=WorktreeManager, common=tmp_path)
    worktrees.ensure.side_effect = {
        "alice": (workspace, "alice-worktree"),
        "replacement": (other_workspace, "replacement-worktree"),
    }.__getitem__
    app.state.rpc.worktree_manager = worktrees
    profile = {
        "harness": "codex",
        "harness_version": "1.0",
        "provider": "openai",
        "model": "gpt-6.2-sol",
        "model_source": "env",
        "effort": "low",
        "capabilities": ["initial"],
    }
    assert "result" in await call(
        client, "join", name="alice", workspace_path=str(workspace), profile=profile
    )
    hub_store.register_worker("bob")
    delivered = (await call(client, "wait_for_event", timeout_s=0))["result"]["event"]
    frozen_clock.advance(settings.event_lease_s / 2)

    target = create_app(settings) if restarted else app
    dispatcher = cast(RpcDispatcher, target.state.rpc)
    store = cast(HubStore, target.state.store)
    dispatcher.worktree_manager = worktrees
    frozen_clock.install(store)
    async with AsyncExitStack() as stack:
        if restarted:
            await stack.enter_async_context(target.router.lifespan_context(target))
        before_session = dispatcher.orchestrator
        before_row = store.joined_orchestrator()
        before_deliveries = store.get_state()["unacked_delivered"]
        assert before_row is not None
        assert [event["id"] for event in before_deliveries] == [delivered["id"]]

        # A live workflow also protects joins that retain the recorded session ID.
        session = "0d6f4b5e-1a2b-4c3d-8e9f-a0b1c2d3e4f5" if takeover else SESSION
        refused = await bare_call(
            target,
            "join",
            {ACTOR_HEADER: claimant_name, SESSION_HEADER: session},
            name=claimant_name,
            takeover=takeover,
            workspace_path=str(other_workspace),
            profile=profile | {"harness": "claude-code", "provider": "anthropic", "model": "opus"},
        )
        code, message = error_of(refused)
        assert code == CONFLICT
        assert message.startswith("takeover refused:")
        assert message.endswith(TAKEOVER_REFUSED_REMEDY)
        for field in ("workspace", "harness", "provider", "model"):
            assert f"{field}: held " in message
        assert dispatcher.orchestrator is before_session
        assert store.joined_orchestrator() == before_row
        assert store.get_state()["unacked_delivered"] == before_deliveries

        headers = {ACTOR_HEADER: "alice", SESSION_HEADER: session}
        resumed = await bare_call(
            target,
            "join",
            headers,
            name="alice",
            takeover=takeover,
            workspace_path=str(workspace),
            profile=profile | {"harness_version": "2.0", "effort": "high", "capabilities": ["new"]},
        )
        assert resumed["result"]["session"] == headers[SESSION_HEADER]
        assert dispatcher.orchestrator is not None
        assert dispatcher.orchestrator.session == headers[SESSION_HEADER]
        if takeover:
            replay = await bare_call(target, "wait_for_event", headers, timeout_s=0)
            assert replay["result"]["event"]["id"] == delivered["id"]
            assert replay["result"]["event"]["delivery_attempts"] == 2


@pytest.mark.parametrize(
    "params",
    [
        {"name": "other"},
        {"name": "alice", "takeover": "yes"},
        {"name": "alice", "role": "worker"},
        {"name": "alice", "unexpected": True},
    ],
)
async def test_invalid_orchestrator_join_does_not_attach(
    app: FastAPI,
    client: httpx.AsyncClient,
    params: dict[str, Any],
) -> None:
    assert error_of(await call(client, "join", **params))[0] == INVALID_PARAMS
    assert app.state.rpc.orchestrator is None


async def test_join_with_no_guide_dir_routes_recovery_to_the_operator(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    app.state.rpc.guides_dir = None
    code, message = error_of(await call(client, "join", name="alice"))
    assert code == NOT_FOUND and "check the hub installation before retrying join" in message
    assert app.state.rpc.orchestrator is None


async def test_orchestrator_join_on_an_unknown_forge_hub_names_the_appendix_and_fix(
    app: FastAPI,
    client: httpx.AsyncClient,
) -> None:
    """#481: the refusal names the missing appendix and the `--forge` restart."""

    dispatcher = cast(RpcDispatcher, app.state.rpc)
    dispatcher.hub_info = {"hub_id": "h", "forge": "unknown"}

    code, message = error_of(await call(client, "join", name="alice"))

    assert code == NOT_FOUND
    assert message.startswith("orchestrator guide refused")
    assert "forge/orchestrator-unknown.md" in message
    assert "`robomate up --forge github` or `robomate up --forge gitlab`" in message
    assert dispatcher.orchestrator is None
    # The refusal happens before ownership changes, so a forge with an
    # appendix still joins on the same session.
    dispatcher.hub_info = {"hub_id": "h", "forge": "github"}
    assert "result" in await call(client, "join", name="alice")


async def test_start_workflow_queues_and_second_starts_after_done(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    # The fixture already holds one live run; that is the first.
    first = (await call(client, "get_state"))["result"]["workflow"]
    assert first["run_id"] and first["status"] == "active"
    second = (await call(client, "start_workflow", statement="Second run"))["result"]
    assert second["status"] == "queued" and second["run_id"] != first["run_id"]
    # Third while live + queued exist is refused with -32002.
    assert error_of(await call(client, "start_workflow", statement="Third"))[0] == CONFLICT
    state = (await call(client, "get_state"))["result"]
    assert state["workflow"]["run_id"] == first["run_id"]
    assert len(state["queue"]) == 1 and state["queue"][0]["run_id"] == second["run_id"]
    assert state["run_id"] == first["run_id"]
    await call(
        client,
        "set_workflow_status",
        status="done",
        summary="Done",
        run_id=prepare_rpc_delivery(app, hub_store),
    )
    after = (await call(client, "get_state"))["result"]
    assert after["workflow"]["run_id"] == second["run_id"]
    assert after["queue"] == []
    assert after["previous_run"]["run_id"] == first["run_id"]


async def test_assign_task_carries_run_id(client: httpx.AsyncClient, hub_store: HubStore) -> None:
    await join_worker(client, "bob")
    event = hub_store.lease_next_event()
    assert event is not None
    assigned = (
        await call(
            client,
            "assign_task",
            agent="bob",
            role="implementer",
            title="Build",
            instructions="Do it",
            event_id=event.id,
        )
    )["result"]
    assert assigned["run_id"] == hub_store.get_state()["workflow"]["run_id"]


async def _submit_hub_info(
    app: FastAPI, origin: str = "/srv/local-repo", forge: str = "github"
) -> None:
    from typing import cast

    from agent_hub.rpc import RpcDispatcher

    dispatcher = cast(RpcDispatcher, app.state.rpc)
    dispatcher.hub_info = {
        "repo_root": "/repo",
        "checkout": "/repo",
        "git_common_dir": None,
        "origin": origin,
        "forge": forge,
        "url": "http://hub.test",
        "default_branch": "main",
        "hub_id": "test-hub",
        "name": "test",
    }
    dispatcher.operator_token = OPERATOR_TOKEN


async def test_hub_submit_stores_verbatim_queues_and_emits_work_submitted(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    await _submit_hub_info(app)
    text = "Fix the typo in README.\r\n"
    body = await bare_call(app, "hub.submit", OPERATOR, statement=text, policy={}, source="file")
    assert "result" in body, body
    result = body["result"]
    import hashlib

    assert result["statement_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert result["status"] == "queued"
    # get_statement returns bytes unchanged.
    got = await bare_call(app, "hub.get_statement", sha256=result["statement_sha256"])
    assert got["result"]["statement"] == text
    # Queue shows the statement; work_submitted is emitted.
    status = (await bare_call(app, "hub.status"))["result"]
    assert status["queue_length"] == 1
    assert status["queue"][0]["statement_sha256"] == result["statement_sha256"]
    import json as _json
    import sqlite3 as _sqlite3

    with _sqlite3.connect(hub_store.path) as _conn:
        _conn.row_factory = _sqlite3.Row
        _row = _conn.execute(
            "SELECT kind, payload_json FROM event WHERE kind = ? ORDER BY id DESC LIMIT 1",
            ("work_submitted",),
        ).fetchone()
        assert _row is not None, "work_submitted event missing"
        _payload = _json.loads(_row["payload_json"])
        assert _payload["statement_sha256"] == result["statement_sha256"]
        assert _payload["workflow_id"] == result["workflow_id"]
    # Unknown SHA is -32001.
    unknown = await bare_call(app, "hub.get_statement", sha256="0" * 64)
    assert unknown["error"]["code"] == -32001
    # Orchestrator get_statement works too.
    # Use client with session headers for orchestrator op.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {TOKEN}", **CALLER_HEADERS},
    ) as c:
        resp = await c.post(
            "/rpc",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "get_statement",
                "params": {"sha256": result["statement_sha256"]},
            },
        )
        assert resp.json()["result"]["statement"] == text


async def test_hub_submit_needs_operator_and_origin(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    await _submit_hub_info(app)
    body = await bare_call(app, "hub.submit", None, statement="Hi", policy={}, source="file")
    assert body["error"]["code"] == -32005
    # No origin refuses.
    from typing import cast

    from agent_hub.rpc import RpcDispatcher

    dispatcher = cast(RpcDispatcher, app.state.rpc)
    dispatcher.hub_info = dict(dispatcher.hub_info or {})
    dispatcher.hub_info["origin"] = ""
    refused = await bare_call(app, "hub.submit", OPERATOR, statement="Hi", policy={}, source="file")
    assert "error" in refused
    assert "origin" in refused["error"]["message"].lower()


async def test_hub_submit_takes_repo_layer_policy_and_override(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore, tmp_path: Path
) -> None:
    from typing import cast

    from agent_hub.rpc import RpcDispatcher

    tmp = tmp_path / "cfg"
    common = tmp / "repo" / ".git"
    common.mkdir(parents=True)
    repo_cfg = common / "robomate" / "config.toml"
    repo_cfg.parent.mkdir(parents=True, exist_ok=True)
    repo_cfg.write_text("max_review_rounds = 7\n", encoding="utf-8")
    dispatcher = cast(RpcDispatcher, app.state.rpc)
    dispatcher.hub_info = {
        "repo_root": "/repo",
        "checkout": "/repo",
        "git_common_dir": str(common),
        "origin": "/srv/local-repo",
        "forge": "github",
        "url": "http://hub.test",
        "default_branch": "main",
        "hub_id": "test-hub",
        "name": "test",
    }
    dispatcher.operator_token = OPERATOR_TOKEN
    first = await bare_call(
        app, "hub.submit", OPERATOR, statement="First", policy={}, source="file"
    )
    assert "result" in first, first
    # Stored policy takes repo layer max_review_rounds=7.
    # First submit queues (live exists from fixture? hub_store has active from fixture).
    # Find queued workflow policy via DB.
    import sqlite3

    with sqlite3.connect(hub_store.path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT policy_json FROM workflow WHERE id = ?", (first["result"]["workflow_id"],)
        ).fetchone()
        import json

        assert json.loads(row["policy_json"])["max_review_rounds"] == 7
    # With override takes 5: free the queue slot (fresh check would also work).
    second_text = "Second statement for override test"
    import sqlite3 as _sqlite

    with _sqlite.connect(hub_store.path) as _conn:
        _conn.execute("DELETE FROM workflow WHERE id = ?", (first["result"]["workflow_id"],))
        _conn.commit()
    second = await bare_call(
        app,
        "hub.submit",
        OPERATOR,
        statement=second_text,
        policy={"max_review_rounds": 5},
        source="file",
    )
    assert "result" in second, second
    with sqlite3.connect(hub_store.path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT policy_json FROM workflow WHERE id = ?", (second["result"]["workflow_id"],)
        ).fetchone()
        import json

        assert json.loads(row["policy_json"])["max_review_rounds"] == 5


async def test_blank_start_workflow_statement_explains_alternatives(
    client: httpx.AsyncClient,
) -> None:
    code, message = error_of(await call(client, "start_workflow", statement=" "))
    assert code == INVALID_PARAMS
    assert "call start_workflow() with no statement to start a queued run" in message


async def test_blank_submit_statement_explains_what_to_supply(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    app.state.rpc.operator_token = OPERATOR_TOKEN
    code, message = error_of(await bare_call(app, "hub.submit", OPERATOR, statement=" "))
    assert code == INVALID_PARAMS
    assert "supply the work description or issue reference to robomate submit" in message


def test_allow_no_ci_normalization_lists_accepted_values() -> None:
    from agent_hub.submit import _allow_no_ci_str

    with pytest.raises(ValueError, match="set it to auto, true, or false before submitting"):
        _allow_no_ci_str("private policy value")


async def test_hub_submit_refuses_unsupported_settings_strict(
    app: FastAPI,
    client: httpx.AsyncClient,
    hub_store: HubStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M2 Step 4: strict refuse on any base refuse incl. Unsupported settings (r1-1)."""

    from typing import cast

    from agent_hub.forge_preflight import PreflightCheck
    from agent_hub.gitlab_gate import GlabRunner
    from agent_hub.rpc import RpcDispatcher

    dispatcher = cast(RpcDispatcher, app.state.rpc)
    dispatcher.hub_info = {
        "repo_root": "/repo",
        "checkout": "/repo",
        "git_common_dir": None,
        "origin": "git@host:group/project.git",
        "forge": "gitlab",
        "url": "http://hub.test",
        "default_branch": "main",
        "hub_id": "test-hub",
        "name": "test",
    }
    dispatcher.operator_token = OPERATOR_TOKEN

    async def fake_base(origin: str, runner: GlabRunner | None = None) -> list[PreflightCheck]:
        return [
            PreflightCheck("glab version", "pass", "glab >= 1.36.0"),
            PreflightCheck("Authenticated", "pass", "origin host host"),
            PreflightCheck("Project readable", "pass", "web_url matches"),
            PreflightCheck(
                "Unsupported settings",
                "refuse",
                "merge trains enabled Disable these settings in project Settings > Merge requests.",
            ),
        ]

    async def fake_policy(
        origin: str,
        merge_method: str = "squash",
        allow_no_ci: str = "true",
        runner: GlabRunner | None = None,
    ) -> list[PreflightCheck]:
        return [
            PreflightCheck("Developer access", "pass", "ok"),
            PreflightCheck("Merge compatibility", "pass", "ok"),
            PreflightCheck("CI configuration", "note", "skipped"),
        ]

    monkeypatch.setattr("agent_hub.submit.gitlab_preflight", fake_base)
    monkeypatch.setattr("agent_hub.submit.gitlab_policy_checks", fake_policy)
    body = await bare_call(app, "hub.submit", OPERATOR, statement="Hi", policy={}, source="file")
    assert "error" in body, body
    assert body["error"]["code"] == -32002
    assert (
        "Unsupported settings" in body["error"]["message"]
        or "merge trains" in body["error"]["message"].lower()
    )


async def test_hub_submit_github_runs_no_glab(
    app: FastAPI,
    client: httpx.AsyncClient,
    hub_store: HubStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M2 Step 4: GitHub submit runs gh, never glab."""

    from typing import Any, cast

    from agent_hub.forge_preflight import GhRunner, PreflightCheck
    from agent_hub.rpc import RpcDispatcher

    dispatcher = cast(RpcDispatcher, app.state.rpc)
    dispatcher.hub_info = {
        "repo_root": "/repo",
        "checkout": "/repo",
        "git_common_dir": None,
        "origin": "git@github.com:example/repo.git",
        "forge": "github",
        "url": "http://hub.test",
        "default_branch": "main",
        "hub_id": "test-hub",
        "name": "test",
    }
    dispatcher.operator_token = OPERATOR_TOKEN

    async def fake_github(
        origin: str,
        merge_method: str = "squash",
        allow_no_ci: str = "true",
        runner: GhRunner | None = None,
    ) -> list[PreflightCheck]:
        return [
            PreflightCheck("Repository access", "pass", "ok"),
            PreflightCheck("Merge compatibility", "pass", "ok"),
            PreflightCheck("CI configuration", "note", "skipped"),
        ]

    async def no_gitlab(*a: Any, **k: Any) -> list[PreflightCheck]:
        raise AssertionError("GitHub submit must not call gitlab preflight (no glab)")

    monkeypatch.setattr("agent_hub.submit.github_policy_checks", fake_github)
    monkeypatch.setattr("agent_hub.submit.gitlab_preflight", no_gitlab)
    monkeypatch.setattr("agent_hub.submit.gitlab_policy_checks", no_gitlab)
    body = await bare_call(
        app, "hub.submit", OPERATOR, statement="GitHub work", policy={}, source="file"
    )
    assert "result" in body, body


async def test_hub_submit_shutdown_during_preflight_queues_nothing(
    app: FastAPI,
    client: httpx.AsyncClient,
    hub_store: HubStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#764: a stop during the preflight aborts the submit before anything is queued."""

    from agent_hub.forge_preflight import GhRunner, PreflightCheck

    await _submit_hub_info(app)
    started = asyncio.Event()

    async def holding_github(
        origin: str,
        merge_method: str = "squash",
        allow_no_ci: str = "true",
        runner: GhRunner | None = None,
    ) -> list[PreflightCheck]:
        started.set()
        await asyncio.Event().wait()
        return []

    monkeypatch.setattr("agent_hub.submit.github_policy_checks", holding_github)
    submitting = asyncio.create_task(
        bare_call(app, "hub.submit", OPERATOR, statement="Hi", policy={}, source="file")
    )
    await asyncio.wait_for(started.wait(), LIVENESS_S)
    hub_store.begin_shutdown()

    body = await asyncio.wait_for(submitting, LIVENESS_S)
    code, message = error_of(body)
    assert code == CONFLICT
    assert "not queued" in message and "Retry robomate submit" in message
    # The forge checks ran before the stop, and nothing was queued behind them.
    assert hub_store.get_state()["queue"] == []


async def test_submit_resolves_auto_and_explicit_skips_probe(tmp_path: Path) -> None:
    """r1-4: submit resolves auto; explicit skips probe."""

    import itertools
    import json
    import sqlite3
    from collections.abc import Sequence
    from typing import Any, cast

    from agent_hub.database import initialize_database
    from agent_hub.gitlab_gate import GlabResult
    from agent_hub.store import HubStore
    from agent_hub.submit import submit_statement

    def _stored_allow_no_ci(store: HubStore, workflow_id: str) -> bool:
        with sqlite3.connect(store.path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT policy_json FROM workflow WHERE id = ?",
                (workflow_id,),
            ).fetchone()
            return cast(bool, json.loads(row["policy_json"])["allow_no_ci"])

    origin = "git@host:group/project.git"
    base_project: dict[str, Any] = {
        "id": 1,
        "web_url": "https://host/group/project",
        "permissions": {"group_access": {"access_level": 30}},
        "auto_devops_enabled": False,
        "only_allow_merge_if_pipeline_succeeds": True,
        "default_branch": "main",
        "merge_method": "merge",
        "squash_option": "default_off",
    }

    def _runner_with_ci(ci: GlabResult, file_calls: list[str]) -> Any:
        async def _run(args: Sequence[str]) -> GlabResult:
            args_list = list(args)
            if args_list == ["version"]:
                return GlabResult(0, "glab version 1.36.0", "")
            if args_list[-1] == "user":
                return GlabResult(0, '{"username":"u"}', "")
            if args_list[-1] == "projects/group%2Fproject":
                return GlabResult(0, json.dumps(base_project), "")
            assert "repository/files" in args_list[-1]
            file_calls.append(args_list[-1])
            return ci

        return _run

    # #443: unique names independent of directory contents; SQLite -wal/-shm
    # side files come and go with GC timing, so len(iterdir()) can reuse a name.
    _db_names = itertools.count()

    async def _submit_with(
        policy: dict[str, Any] | None, ci: GlabResult, origin_arg: str = origin
    ) -> tuple[bool, list[str]]:
        path = tmp_path / f"submit-{next(_db_names)}.db"
        initialize_database(path)
        store = HubStore(path)
        file_calls: list[str] = []
        result = await submit_statement(
            store,
            {
                "origin": origin_arg,
                "forge": "gitlab",
                "git_common_dir": None,
            },
            "Do work",
            policy,
            "file",
            glab_runner=_runner_with_ci(ci, file_calls),
        )
        return _stored_allow_no_ci(store, result["workflow_id"]), file_calls

    # auto + CI present (pass) -> False, with one file call.
    stored, calls = await _submit_with(
        {"allow_no_ci": "auto"}, GlabResult(0, '{"file_name":".gitlab-ci.yml"}', "")
    )
    assert stored is False and len(calls) == 1
    # auto + absent (404 note) -> True.
    stored, _ = await _submit_with({"allow_no_ci": "auto"}, GlabResult(1, "", "(HTTP 404)"))
    assert stored is True
    # explicit True/False (bool, as CLI TOML parses) makes no CI call.
    for allow, expected in ((True, True), (False, False)):
        stored, calls = await _submit_with({"allow_no_ci": allow}, GlabResult(1, "boom", "boom"))
        assert stored is expected and calls == []
    # local origin (no slug) + auto -> True without forge calls (github path).
    local_path = tmp_path / f"submit-{next(_db_names)}.db"
    initialize_database(local_path)
    local_store = HubStore(local_path)

    async def _fail_forge(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("local origin must not call forge")

    local_result = await submit_statement(
        local_store,
        {
            "origin": "/srv/local-repo",
            "forge": "github",
            "git_common_dir": None,
        },
        "Do work",
        {"allow_no_ci": "auto"},
        "file",
        glab_runner=_fail_forge,
        gh_runner=_fail_forge,
    )
    assert _stored_allow_no_ci(local_store, local_result["workflow_id"]) is True
    assert local_result["run_id"] and local_result["statement_sha256"]


async def test_new_run_refuses_stale_released_worker_until_join_worker(
    app: FastAPI, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    await join_worker(client, "bob")
    old_event = hub_store.lease_next_event()
    assert old_event is not None
    await call(
        client,
        "set_workflow_status",
        status="done",
        summary="Done",
        run_id=prepare_rpc_delivery(app, hub_store),
    )
    assert "result" in await call(client, "start_workflow", statement="Next")
    state = (await call(client, "get_state"))["result"]
    assert next(a for a in state["agents"] if a["name"] == "bob")["status"] == "lost"
    new_workflow_id = state["workflow"]["id"]
    # Old-run events stay historical and cannot source work (M4 Step 4).
    assert old_event.workflow_id != new_workflow_id
    assert hub_store.lease_next_event() is None
    old_assign: dict[str, Any] = dict(
        agent="bob",
        role="implementer",
        title="Build",
        instructions="Do work",
        event_id=old_event.id,
    )
    code, message = error_of(await call(client, "assign_task", **old_assign))
    assert code == CONFLICT and "belongs to another run" in message
    # A current-run source still refuses the stale worker until it checks in.
    from agent_hub_common import EventKind as _EventKind

    hub_store.append_event(
        _EventKind.TASK_PROGRESS, {"note": "new-run"}, workflow_id=new_workflow_id
    )
    fresh_leased = hub_store.lease_next_event()
    assert fresh_leased is not None and fresh_leased.workflow_id == new_workflow_id
    assign: dict[str, Any] = dict(
        agent="bob",
        role="implementer",
        title="Build",
        instructions="Do work",
        event_id=fresh_leased.id,
    )
    code, message = error_of(await call(client, "assign_task", **assign))
    assert code == CONFLICT and "must check in again before it can be given work" in message
    await join_worker(client, "bob")
    assert "result" in await call(client, "assign_task", **assign)


async def test_orchestrator_explicit_workspace_mismatch_is_refused(
    client: httpx.AsyncClient,
) -> None:
    """M2 Step 7a (#244, r2-2): an explicit workspace with no identity is refused."""

    body = await call(
        client,
        "join",
        name="alice",
        workspace_explicit=True,
        workspace_path="/srv/missing-workspace",
    )
    code, message = error_of(body)
    assert code == INVALID_PARAMS
    assert "HUB_WORKSPACE" in message
    assert "provision a clone with robomate workspace --clone" in message


async def test_hub_workspace_needs_operator_and_validates_name(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """M2 Step 7b (#314): `hub.workspace` is operator-only and validates the name."""

    # Without the operator credential it is refused, even with a valid name.
    body = await bare_call(app, "hub.workspace", {"X-Robomate-Operator": "wrong"}, agent="bob")
    assert error_of(body)[0] == OPERATOR_REQUIRED
    body = await bare_call(app, "hub.workspace", None, agent="bob")
    assert error_of(body)[0] == OPERATOR_REQUIRED

    cast(RpcDispatcher, app.state.rpc).operator_token = OPERATOR_TOKEN
    # Reserved names are refused like at join.
    for reserved in ("state", "token"):
        body = await bare_call(app, "hub.workspace", OPERATOR, agent=reserved)
        assert error_of(body)[0] == INVALID_PARAMS
        assert "reserved" in error_of(body)[1]
    # Bad params shape.
    for params in ({}, {"agent": ""}, {"agent": 3}, {"agent": "bob", "x": 1}):
        body = await bare_call(app, "hub.workspace", OPERATOR, **params)
        # Empty dict and unknown keys fall through to the method's own checks;
        # hub.workspace with no repo context reports it needs a checkout hub.
        assert error_of(body)[0] in (INVALID_PARAMS, METHOD_NOT_FOUND)
    # No repository context on this test hub: creation is refused, not created.
    body = await bare_call(app, "hub.workspace", OPERATOR, agent="bob")
    assert error_of(body)[0] == INVALID_PARAMS
    assert "repository" in error_of(body)[1].lower() or "checkout" in error_of(body)[1].lower()


async def test_assign_task_names_branch_and_reuses_it(
    client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    """M2 Step 7c (#315): first implementer assignment names the run's branch."""

    hub_store.hub_name = "testhub"
    await join_worker(client, "bob")
    await join_worker(client, "bob2")
    # The default workflow goal has no issue number, so the label is a slug.
    event = hub_store.lease_next_event()
    assert event is not None
    first = (
        await call(
            client,
            "assign_task",
            agent="bob",
            role="implementer",
            title="Build",
            instructions="Do it",
            event_id=event.id,
        )
    )["result"]
    assert first["branch"] is not None
    assert first["branch"].startswith("robomate/testhub/bob/")
    assert hub_store.get_state()["workflow"]["branch"] == first["branch"]
    # A later implementer task in the same run reuses the same branch.
    second_event = hub_store.lease_next_event()
    if second_event is None:
        # No new event: assign directly through the store for the reuse check.
        second_task = hub_store.assign_task("bob2", "implementer", "More", "more")
    else:
        second_result = (
            await call(
                client,
                "assign_task",
                agent="bob2",
                role="implementer",
                title="More",
                instructions="more",
                event_id=second_event.id,
            )
        )["result"]
        fetched = hub_store.get_task(second_result["id"])
        assert fetched is not None
        second_task = fetched
    assert second_task.branch == first["branch"]


@pytest.mark.parametrize("requested", [1800, "1800"])
async def test_long_inbox_hold_uses_hub_clamp_for_activity_and_wait(
    client: httpx.AsyncClient,
    hub_store: HubStore,
    monkeypatch: pytest.MonkeyPatch,
    requested: int | str,
) -> None:
    original = HubStore.orchestrator_call
    observed = []

    def capture(self: HubStore, session: str, kind: str, timeout_s: float) -> Any:
        observed.append((kind, timeout_s))
        return original(self, session, kind, timeout_s)

    monkeypatch.setattr(HubStore, "orchestrator_call", capture)
    hub_store.register_worker("bob")
    response = await call(client, "wait_for_event", timeout_s=requested)
    assert response["result"]["event"]["kind"] == "agent_checked_in"
    # conftest caps hub holds at 1 s; coercion and tracking use the same value.
    assert observed == [("wait_for_event", 1.0)]


@pytest.mark.hub_settings(default_wait_s=900, max_wait_s=1600)
@pytest.mark.parametrize("requested", [None, 1800, 20], ids=["omitted", "high", "low"])
@pytest.mark.parametrize(
    ("budget", "limit"), [(None, 100), (65, 50), (1900, 1600)], ids=["old", "low", "high"]
)
async def test_inbox_negotiated_hold_matches_the_activity_deadline(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    requested: float | None,
    budget: int | None,
    limit: float,
) -> None:
    from agent_hub_common.waits import WAIT_ADVERTISEMENT_HEADER

    headers = (
        None
        if budget is None
        else {
            WAIT_ADVERTISEMENT_HEADER: f'{{"mode":"headless","client_budget_s":{budget}}}',
        }
    )
    joined = await call(
        client,
        "join",
        headers=headers,
        name="alice",
        profile={"harness": "codex", "harness_source": "env"},
    )
    assert joined["result"]["wait_profile"]["max_hold_s"] == limit
    durations = []

    async def capture(self: HubStore, timeout_s: float, ack: str | None = None) -> None:
        activity = self.activity.orchestrator()
        assert activity is not None
        hold = activity.active_hold(self.clock())
        assert hold is not None and hold.kind == "wait_for_event"
        durations.append((timeout_s, (hold.deadline - hold.started).total_seconds()))

    monkeypatch.setattr(HubStore, "wait_for_event", capture)
    params: dict[str, Any] = {} if requested is None else {"timeout_s": requested}
    response = await call(client, "wait_for_event", **params)
    assert response["result"] == {"event": None}
    expected = min(900 if requested is None else requested, limit)
    assert durations == [(expected, expected + HOLD_GRACE_S)]


@pytest.mark.hub_settings(default_wait_s=900, max_wait_s=1800)
async def test_inbox_takeover_and_restart_restore_only_the_current_session(
    client: httpx.AsyncClient,
    settings: HubSettings,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_hub_common.waits import WAIT_ADVERTISEMENT_HEADER

    print_ad = {WAIT_ADVERTISEMENT_HEADER: '{"mode":"print","client_budget_s":1900}'}
    profile = {"harness": "claude-code", "harness_source": "env"}
    old = await call(client, "join", headers=print_ad, name="alice", profile=profile)
    assert old["result"]["wait_profile"]["max_hold_s"] == 1780
    new_session = {SESSION_HEADER: "1b1cb203-d9d2-40da-84f1-d11580b1e1bd"}
    low_ad = {WAIT_ADVERTISEMENT_HEADER: '{"mode":"print","client_budget_s":515}'}
    replacement = await call(
        client, "join", headers=new_session | low_ad, name="alice", profile=profile, takeover=True
    )
    assert replacement["result"]["wait_profile"]["max_hold_s"] == 500
    bad = await call(
        client,
        "join",
        headers={
            SESSION_HEADER: "4eeac2b4-2408-446e-bd3e-4cbacae3adbb",
            WAIT_ADVERTISEMENT_HEADER: '{"mode":"print","client_budget_s":15}',
        },
        name="alice",
        profile=profile,
        takeover=True,
    )
    assert error_of(bad)[0] == INVALID_PARAMS

    restarted = create_app(settings)
    frozen_clock.install(restarted.state.store)
    durations = []

    async def capture(self: HubStore, timeout_s: float, ack: str | None = None) -> None:
        durations.append(timeout_s)

    monkeypatch.setattr(HubStore, "wait_for_event", capture)
    async with restarted.router.lifespan_context(restarted):
        assert (
            error_of(await bare_call(restarted, "hub.heartbeat", CALLER_HEADERS | print_ad))[0]
            == CONFLICT
        )
        current = CALLER_HEADERS | new_session
        assert (await bare_call(restarted, "wait_for_event", current))["result"] == {"event": None}
        assert (await bare_call(restarted, "hub.heartbeat", current | low_ad))["result"] == {
            "ok": True
        }
        assert (await bare_call(restarted, "wait_for_event", current | print_ad))["result"] == {
            "event": None
        }
    assert durations == [100, 500]
