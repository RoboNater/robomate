"""Bearer and grant-session enforcement for the hub's protected routes.

Spec §4.1 fixes the unauthenticated discovery surface at `/.well-known/agent-card.json`
and `/healthz`. `POST /join-grants/redeem` (#809) authenticates via an operator-minted
single-use join grant secret to mint an in-memory session credential without exposing
the hub bearer token. Everything else goes through `require_bearer`, which accepts
either the hub's bearer token or an active grant session credential.
"""

from __future__ import annotations

from agent_hub_common import token_matches
from fastapi import HTTPException, Request, status

BEARER_SCHEME = "bearer"
CHALLENGE = {"WWW-Authenticate": "Bearer"}


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_401_UNAUTHORIZED, detail=detail, headers=CHALLENGE)


def require_bearer(request: Request) -> None:
    """Accept the pre-shared bearer token or an active grant session credential."""

    expected = getattr(request.app.state, "bearer_token", None)
    if not isinstance(expected, str):  # pragma: no cover - lifespan always sets it
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail="bearer token is not loaded yet"
        )

    header = request.headers.get("authorization")
    if header is None:
        raise _unauthorized("missing Authorization header")
    scheme, _, candidate = header.partition(" ")
    token = candidate.strip()
    if scheme.lower() != BEARER_SCHEME or not token:
        raise _unauthorized("Authorization header must be 'Bearer <token>'")
    if token_matches(token, expected):
        request.state.auth_kind = "bearer"
        request.state.grant_session = None
        return
    store = getattr(request.app.state, "store", None)
    if store is not None:
        session = store.verify_grant_session(token)
        if session is not None:
            request.state.auth_kind = "grant"
            request.state.grant_session = session
            return
    raise _unauthorized("invalid bearer token")
