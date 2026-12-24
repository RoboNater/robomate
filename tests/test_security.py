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
