"""Role guides served as static markdown (spec §4.2).

`get_role_guide` is the runtime-agnostic replacement for Claude Code skills: a
worker on any runtime fetches the same text over HTTP, so this route is what
the provider-agnostic design rests on rather than a convenience. The route is
bearer-protected like every other non-discovery route (§4.1).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from pathlib import Path

from fastapi import HTTPException, Response, status

# Guide names are role names as they appear in `assign_task(role=...)` —
# lowercase slugs. Constraining the name to that alphabet is also what keeps a
# request from naming a path: no separators, no dot segments, no absolute
# paths. Documentation that lives alongside the guides (README.md) is not a
# role and is not served.
# Matched with `fullmatch`: `$` alone would also accept a trailing newline,
# which a percent-encoded request can carry.
ROLE_PATTERN = re.compile(r"[a-z][a-z0-9-]*")

MEDIA_TYPE = "text/markdown; charset=utf-8"


def guide_etag(content: bytes) -> str:
    """The quoted SHA-256 ETag of a composed guide's exact bytes (#22 Step 4)."""

    return '"' + hashlib.sha256(content).hexdigest() + '"'


def if_none_match_matches(header: str | None, etag: str) -> bool:
    """Whether an `If-None-Match` header matches `etag` (quoted digest, `*`, or a list)."""

    if not header:
        return False
    digest = etag.strip('"')
    for token in header.split(","):
        token = token.strip().removeprefix("W/")
        if token == "*" or token == etag or token.strip('"') == digest:
            return True
    return False


def _not_found(role: str) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, detail=f"no guide for role {role!r}")


def _appendix_not_found(role: str, forge: str, appendix_name: str) -> HTTPException:
    """A missing forge appendix is a 404 that names the appendix (#481).

    On a hub whose forge is `unknown` (`robomate up` without `--forge`), the
    orchestrator guide is refused outright with the fix instead: there is no
    `orchestrator-unknown.md`, and the merge/cleanup steps live in a forge
    appendix, so the bare guide must never be served (spec §10).
    """

    if role == "orchestrator" and forge == "unknown":
        # Neutral prefix: the same refusal serves the join and the guide route.
        detail = (
            f"orchestrator guide refused: the hub's forge is unknown and there is no "
            f"forge appendix forge/{appendix_name}.md; restart with "
            "`robomate up --forge github` or `robomate up --forge gitlab`"
        )
    else:
        detail = f"no guide for role {role!r}: missing forge appendix forge/{appendix_name}.md"
    return HTTPException(status.HTTP_404_NOT_FOUND, detail=detail)


def guide_response(guides_dir: Path, role: str, forge: str | None = None) -> Response:
    """Serve `{role}.md` from the guides directory, composed with a forge appendix.

    Role guides are forge-neutral; the CLI commands live in the appendix, so a
    request naming a forge is only servable with that appendix. When `forge`
    is given, a missing or invalid appendix is a 404 rather than a guide
    without its forge commands (spec §10). With no `forge`, the bare role
    guide is served.
    """

    if not ROLE_PATTERN.fullmatch(role):
        raise _not_found(role)

    # Both sides are resolved before comparing so that a symlink inside the
    # directory cannot hand out a file from outside it.
    root = guides_dir.resolve()
    path = (root / f"{role}.md").resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise _not_found(role)

    content = path.read_bytes()
    if forge is not None:
        if not ROLE_PATTERN.fullmatch(forge):
            raise _not_found(role)
        appendix_name = f"orchestrator-{forge}" if role == "orchestrator" else forge
        appendix_path = (root / "forge" / f"{appendix_name}.md").resolve()
        if not appendix_path.is_file() or not appendix_path.is_relative_to(root):
            raise _appendix_not_found(role, forge, appendix_name)
        content = content + b"\n\n" + appendix_path.read_bytes()

    return Response(content=content, media_type=MEDIA_TYPE, headers={"ETag": guide_etag(content)})


def effective_forge(hub_info: Mapping[str, object] | None, role: str) -> str:
    """The appendix forge a guide request gets when it names no override (#481).

    Mirrors the `/guides/{role}.md` route: a GitLab hub composes the GitLab
    appendix for every role, a forge-unknown hub refuses only the orchestrator
    guide, and everything else falls back to GitHub.
    """

    forge = hub_info.get("forge") if hub_info is not None else None
    if forge == "gitlab":
        return "gitlab"
    if forge == "unknown" and role == "orchestrator":
        return "unknown"
    return "github"


def guide_digests(guides_dir: Path, hub_info: Mapping[str, object] | None) -> dict[str, str]:
    """SHA-256 of every served guide, keyed by role (#814).

    Each digest is computed over the exact bytes the guide route would return
    for that role, so it matches the `guide_sha256` in a join response or a
    bridge's `get_role_guide` telemetry event. Roles whose guide or appendix
    is missing are skipped; they are not servable there.
    """

    digests: dict[str, str] = {}
    try:
        paths = sorted(guides_dir.glob("*.md"))
    except OSError:
        return digests
    for path in paths:
        role = path.stem
        if not ROLE_PATTERN.fullmatch(role):
            continue
        try:
            response = guide_response(guides_dir, role, forge=effective_forge(hub_info, role))
        except HTTPException:
            continue
        digests[role] = hashlib.sha256(bytes(response.body)).hexdigest()
    return digests
