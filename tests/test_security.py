import httpx
import pytest
from agent_hub.security import require_bearer
from agent_hub_common import SCHEMA_VERSION, MetaKeys
from conftest import BASE_URL, TOKEN, message, rpc
from fastapi import FastAPI
from fastapi.routing import APIRoute

PUBLIC_ROUTES = ["/.well-known/agent-card.json", "/healthz"]
# Routes that authenticate by a mechanism other than the hub bearer token:
# /join-grants/redeem requires an operator-minted single-use join grant secret (#809).
GRANT_EXCHANGE_ROUTES = ["/join-grants/redeem"]


async def anonymous(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="no-header"),
        pytest.param({"Authorization": f"Bearer {TOKEN}-wrong"}, id="wrong-token"),
        pytest.param({"Authorization": TOKEN}, id="no-scheme"),
        pytest.param({"Authorization": f"Basic {TOKEN}"}, id="wrong-scheme"),
        pytest.param({"Authorization": "Bearer "}, id="empty-token"),
    ],
)
async def test_the_a2a_route_refuses_anything_but_the_shared_token(
    app: FastAPI, headers: dict[str, str]
) -> None:
    async with app.router.lifespan_context(app), await anonymous(app) as client:
        response = await client.post(
            "/a2a",
            json=rpc("message/send", message("READY", metadata={MetaKeys.AGENT: "bob"})),
            headers=headers,
        )

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_the_token_is_accepted_in_any_case_of_the_scheme(app: FastAPI) -> None:
    async with app.router.lifespan_context(app), await anonymous(app) as client:
        response = await client.post(
            "/a2a",
            json=rpc(
                "message/send",
                message(
                    "READY",
                    metadata={
                        MetaKeys.AGENT: "bob",
                        MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
                        MetaKeys.OPERATION_ID: "op-sec-1",
                    },
                ),
            ),
            headers={"Authorization": f"bearer {TOKEN}"},
        )

    assert response.status_code == 200


@pytest.mark.parametrize("route", PUBLIC_ROUTES)
async def test_discovery_and_health_stay_public(app: FastAPI, route: str) -> None:
    # A worker needs the card before it holds anything, and health checks run
    # before a token exists (§4.1).
    async with app.router.lifespan_context(app), await anonymous(app) as client:
        response = await client.get(route)

    assert response.status_code == 200


def test_no_route_reaches_state_without_the_token(app: FastAPI) -> None:
    """The public surface is a fixed list, not a property of what exists today."""

    unprotected = {
        route.path
        for route in app.routes
        if isinstance(route, APIRoute)
        and require_bearer not in {dependency.call for dependency in route.dependant.dependencies}
    }

    assert unprotected == set(PUBLIC_ROUTES) | set(GRANT_EXCHANGE_ROUTES)
    assert {route.path for route in app.routes if isinstance(route, APIRoute)} == {
        *PUBLIC_ROUTES,
        *GRANT_EXCHANGE_ROUTES,
        "/a2a",
        "/rpc",
        "/guides/{role}.md",
        "/whoami",
    }


async def test_join_grant_redeem_rejects_invalid_and_never_leaks_bearer_token(
    app: FastAPI,
) -> None:
    """/join-grants/redeem requires a valid operator-minted grant and never exposes the bearer."""

    async with app.router.lifespan_context(app), await anonymous(app) as client:
        for body in (
            {},
            {"grant": "BAD!!", "name": "bob", "role": "implementer"},
            {"grant": "ABC123", "name": "bob", "role": "implementer"},
        ):
            response = await client.post("/join-grants/redeem", json=body)
            assert response.status_code in (400, 404)
            assert TOKEN not in response.text

        created = app.state.store.create_join_grant("bob", "implementer")
        redeemed = await client.post(
            "/join-grants/redeem",
            json={"grant": created["secret"], "name": "bob", "role": "implementer"},
        )
        assert redeemed.status_code == 200
        payload = redeemed.json()
        session_token = payload["session_token"]
        assert session_token and session_token != TOKEN
        assert TOKEN not in redeemed.text

        # The worker grant session cannot call orchestrator or operator /rpc methods,
        # even when presenting valid orchestrator actor/session headers.
        denied_orch = await client.post(
            "/rpc",
            json={"jsonrpc": "2.0", "id": "1", "method": "get_state", "params": {}},
            headers={
                "Authorization": f"Bearer {session_token}",
                "X-Robomate-Actor": "alice",
                "X-Robomate-Session": "11111111-2222-4333-8444-555555555555",
            },
        )
        assert denied_orch.status_code == 200
        assert (
            "grant session for worker bob (implementer) cannot call get_state"
            in denied_orch.json()["error"]["message"]
        )

        denied_op = await client.post(
            "/rpc",
            json={"jsonrpc": "2.0", "id": "2", "method": "hub.grant_list", "params": {}},
            headers={"Authorization": f"Bearer {session_token}"},
        )
        assert denied_op.status_code == 200
        assert (
            "grant session for worker bob (implementer) cannot call hub.grant_list"
            in denied_op.json()["error"]["message"]
        )


async def test_grant_session_hub_enforces_agent_and_role_scope(app: FastAPI) -> None:
    """Hub-side checks scope a redeemed grant session to its own agent name and role (#809)."""

    from agent_hub_common import SCHEMA_VERSION, MetaKeys

    async with app.router.lifespan_context(app), await anonymous(app) as client:
        store = app.state.store
        store.start_workflow("Address #809")
        charlie = store.register_worker(
            "charlie", standing_role="implementer", worker_instance_id="charlie-inst-1"
        )
        charlie_task = store.assign_task("charlie", "implementer", "Work", "Do work")

        # Redeem a grant scoped strictly to (bob, implementer).
        bob_grant = store.create_join_grant("bob", "implementer")
        redeemed_bob = await client.post(
            "/join-grants/redeem",
            json={"grant": bob_grant["secret"], "name": "bob", "role": "implementer"},
        )
        assert redeemed_bob.status_code == 200
        bob_token = redeemed_bob.json()["session_token"]
        bob_headers = {"Authorization": f"Bearer {bob_token}"}

        def _join_payload(req_id: str, agent_name: str, role: str, op_id: str) -> dict[str, object]:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "message/send",
                "params": {
                    "message": {
                        "messageId": f"msg-{req_id}",
                        "role": "user",
                        "parts": [{"kind": "text", "text": "READY"}],
                        "metadata": {
                            MetaKeys.AGENT: agent_name,
                            MetaKeys.STANDING_ROLE: role,
                            MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
                            MetaKeys.OPERATION_ID: op_id,
                            MetaKeys.WORKER_INSTANCE_ID: f"{agent_name}-inst-99",
                        },
                    }
                },
            }

        # 1. Join with a different agent name is refused by protocol._join_worker.
        bad_name = await client.post(
            "/a2a",
            json=_join_payload("j1", "dave", "implementer", "op-j1"),
            headers=bob_headers,
        )
        assert bad_name.status_code == 200
        assert (
            "scoped to a different agent name or standing role"
            in (bad_name.json()["error"]["message"])
        )

        # 2. Join with a different standing role is refused by protocol._join_worker.
        bad_role = await client.post(
            "/a2a",
            json=_join_payload("j2", "bob", "reviewer", "op-j2"),
            headers=bob_headers,
        )
        assert bad_role.status_code == 200
        assert (
            "scoped to a different agent name or standing role"
            in (bad_role.json()["error"]["message"])
        )

        # 3. Heartbeat for another registered agent is refused by protocol._heartbeat.
        bad_hb = await client.post(
            "/a2a",
            json={
                "jsonrpc": "2.0",
                "id": "hb1",
                "method": "message/send",
                "params": {
                    "message": {
                        "messageId": "msg-hb1",
                        "role": "user",
                        "parts": [{"kind": "text", "text": "HEARTBEAT"}],
                        "metadata": {
                            MetaKeys.KIND: "heartbeat",
                            MetaKeys.AGENT: "charlie",
                            MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
                            MetaKeys.WORKER_INSTANCE_ID: charlie.worker_instance_id,
                        },
                    }
                },
            },
            headers=bob_headers,
        )
        assert bad_hb.status_code == 200
        assert "scoped to a different agent" in bad_hb.json()["error"]["message"]

        # 4a. Message resolved through another agent's contextId is refused by _resolve_agent.
        bad_ctx = await client.post(
            "/a2a",
            json={
                "jsonrpc": "2.0",
                "id": "p1",
                "method": "message/send",
                "params": {
                    "message": {
                        "messageId": "msg-p1",
                        "contextId": charlie.context_id,
                        "taskId": charlie_task.id,
                        "role": "user",
                        "parts": [{"kind": "text", "text": "spoofed by contextId"}],
                        "metadata": {
                            MetaKeys.KIND: "progress",
                            MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
                            MetaKeys.OPERATION_ID: "op-p1",
                            MetaKeys.WORKER_INSTANCE_ID: charlie.worker_instance_id,
                        },
                    }
                },
            },
            headers=bob_headers,
        )
        assert bad_ctx.status_code == 200
        assert "scoped to a different agent" in bad_ctx.json()["error"]["message"]

        # 4b. Message resolved through another agent's name (no contextId) is refused too.
        bad_agent_meta = await client.post(
            "/a2a",
            json={
                "jsonrpc": "2.0",
                "id": "p2",
                "method": "message/send",
                "params": {
                    "message": {
                        "messageId": "msg-p2",
                        "taskId": charlie_task.id,
                        "role": "user",
                        "parts": [{"kind": "text", "text": "spoofed by agent name"}],
                        "metadata": {
                            MetaKeys.KIND: "progress",
                            MetaKeys.AGENT: "charlie",
                            MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
                            MetaKeys.OPERATION_ID: "op-p2",
                            MetaKeys.WORKER_INSTANCE_ID: charlie.worker_instance_id,
                        },
                    }
                },
            },
            headers=bob_headers,
        )
        assert bad_agent_meta.status_code == 200
        assert "scoped to a different agent" in bad_agent_meta.json()["error"]["message"]

        # Positive control: bob's own join with bob_token succeeds.
        good_join = await client.post(
            "/a2a",
            json=_join_payload("j3", "bob", "implementer", "op-j3"),
            headers=bob_headers,
        )
        assert good_join.status_code == 200
        assert "result" in good_join.json()

        # 5. Orchestrator grant session refuses /rpc with a different X-Robomate-Actor.
        alice_grant = store.create_join_grant("alice", "orchestrator")
        redeemed_alice = await client.post(
            "/join-grants/redeem",
            json={"grant": alice_grant["secret"], "name": "alice", "role": "orchestrator"},
        )
        assert redeemed_alice.status_code == 200
        alice_token = redeemed_alice.json()["session_token"]
        session_uuid = "11111111-2222-4333-8444-555555555555"

        bad_actor = await client.post(
            "/rpc",
            json={"jsonrpc": "2.0", "id": "o1", "method": "get_state", "params": {}},
            headers={
                "Authorization": f"Bearer {alice_token}",
                "X-Robomate-Actor": "mallory",
                "X-Robomate-Session": session_uuid,
            },
        )
        assert bad_actor.status_code == 200
        assert (
            "orchestrator grant session is scoped to a different agent name"
            in (bad_actor.json()["error"]["message"])
        )

        # Positive control: matching X-Robomate-Actor succeeds.
        good_actor = await client.post(
            "/rpc",
            json={"jsonrpc": "2.0", "id": "o2", "method": "get_state", "params": {}},
            headers={
                "Authorization": f"Bearer {alice_token}",
                "X-Robomate-Actor": "alice",
                "X-Robomate-Session": session_uuid,
            },
        )
        assert good_actor.status_code == 200
        assert "result" in good_actor.json()
