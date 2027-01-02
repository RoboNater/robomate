"""The hub's role-guide route (spec §4.2): static markdown behind the token."""

import hashlib
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from agent_hub.guides import effective_forge, guide_digests, guide_response
from agent_hub_common import HubSettings, RebaseResult, TaskRole
from agent_hub_common.discovery import HubEndpoint
from conftest import (
    BASE_URL,
    LAUNCHER_KEPT,
    TOKEN,
    collect_launcher_env_keys,
    launcher_env_stripped,
)
from doc_sections import section
from fastapi import FastAPI, HTTPException
from worker_mcp.client import WorkerHubClient
from worker_mcp.config import WorkerSettings

GUIDE = "# Worker\n\nLoop: await_assignment -> get_role_guide -> do -> submit_result.\n"


@pytest.fixture
def guides(settings: HubSettings) -> Path:
    settings.guides_dir.mkdir()
    (settings.guides_dir / "worker.md").write_text(GUIDE, encoding="utf-8", newline="\n")
    forge_dir = settings.guides_dir / "forge"
    forge_dir.mkdir()
    (forge_dir / "github.md").write_text("# GitHub Appendix\n", encoding="utf-8", newline="\n")
    return settings.guides_dir


async def test_a_guide_is_served_composed_with_the_default_appendix(
    app: FastAPI, client: httpx.AsyncClient, guides: Path
) -> None:
    # Composition is the default: a hub without hub_info serves the GitHub
    # appendix without any ?forge= query (M5 Step 3).
    response = await client.get("/guides/worker.md")

    assert response.status_code == 200
    assert response.text == GUIDE + "\n\n# GitHub Appendix\n"
    assert response.headers["content-type"] == "text/markdown; charset=utf-8"


def test_guide_digests_match_the_text_each_route_serves(guides: Path) -> None:
    """#814: digests use the same bytes a join's `guide_sha256` hashes."""

    digests = guide_digests(guides, None)

    assert set(digests) == {"worker"}
    served = guide_response(guides, "worker", forge="github")
    assert digests["worker"] == hashlib.sha256(bytes(served.body)).hexdigest()


@pytest.mark.parametrize(
    ("hub_info", "role", "expected"),
    [
        (None, "worker", "github"),
        ({"forge": "github"}, "orchestrator", "github"),
        ({"forge": "gitlab"}, "worker", "gitlab"),
        ({"forge": "unknown"}, "worker", "github"),
        ({"forge": "unknown"}, "orchestrator", "unknown"),
    ],
)
def test_effective_forge_matches_the_route_fallback(
    hub_info: dict[str, str] | None, role: str, expected: str
) -> None:
    assert effective_forge(hub_info, role) == expected


async def test_a_guide_carries_an_etag_and_answers_if_none_match(
    client: httpx.AsyncClient, guides: Path
) -> None:
    """#22 Step 4: the ETag is the quoted SHA-256 of the composed bytes."""

    response = await client.get("/guides/worker.md")
    assert response.status_code == 200
    etag = response.headers["etag"]
    assert etag == '"' + hashlib.sha256(response.content).hexdigest() + '"'

    unchanged = await client.get("/guides/worker.md", headers={"If-None-Match": etag})
    assert unchanged.status_code == 304
    assert unchanged.content == b""
    assert unchanged.headers["etag"] == etag

    stale = await client.get("/guides/worker.md", headers={"If-None-Match": '"' + "0" * 64 + '"'})
    assert stale.status_code == 200
    assert stale.content == response.content

    # Editing the guide on disk changes the ETag: the old tag no longer matches.
    (guides / "worker.md").write_text("# Worker\nEdited.\n", encoding="utf-8", newline="\n")
    edited = await client.get("/guides/worker.md", headers={"If-None-Match": etag})
    assert edited.status_code == 200
    assert edited.headers["etag"] != etag
    assert "# Worker\nEdited." in edited.text


async def test_a_guide_requires_the_token(app: FastAPI, guides: Path) -> None:
    # Guides carry no secrets, but they are only ever fetched by a worker that
    # already holds a token, so the public surface stays discovery and health.
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as anonymous,
    ):
        response = await anonymous.get("/guides/worker.md")

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_an_unwritten_guide_is_a_404(client: httpx.AsyncClient, guides: Path) -> None:
    response = await client.get("/guides/reviewer.md")

    assert response.status_code == 404


async def test_a_missing_guides_directory_is_a_404_not_a_crash(
    client: httpx.AsyncClient, settings: HubSettings
) -> None:
    # Step 5 writes the content; before that the directory may not exist at all.
    assert not settings.guides_dir.exists()

    response = await client.get("/guides/worker.md")

    assert response.status_code == 404


@pytest.mark.parametrize(
    "target",
    [
        pytest.param("/guides/..%2fsecret.md", id="encoded-parent"),
        pytest.param("/guides/%2fetc%2fpasswd.md", id="encoded-absolute"),
        pytest.param("/guides/..md", id="dot-segment"),
        pytest.param("/guides/sub/worker.md", id="nested"),
        pytest.param("/guides/WORKER.md", id="uppercase"),
        pytest.param("/guides/README.md", id="not-a-role"),
        pytest.param("/guides/.env.md", id="hidden"),
        pytest.param(
            "/guides/worker%0a.md",
            id="trailing-newline",
            marks=pytest.mark.skipif(
                sys.platform == "win32",
                reason="Filesystem does not support newlines in filenames (Windows/NTFS)",
            ),
        ),
    ],
)
async def test_a_request_cannot_name_a_path(
    client: httpx.AsyncClient, guides: Path, target: str
) -> None:
    (guides.parent / "secret.md").write_text("not a guide", encoding="utf-8")
    (guides / "README.md").write_text("not a guide", encoding="utf-8")
    # A percent-encoded newline reaches the route, so the file a lenient name
    # check would have served has to exist for the case to mean anything.
    if target == "/guides/worker%0a.md":
        (guides / "worker\n.md").write_text("not a guide", encoding="utf-8")

    response = await client.get(target)

    assert response.status_code == 404
    assert "not a guide" not in response.text


async def test_a_symlink_out_of_the_directory_is_refused(
    client: httpx.AsyncClient, guides: Path
) -> None:
    outside = guides.parent / "outside.md"
    outside.write_text("not a guide", encoding="utf-8")
    try:
        (guides / "escaped.md").symlink_to(outside)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows Developer Mode or symlink privilege required")
        raise

    response = await client.get("/guides/escaped.md")

    assert response.status_code == 404


async def test_a_symlinked_guides_directory_still_serves(
    app: FastAPI, settings: HubSettings, tmp_path: Path
) -> None:
    # Resolving both sides must not turn a deliberately linked directory into a
    # traversal: the check is "inside the directory", not "not a symlink".
    real = tmp_path / "checkout-guides"
    real.mkdir()
    (real / "worker.md").write_text(GUIDE, encoding="utf-8", newline="\n")
    (real / "forge").mkdir()
    (real / "forge" / "github.md").write_text("# GitHub Appendix\n", encoding="utf-8", newline="\n")
    try:
        settings.guides_dir.symlink_to(real, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows Developer Mode or symlink privilege required")
        raise

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        response = await client.get("/guides/worker.md")

    assert response.status_code == 200
    assert response.text == GUIDE + "\n\n# GitHub Appendix\n"


@pytest.mark.parametrize(
    "role",
    [
        "..",
        ".",
        "../secret",
        "/etc/passwd",
        "",
        "worker.md",
        "Worker",
        "wor ker",
        "worker/",
        "worker\n",
    ],
)
def test_only_a_role_slug_names_a_guide(guides: Path, role: str) -> None:
    """The route's own matching rejects most of these; the check is the guarantee."""

    with pytest.raises(HTTPException) as raised:
        guide_response(guides, role)

    assert raised.value.status_code == 404


CHECKED_IN_GUIDES = Path(__file__).resolve().parents[1] / "guides"


def served_guide(
    role: str, forge: str, heading: str | None = None, level: int | None = None
) -> str:
    """A served guide or one of its sections, whitespace-normalized for pins."""

    text = bytes(guide_response(CHECKED_IN_GUIDES, role, forge=forge).body).decode("utf-8")
    if heading is not None:
        text = section(text, heading, level)
    return " ".join(text.split())


def served_section(text: str, start: str, end: str) -> str:
    """The normalized served text between two anchors, for per-paragraph pins."""

    return text.split(start, 1)[1].split(end, 1)[0]


@pytest.mark.parametrize("role", ["worker", "orchestrator"])
@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_guides_carry_the_codex_hub_wait_instruction(role: str, forge: str) -> None:
    """#558: Codex polls a hub wait unless its exec yield outlasts the hold."""
    heading = "Waiting" if role == "worker" else "Durable event loop"
    text = served_guide(role, forge, heading)
    assert all(
        fragment in text
        for fragment in (
            "On Codex",
            '`// @exec: {"yield_time_ms": 1830000}`',
            "pass the guide's `timeout_s` rather than a shorter value",
            "call `wait` on that same cell with a correspondingly long yield",
            "instead of starting the wait again",
        )
    )
    if role == "worker":
        assert "`await_assignment`, `ask_orchestrator` or `wait_for_event`" in text
    else:
        assert "Alice's hub wait (`wait_for_event`)" in text
        assert "`await_assignment`, `ask_orchestrator` or `wait_for_event`" not in text


@pytest.mark.parametrize(
    ("role", "heading"),
    [
        ("worker", "Protocol"),
        ("reviewer", "Review"),
        ("implementer", "Implement or address"),
        ("rebase", "Procedure"),
        ("closeout", "Close-out"),
    ],
)
@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_guides_accept_unchanged_guide_replies(role: str, heading: str, forge: str) -> None:
    """#22 Step 4: every worker guide copy names the conditional-fetch rail."""

    text = served_guide(role, forge, heading)
    for fragment in (
        "`unchanged (<sha256>)` reply satisfies that fresh check",
        "`force=True`",
        "compaction",
    ):
        assert fragment in text, f"{role}/{forge} {heading} missing {fragment!r}"


def test_served_orchestrator_guide_names_paged_validation() -> None:
    """#22 Step 4: the orchestrator copy names page-1 validation and force."""

    for forge in ("github", "gitlab"):
        text = served_guide("orchestrator", forge, "Join")
        assert "validate the bridge's session copy on page 1" in text
        assert "`force=True`" in text
        assert "compaction" in text


def test_skills_name_unchanged_guide_replies() -> None:
    """#22 Step 4: both skill copies carry the conditional-fetch rail."""

    root = CHECKED_IN_GUIDES.parent
    worker_skill = " ".join((root / "skills/worker/SKILL.md").read_text(encoding="utf-8").split())
    assert "`join_grant`" in worker_skill
    assert "call `await_assignment` without timeout_s" in worker_skill
    assert "`unchanged (<sha256>)` reply satisfies that fresh fetch" in worker_skill
    assert "`force=True`" in worker_skill
    alice_skill = " ".join(
        (root / "skills/alice-orchestrator/SKILL.md").read_text(encoding="utf-8").split()
    )
    assert "Page-1 `force=True` re-reads after compaction" in alice_skill


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_worker_boundaries_and_git_hygiene(forge: str) -> None:
    """Step 7d: check the actual served contract, including its prohibitions."""
    text = served_guide("worker", forge, "Workspace boundaries and git hygiene")
    for fragment in (
        "Never read the hub's state or token directory",
        "the bridge, not the agent, reads it",
        "Use only the configured robomate MCP tools to reach the hub",
        "fresh `origin/<default>` or the assigned SHA",
        "git status --porcelain --untracked-files=no",
        "Untracked harness files are not uncommitted work",
        "uncommitted changes",
        "report `blocked`",
        "cannot lock ref",
        "after a short wait",
        "never delete a `.lock` file",
        "Never change git config",
        "outside the worktree",
        "harness's own temporary directory",
        "never in the worktree or `closeout/`",
        "git switch --no-track -c <branch> origin/<default>",
        "git push origin <branch>",
        "without `-u`",
        "Never delete branches, local or remote",
        "Never use `git stash`",
        "stack belongs to the clone rather than the worktree",
        "shared with every other agent working in a worktree of the same clone",
        "another agent's entry as easily as your own",
        "scratch detached worktree of `origin/<default>`",
        "harness's temporary directory",
        "`git show origin/<default>:<path> > <path>` and restore it afterwards",
        "commit it to the work branch",
    ):
        assert fragment in text


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_hub_boundary(forge: str) -> None:
    text = served_guide("orchestrator", forge, "Join")
    for fragment in (
        "Never read the hub's state or token directory, including legacy `.robomate/`",
        "This rule binds the agent and every tool it runs",
        "Use only the configured robomate MCP tools to reach the hub",
        "Never import robomate packages, call the hub's HTTP or RPC routes",
        "run `robomate` CLI commands that require the hub token as a substitute",
        "If `join` or another required hub tool is unavailable",
        "report which tools are missing in your final message and end the turn",
        "Do not search robomate's source, worktree binding, state or token paths "
        "for another way in",
    ):
        assert fragment in text


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_handles_bridge_skew(forge: str) -> None:
    text = served_guide("orchestrator", forge, "Bridge skew")
    for fragment in (
        "registration reports a result schema fingerprint mismatch",
        "ask the operator to check the worker's registration error and the hub log",
        "the whole team's shared bridge install",
        "Ask the operator to update the bridge install and restart the agents",
        "Do not offer reassignment to another worker on the same install",
        "Never suggest submitting outside the configured bridge or using the hub token",
    ):
        assert fragment in text
    assert "WorkerHubClient" not in text


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_rebase_guide_preserves_branch_push_rules(forge: str) -> None:
    """Decision 1 also applies when an existing branch is rebased or merged."""
    text = served_guide("rebase", forge, "Procedure")
    assert all(
        fragment in text
        for fragment in (
            "git push --force-with-lease=<branch>:<pr_head_sha> origin <branch>",
            "git push origin <branch>` without `-u`",
            "Never delete branches, local or remote",
        )
    )


@pytest.mark.parametrize("role", ["implementer", "rebase"])
@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_git_rules_point_to_the_stash_ban(role: str, forge: str) -> None:
    """#500: repeated git rules carry the worker guide's shared-stack ban."""
    heading = "Implement or address" if role == "implementer" else "Procedure"
    text = served_guide(role, forge, heading)
    assert "Never use `git stash`" in text
    assert "shared across the clone's worktrees" in text
    assert "worker guide" in text


def test_linux_grants_and_spec_common_directory_clarification() -> None:
    """Step 7d's measured grants must not regress to a broad common-dir grant."""
    root = CHECKED_IN_GUIDES.parent
    user_guide = (root / "docs/user-guide.md").read_text(encoding="utf-8")
    guide = " ".join(section(user_guide, "Linux sandbox grants").split())
    for fragment in (
        "Claude Code 2.1.337",
        "Codex 0.174.0",
        '"allowedDomains": ["github.com", "api.github.com"]',
        '"allowUnsandboxedCommands": false',
        '"denyRead": ["<root>/<hub>/token"]',
        '"allowWrite": ["<uv-cache>", "<gh-cache>"]',
        "network_access = true",
        '"<common>/worktrees/<agent>"',
        '"<common>/objects"',
        '"<common>/refs"',
        '"<common>/logs"',
        '"<gh-cache>"',
        "uv cache dir",
        "gh run view <id> --log-failed",
        "default, not a boundary",
        "`.claude/loop.md`",
        "Never grant `<common>` itself",
        "guide-only",
        "robomate certify",
        "deny network-outbound api.github.com:443",
    ):
        assert fragment in guide
    assert "--add-dir" not in user_guide
    spec = (root / "docs/mvp-spec.md").read_text(encoding="utf-8")
    for title in ("6. Workspaces", "12. Security (MVP threat model)"):
        spec_section = " ".join(section(spec, title).split())
        assert "git rev-parse --git-common-dir" in spec_section
        assert "linked worktree's `.git` file" in spec_section


@pytest.mark.parametrize("source", ["explicit-file", "discovered-file", "inline-token"])
async def test_bridge_whoami_names_its_token_file_without_exposing_the_token(
    client: httpx.AsyncClient,
    tmp_path: Path,
    guides: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    """Report the bridge's actual source before and after join; never the secret."""
    token_file = tmp_path / "bridge-token"
    token_file.write_text(TOKEN, encoding="utf-8")
    env = {"ROBOMATE_HUB_URL": BASE_URL, "ROBOMATE_TOKEN_FILE": str(token_file)}
    if source == "inline-token":
        env["ROBOMATE_TOKEN"] = TOKEN
    settings = WorkerSettings.unjoined(environ=env)
    if source == "discovered-file":
        monkeypatch.setattr(
            "worker_mcp.client.discover", lambda *a, **kw: HubEndpoint(BASE_URL, TOKEN, token_file)
        )
    expected = None if source == "inline-token" else str(token_file)
    async with WorkerHubClient(settings, http_client=client) as worker:
        before = await worker.whoami()
        assert before["token_file"] == expected
        assert TOKEN not in str(before)
        # A pinned bridge resolves its hub on every bind (#511); no hub= selector
        # is needed, and an agent must not pass one to redirect a launcher pin.
        await worker.join(name="bob", role="worker")
        after = await worker.whoami()
        assert after["joined"] is True
        assert after["token_file"] == expected
        assert TOKEN not in str(after)


def test_discovered_settings_preserve_token_file_provenance(tmp_path: Path) -> None:
    endpoint = HubEndpoint(BASE_URL, TOKEN, tmp_path / "bridge-token")
    settings = WorkerSettings.from_discovered(endpoint, agent_name="bob", environ={})
    assert settings.token_file == endpoint.token_file


async def test_local_doctor_guide_is_not_served_to_workers(settings: HubSettings) -> None:
    from agent_hub.app import create_app

    local_guide = CHECKED_IN_GUIDES.parent / "docs/denise/guide.md"
    assert local_guide.is_file()
    app = create_app(replace(settings, guides_dir=CHECKED_IN_GUIDES))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        response = await client.get("/guides/denise.md")
        assert response.status_code == 404
        worker = WorkerHubClient(
            WorkerSettings(hub_url=BASE_URL, token=TOKEN, agent_name="bob"),
            http_client=client,
        )
        with pytest.raises(FileNotFoundError):
            await worker.get_role_guide("denise")
        assert "# Implementer" in await worker.get_role_guide("implementer")
        assert (await client.get("/guides/worker.md")).status_code == 200


def test_the_rebase_guide_documents_every_result_field() -> None:
    """A worker fills in RebaseResult from this guide alone, so none may be missing."""

    text = section(
        (CHECKED_IN_GUIDES / f"{TaskRole.REBASE}.md").read_text(encoding="utf-8"),
        "`RebaseResult`",
    )

    assert {name for name in RebaseResult.model_fields if f"`{name}`" not in text} == set()


def test_a_guide_composes_with_forge_appendix(guides: Path) -> None:
    (guides / "forge" / "gitlab.md").write_text(
        "# GitLab Commands\nglab mr create\n", encoding="utf-8", newline="\n"
    )

    response = guide_response(guides, "worker", forge="gitlab")
    assert response.status_code == 200
    assert GUIDE.encode("utf-8") in response.body
    assert b"# GitLab Commands" in response.body
    assert b"glab mr create" in response.body


def test_a_missing_appendix_is_a_404_not_a_bare_guide(guides: Path) -> None:
    """A request naming a forge is only servable with that appendix (spec §10)."""

    with pytest.raises(HTTPException) as raised:
        guide_response(guides, "worker", forge="gitlab")

    assert raised.value.status_code == 404


def test_a_missing_appendix_404_names_the_appendix(guides: Path) -> None:
    """#481: the 404 names the missing appendix, not only the role."""

    with pytest.raises(HTTPException) as raised:
        guide_response(guides, "worker", forge="gitlab")

    assert raised.value.status_code == 404
    assert "missing forge appendix forge/gitlab.md" in str(raised.value.detail)


def test_an_unknown_forge_refuses_the_orchestrator_guide_naming_the_fix() -> None:
    """#481: no orchestrator guide on a forge-unknown hub, and the fix is named."""

    with pytest.raises(HTTPException) as raised:
        guide_response(CHECKED_IN_GUIDES, "orchestrator", forge="unknown")

    assert raised.value.status_code == 404
    detail = str(raised.value.detail)
    # Neutral prefix (r1-2): the same refusal serves the join and the route.
    assert detail.startswith("orchestrator guide refused")
    assert "join refused" not in detail
    assert "forge/orchestrator-unknown.md" in detail
    assert "`robomate up --forge github` or `robomate up --forge gitlab`" in detail


async def test_route_serves_composed_guide_with_forge_param(
    app: FastAPI, client: httpx.AsyncClient, guides: Path
) -> None:
    (guides / "forge" / "gitlab.md").write_text(
        "# GitLab Appendix\n", encoding="utf-8", newline="\n"
    )

    response = await client.get("/guides/worker.md?forge=gitlab")
    assert response.status_code == 200
    assert GUIDE in response.text
    assert "# GitLab Appendix" in response.text


async def test_route_forge_param_overrides_the_hub_forge(
    settings: HubSettings, guides: Path
) -> None:
    """`?forge=` remains an explicit override of the hub's forge (spec §10)."""
    from agent_hub.app import create_app

    (guides / "forge" / "gitlab.md").write_text(
        "# GitLab Appendix\n", encoding="utf-8", newline="\n"
    )

    hub_info = {"forge": "gitlab", "hub_id": "test-hub-123"}
    hub_app = create_app(settings, hub_info=hub_info)

    async with (
        hub_app.router.lifespan_context(hub_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hub_app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        response = await client.get("/guides/worker.md?forge=github")
        assert response.status_code == 200
        assert GUIDE in response.text
        assert "# GitHub Appendix" in response.text
        assert "# GitLab Appendix" not in response.text


async def test_gitlab_hub_serves_gitlab_appendix_by_default(
    settings: HubSettings, guides: Path
) -> None:
    """A `gitlab` hub composes the GitLab appendix with no query param."""
    from agent_hub.app import create_app

    (guides / "forge" / "gitlab.md").write_text(
        "# GitLab Appendix\n", encoding="utf-8", newline="\n"
    )

    hub_info = {"forge": "gitlab", "hub_id": "test-hub-123"}
    hub_app = create_app(settings, hub_info=hub_info)

    async with (
        hub_app.router.lifespan_context(hub_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hub_app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        response = await client.get("/guides/worker.md")
        assert response.status_code == 200
        assert GUIDE in response.text
        assert "# GitLab Appendix" in response.text


async def test_a_missing_effective_appendix_is_a_404(settings: HubSettings, guides: Path) -> None:
    """No bare guide without its forge commands: a missing effective appendix 404s."""
    from agent_hub.app import create_app

    hub_info = {"forge": "gitlab", "hub_id": "test-hub-123"}
    hub_app = create_app(settings, hub_info=hub_info)

    async with (
        hub_app.router.lifespan_context(hub_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hub_app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        response = await client.get("/guides/worker.md")
        assert response.status_code == 404


async def test_an_unknown_hub_still_serves_worker_guides(
    settings: HubSettings, guides: Path
) -> None:
    """#481: a forge-unknown hub keeps serving worker guides, composed."""
    from agent_hub.app import create_app

    hub_app = create_app(settings, hub_info={"forge": "unknown", "hub_id": "test-hub-123"})

    async with (
        hub_app.router.lifespan_context(hub_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hub_app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        response = await client.get("/guides/worker.md")

    assert response.status_code == 200
    assert GUIDE in response.text
    assert "# GitHub Appendix" in response.text


async def test_route_refuses_the_orchestrator_guide_for_an_unknown_forge(
    settings: HubSettings,
) -> None:
    """#481: `?forge=unknown` on the orchestrator guide names the appendix and the fix."""
    from agent_hub.app import create_app

    hub_app = create_app(
        replace(settings, guides_dir=CHECKED_IN_GUIDES),
        hub_info={"forge": "unknown", "hub_id": "test-hub"},
    )

    async with (
        hub_app.router.lifespan_context(hub_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hub_app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        response = await client.get("/guides/orchestrator.md?forge=unknown")

    assert response.status_code == 404
    assert "forge/orchestrator-unknown.md" in response.text
    assert "robomate up --forge github" in response.text


async def test_an_unknown_hub_refuses_the_orchestrator_guide_like_the_join(
    settings: HubSettings,
) -> None:
    """#481 r1-1: no orchestrator guide on a forge-unknown hub; workers keep theirs."""
    from agent_hub.app import create_app

    hub_app = create_app(
        replace(settings, guides_dir=CHECKED_IN_GUIDES),
        hub_info={"forge": "unknown", "hub_id": "test-hub"},
    )

    async with (
        hub_app.router.lifespan_context(hub_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hub_app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        orchestrator = await client.get("/guides/orchestrator.md")
        worker = await client.get("/guides/worker.md")

    assert orchestrator.status_code == 404
    assert "orchestrator guide refused" in orchestrator.text
    assert "forge/orchestrator-unknown.md" in orchestrator.text
    assert "robomate up --forge github" in orchestrator.text
    assert worker.status_code == 200


async def test_two_instances_serve_identical_bytes(settings: HubSettings, guides: Path) -> None:
    """A restart serves the same composed bytes (restart/idempotency, #21)."""
    from agent_hub.app import create_app

    hub_info = {"forge": "gitlab", "hub_id": "test-hub-123"}
    (guides / "forge" / "gitlab.md").write_text(
        "# GitLab Appendix\n", encoding="utf-8", newline="\n"
    )

    bodies = []
    for _ in range(2):
        hub_app = create_app(settings, hub_info=hub_info)
        async with (
            hub_app.router.lifespan_context(hub_app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=hub_app),
                base_url=BASE_URL,
                headers={"Authorization": f"Bearer {TOKEN}"},
            ) as client,
        ):
            response = await client.get("/guides/worker.md")
            assert response.status_code == 200
            bodies.append(response.text)

    assert bodies[0] == bodies[1]


def test_served_guides_name_progress_milestones_and_stall_cadence() -> None:
    """Workers stay visible during long validation instead of tripping a stall (#170)."""

    headings = {
        "implementer": "Implement or address",
        "reviewer": "Review",
        "worker": "Protocol",
    }
    for role, heading in headings.items():
        for forge in ("github", "gitlab"):
            text = served_guide(role, forge, heading)
            assert "stall_after_min" in text
            assert "agent_stalled" in text
            assert "before any wait expected to run longer than a few minutes" in text
    worker = served_guide("worker", "github", "Protocol")
    assert "regression tests failing before the fix" in worker
    implementer = served_guide("implementer", "github", "Implement or address")
    assert "Do not wait for forge CI before `submit_result`" in implementer


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_implementer_guide_opens_the_pr_early(forge: str) -> None:
    """#736: open the PR when targeted tests pass so CI overlaps remaining validation."""

    text = served_guide("implementer", forge, "Implement or address")
    for fragment in (
        "open (or update) the change request as soon as the work is committed",
        "the targeted tests pass",
        "run alongside the remaining validation",
        "the full local suite still runs before `submit_result`",
        "Do not wait for forge CI before `submit_result`",
    ):
        assert fragment in text


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_implementer_guide_submits_without_waiting_for_ci(forge: str) -> None:
    """#798: submit on own validation; the reviewer owns CI-only-platform evidence."""
    guide = served_guide("implementer", forge)
    text = served_guide("implementer", forge, "Implement or address")
    assert all(
        fragment in text
        for fragment in (
            "Do not wait for forge CI before `submit_result`",
            "Submit as soon as your own validation passes",
            "whatever CI is doing",
            "for every implementer task",
            "IMPLEMENT, ADDRESS, NONBLOCKING, CI-REPAIR",
            "and for a rebase",
            "say in the result whether CI was pending, passed, or had already failed at submission",
            "the reviewer owns that evidence",
            "If a finding asks you to confirm something in CI",
            "it names the job or test",
            "read that result if it has finished, or say it is pending and submit",
            "the reviewer confirms it",
        )
    )
    assert "If you wait for CI " + "anyway" not in guide


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_rebase_guide_submits_without_waiting_for_ci(forge: str) -> None:
    """#798: a rebase also submits when its own validation passes."""
    text = served_guide("rebase", forge, "Procedure")
    assert all(
        fragment in text
        for fragment in (
            "Do not wait for forge CI before submitting",
            "submit as soon as your own validation passes",
            "whatever CI is doing",
            "say in the result whether CI was pending, passed, or had already failed",
        )
    )


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_worker_guide_turn_rule_does_not_instruct_a_ci_wait(forge: str) -> None:
    """#798/#115: the turn rule says how to wait, never to wait for CI."""
    guide = served_guide("worker", forge)
    text = served_guide("worker", forge, "Waiting")
    assert "If you wait for CI or other work, wait in the foreground" in text
    assert "Wait for CI" + " and other work in the foreground" not in guide
    assert "Do not end your turn until await_assignment returns release: true" in text


def test_no_served_worker_guide_contains_a_merge_command() -> None:
    """Appendices are worker-only: no served role guide merges, on either forge."""

    for role in ("implementer", "reviewer", "rebase", "worker"):
        for forge in ("github", "gitlab"):
            served = bytes(guide_response(CHECKED_IN_GUIDES, role, forge=forge).body).decode(
                "utf-8"
            )
            assert "pr merge" not in served
            assert "mr merge" not in served


@pytest.mark.parametrize(
    "guide",
    sorted(CHECKED_IN_GUIDES.rglob("*.md")),
    ids=lambda path: path.relative_to(CHECKED_IN_GUIDES).as_posix(),
)
def test_served_guides_hold_no_robomate_toolchain_recipes(guide: Path) -> None:
    """#737: guides describe any target; robomate's toolchain and CI stay in AGENTS.md."""

    text = guide.read_text(encoding="utf-8")
    for fragment in (
        "uv run --locked",
        "PYTEST_XDIST_AUTO_NUM_WORKERS",
        "pytest -n auto",
        "packages/*/src",
        ".venv/bin/python",
        ".venv/Scripts/python",
        "`windows` job",
        "native Windows",
        "bb72365",
        "testing-time-and-waits",
        "testing-patterns",
        "ci-windows-step-logs",
    ):
        assert fragment not in text, (
            f"{guide.relative_to(CHECKED_IN_GUIDES)} carries robomate-specific {fragment!r}"
        )


def test_served_gitlab_reviewer_guide_builds_review_url_from_note_id() -> None:
    """The GitLab reviewer guide gives `<MR URL>#note_<id>` from the Notes response."""

    reviewer = (CHECKED_IN_GUIDES / "reviewer.md").read_text(encoding="utf-8")
    appendix = (CHECKED_IN_GUIDES / "forge" / "gitlab.md").read_text(encoding="utf-8")
    note_recipe = " ".join(section(reviewer + "\n\n" + appendix, "Discussions and reviews").split())
    assert "<MR URL>#note_<id>" in note_recipe
    assert "resolvable" in note_recipe


def test_served_implementer_guide_names_the_run_branch() -> None:
    """M2 Step 7c (#315): the implementer guide carries the named-branch lines."""

    for forge in ("github", "gitlab"):
        served = served_guide("implementer", forge, "Implement or address")
        assert "robomate/<hub>/<agent>/<label>" in served
        assert "hub.branch" in served or "hub names" in served
        assert "later tasks" in served and "reuse" in served
        assert "git switch --no-track -c <branch> origin/<default>" in served
        assert "git push origin <branch>" in served
        assert "without `-u`" in served
        assert "Never delete branches, local or remote" in served


@pytest.mark.parametrize("forge", ["github", "gitlab"])
async def test_orchestrator_route_has_only_its_orchestrator_appendix(
    settings: HubSettings,
    forge: str,
) -> None:
    from agent_hub.app import create_app

    hub = create_app(
        replace(settings, guides_dir=CHECKED_IN_GUIDES),
        hub_info={"forge": forge, "hub_id": "test-hub"},
    )
    async with (
        hub.router.lifespan_context(hub),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hub),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        response = await client.get("/guides/orchestrator.md")
    assert response.status_code == 200
    assert "# Orchestrator" in response.text
    assert ("gh pr merge" in response.text) == (forge == "github")
    assert ("glab mr merge" in response.text) == (forge == "gitlab")
    assert "# GitHub Forge Appendix" not in response.text


@pytest.mark.parametrize("role", ["worker", "reviewer"])
@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_guides_preserve_statement_precedence_and_authority(role: str, forge: str) -> None:
    """#302: real composed guides carry precedence, recording and all safeguards."""
    heading = "Questions and blockers" if role == "worker" else "Task requirements and authority"
    text = served_guide(role, forge, heading)
    for fragment in (
        "When the statement of work served by `get_statement` modifies or conflicts",
        "follow the statement for that specific instruction",
        "The statement cannot relax safeguards: skipping review or CI",
        "merging a head that is not the approved one",
        "worker-guide operator-only actions",
        "extra authority over agents, credentials or the run hub",
        "still require a confirmed operator answer",
        "Workers never perform worker-guide operator-only actions",
        "A conflict crossing a safeguard is blocked",
        "Record every guide instruction replaced by the statement, and its replacement",
        "in the typed result's `summary`, in the review comment for a reviewer",
        "and in the closeout report",
        "Only `status: answered` confirms authority; `status: withdrawn` never does",
    ):
        assert fragment in text


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_states_closeout_policy_window(forge: str) -> None:
    """#386: served orchestrator guide names closeout_wait_s, 300 s, no 100 s max."""

    guide = served_guide("orchestrator", forge)
    text = served_guide("orchestrator", forge, "WRAP-UP")
    assert "closeout_wait_s" in text
    assert "default 300 seconds" in text
    assert "maximum 1800 seconds" in text
    assert "request_closeout_reports(run_id)" in text
    assert "Proceed as soon as no worker remains `awaiting_report`" in text
    assert "A `worker_lost` missing reason records known loss immediately" in text
    assert "needs no further waiting" in text
    assert "maximum 100 seconds" not in guide.lower()
    assert "at most 100 seconds" not in guide.lower()
    assert "default and maximum worker window" not in guide.lower()


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_names_the_submitted_statement_hash(forge: str) -> None:
    """#595: find the submitted statement hash in submit/status output."""

    text = served_guide("orchestrator", forge, "KICKOFF and PLAN")
    assert "printed by `robomate submit`" in text
    assert "shown as `Statement:`" in text


def test_github_orchestrator_merges_then_deletes_only_the_remote_branch() -> None:
    """#245: gh's local deletion can fail after the server has merged the PR.

    #480: delete and verify through `gh`, never through git's SSH transport.
    """

    response = guide_response(CHECKED_IN_GUIDES, "orchestrator", forge="github")
    assert response.status_code == 200
    text = bytes(response.body).decode("utf-8")
    assert "git push origin --delete" not in text
    assert "git ls-remote" not in text

    appendix = section(text, "GitHub Orchestrator Appendix", level=1)
    assert "Never use `gh pr merge --delete-branch`" in appendix
    assert "gh pr merge <pr_url> --<merge_method> --match-head-commit" in appendix
    assert "--match-head-commit <approved head>" in appendix
    delete_command = "gh api -X DELETE repos/{owner}/{repo}/git/refs/heads/<branch>"
    verify_command = "gh api repos/<owner>/<repo>/git/matching-refs/heads/<branch> --method GET"
    assert delete_command in appendix
    assert verify_command in appendix
    assert appendix.index(
        "check_merge_gate(pr_url, expected_head_sha=<approved head>)"
    ) < appendix.index(delete_command)
    # The verify read also appears in the report paragraph above; the deletion
    # step's own verify command must follow the delete command.
    assert appendix.index(delete_command) < appendix.index(
        verify_command, appendix.index(delete_command)
    )


def test_worker_guide_explains_held_task_id_recovery() -> None:
    guide = section(
        (Path(__file__).parents[1] / "guides" / "worker.md").read_text(encoding="utf-8"),
        "Protocol",
    )
    assert "compare the delivered `task_id`" in guide
    assert "your local copy of the ID is wrong" in guide
    assert "restarted bridge" in guide


def test_worker_smoke_documents_submit_limit_and_alternatives() -> None:
    """#403 Option 2: isolated smoke hides gh login; name credential-free routes."""
    guide = (Path(__file__).parents[1] / "guides" / "worker.md").read_text(encoding="utf-8")
    text = _smoke_recipe_section(guide)
    for fragment in (
        "Forge-bound `robomate submit` is not available in the smoke",
        "isolated `XDG_CONFIG_HOME`/`APPDATA` hides `gh`'s login",
        "hub's preflight cannot read repository settings",
        "call `start_workflow(statement=...)` directly",
        "local-path clone (forge `unknown`, gate unbound)",
        "pytest hub fixture with the preflight stubbed",
        "prefer a GitHub origin for a realistic smoke",
    ):
        assert fragment in text
    # No credential spread toward #404: the GH_CONFIG_DIR workaround stays out.
    assert "GH_CONFIG_DIR" not in guide


def _smoke_recipe_section(guide: str) -> str:
    """The isolated-smoke limits block only, whitespace-normalized."""

    start = guide.find("<!-- Isolated smoke hub")
    assert start != -1, "guides/worker.md lost the isolated smoke hub section"
    end = guide.find("\n## ", start)
    assert end != -1, "guides/worker.md smoke section has no following heading"
    return " ".join(guide[start:end].split())


def test_worker_smoke_unsets_the_launcher_hub_variables() -> None:
    """#541, #531: a pinned ROBOMATE_HUB_ID outranks the smoke checkout's bound hub.

    Every collected stripped launcher variable must appear in the smoke-recipe
    section, or be covered by a family the recipe names explicitly
    (``ROBOMATE_TOKEN*``, "every ``HUB_*`` launcher variable"). Kept names
    must stay out of that section.
    """
    guide = (Path(__file__).parents[1] / "guides" / "worker.md").read_text()
    section = _smoke_recipe_section(guide)
    produced = collect_launcher_env_keys()
    stripped = launcher_env_stripped({name for names in produced.values() for name in names})
    families: tuple[tuple[str, Callable[[str], bool]], ...] = (
        ("ROBOMATE_TOKEN*", lambda name: name.startswith("ROBOMATE_TOKEN")),
        ("every `HUB_*` launcher variable", lambda name: name.startswith("HUB_")),
    )
    missing: list[str] = []
    for name in sorted(stripped):
        if any(match(name) for _, match in families):
            continue
        if f"`{name}`" not in section:
            missing.append(name)
    assert not missing, (
        f"smoke recipe in guides/worker.md does not name: {', '.join(missing)}; "
        "add each to the recipe"
    )
    # Families the recipe must actually name for the coverage rules above.
    assert "`ROBOMATE_TOKEN*`" in section
    assert "every `HUB_*` launcher variable" in section
    assert "`ROBOMATE_HUB_ID` would otherwise pin discovery to the run's hub" in section
    # Kept names stay out of the recipe (they may appear elsewhere in the guide).
    present_kept = sorted(name for name in LAUNCHER_KEPT if f"`{name}`" in section)
    assert not present_kept, (
        f"keep-list names must stay out of the smoke recipe: {', '.join(present_kept)}"
    )


@pytest.mark.parametrize("role", ["implementer", "reviewer", "worker", "orchestrator"])
@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_issue_read_recipe_returns_body_and_full_discussion(role: str, forge: str) -> None:
    """#588: a piped issue read must bring back the body and every note, not page one."""

    if role == "orchestrator":
        # The GitHub orchestrator appendix has one heading; the GitLab one puts
        # its read recipes under a level-three heading.
        if forge == "gitlab":
            text = served_guide(role, forge, "GitLab CLI equivalents for reads", level=3)
        else:
            text = served_guide(role, forge, "GitHub Orchestrator Appendix", level=1)
    else:
        heading = (
            "Change requests (pull requests)"
            if forge == "github"
            else "Change requests (merge requests)"
        )
        text = served_guide(role, forge, heading)
    if forge == "github":
        assert "--json title,body,comments" in text
        assert "prints only the comments" in text
    else:
        assert "--comments --per-page 100" in text
        assert "`--page 2`, `--page 3`" in text
        assert "until a page comes back short" in text


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_reviewer_guide_carries_comment_items_deferrals_and_mutations(forge: str) -> None:
    """#588/#600: comment scope, isolated negative cases and the producers search."""

    text = served_guide("reviewer", forge, "Review")
    for fragment in (
        "Carry each acceptance item stated in the issue's comments into the checklist",
        "Give each negative case input that is valid except for the rule under test",
        "When safeguards overlap, neutralize the fallback",
        "Surface and verify each agreed deferral or operator-only item as a finding",
        "`Closes #N` closes the source issue",
        "FOLLOW-UP route before merge",
        "operator-run",
        "suggestions nobody agreed to pursue can stay in the thread",
        "re-run the search for that set's producers",
        "report any producer the check misses as a finding",
    ):
        assert fragment in text


@pytest.mark.parametrize("role", ["reviewer", "implementer"])
@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_mutation_rule_points_at_the_project_recipe(role: str, forge: str) -> None:
    """#665/#678/#737: the generic rule is served; robomate's recipe lives in docs."""

    heading = "Implement or address" if role == "implementer" else "Review"
    text = served_guide(role, forge, heading)
    fragments = [
        "fails with the fix removed",
        "the project's documented method",
        "control run",
        "the test's own assertion",
    ]
    if role == "reviewer":
        fragments.append("Do not alter, commit, or push production files")
    else:
        fragments.append("Name in the change request what was reverted and the failure it produced")
    for fragment in fragments:
        assert fragment in text


def regression_check_doc() -> str:
    path = CHECKED_IN_GUIDES.parent / "docs/development/regression-check.md"
    return " ".join(path.read_text(encoding="utf-8").split())


def test_regression_check_recipe_is_sandbox_safe() -> None:
    """#665/#678: archive-copy default, absolute scratch path and pwd guard before edits."""

    text = regression_check_doc()
    for fragment in (
        "M=$(mktemp -d)",
        'git archive <sha> | tar -x -C "$M"',
        "<workspace>/.venv/bin/python -m pytest",
        "editable installs still point at the workspace",
        "fall back to `git worktree add` outside the sandbox",
        'run `set -e`, `cd "$M" || exit 1` and `[ "$(pwd)" = "$M" ] || exit 1`',
        'never `cd "$TMPDIR/…"`',
        "confirm `git status --porcelain --untracked-files=no` in your own worktree is empty",
    ):
        assert fragment in text


def test_regression_check_recipe_runs_the_copy_sources() -> None:
    """#678: the copy's sources win, the import check proves it, and the limit is exact."""

    text = regression_check_doc()
    for fragment in (
        'PYTHONPATH="$(ls -d "$M"/packages/*/src | paste -sd:)"',
        "$env:PYTHONPATH = (Get-ChildItem \"$M/packages/*/src\").FullName -join ';'",
        "import importlib, sys; m = importlib.import_module(sys.argv[2]); "
        "sys.exit(0 if m.__file__.startswith(sys.argv[1]) else 1)",
        '"$M" agent_hub || exit 1',
        "valid unless the change alters dependencies, entry points or the set of "
        "workspace packages",
        "removes `PYTHONPATH` from a child process",
        "`test_isolated_machine_state_strips_launcher_identity` in `tests/test_conftest.py`",
        "`test_no_cwd_bridge_ignores_lane_clone_identity` in `tests/test_workspace.py`",
        "relative to its own file",
        "`test_role_principle_and_decision_ownership_across_docs_and_guides`, "
        "which runs `git grep` with `cwd=ROOT`",
        "control run in the same copy with the fix restored",
        "the failure without the fix must come from the test's own assertion",
        "about 60 s per test, about 2 minutes for the `bb72365` pair",
    ):
        assert fragment in text


def test_mutation_recipe_pins_each_copy_in_its_own_section() -> None:
    """#888: a document pin is mutated per copy, by moving text and for absence."""

    path = CHECKED_IN_GUIDES.parent / "docs/development/testing-patterns.md"
    recipe = " ".join(
        section(
            path.read_text(encoding="utf-8"),
            "Pin the section that carries a rule, then mutate each copy",
            level=3,
        ).split()
    )
    for fragment in (
        "Delete each copy of the rule on its own",
        "Move required text outside the pinned section",
        "Place forbidden text inside and outside the section",
        "Restore and run the control",
        "State a rule once where a document allows it",
        "the other copy satisfied every fragment",
    ):
        assert fragment in recipe, f"testing-patterns recipe missing {fragment!r}"


@pytest.mark.parametrize(
    ("role", "rules"),
    [
        (
            "implementer",
            (
                "list in the change-request description `Closes #N` for each one fully met",
                "`Part of #N: <what remains>` for each one partly met",
                "Judge against the whole folded issue",
            ),
        ),
        (
            "reviewer",
            (
                "compare them with the change-request description's `Closes #N` and "
                "`Part of #N: <what remains>` list",
                "Raise a finding for any folded issue that is missing, "
                "or marked closed but not actually met",
            ),
        ),
    ],
)
@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_guides_account_for_folded_issues(
    role: str, rules: tuple[str, ...], forge: str
) -> None:
    """#827: issues folded into a step are closed, or listed with what remains."""

    heading = "Implement or address" if role == "implementer" else "Review"
    text = served_guide(role, forge, heading)
    for fragment in (
        "name other issues the step takes or covers",
        'an `**Also covers:**` line, or "takes #N" in a triage comment',
        "each of these folded issues with its discussion",
        *rules,
    ):
        assert fragment in text


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_reviewer_guide_requires_ci_only_platform_evidence(forge: str) -> None:
    """#736/#798: verdicts don't wait for CI; the exception is a CI-only platform (#588)."""

    # #888: the guide states the rule in step 4 and again under Submit. Pin each
    # copy in its own section, so deleting either one fails instead of the other
    # copy satisfying a whole-file fragment search.
    review = served_guide("reviewer", forge, "Review")
    for fragment in (
        "do not wait for the project's required CI checks by default",
        "whether CI was pending, passed, or had already failed at submission",
        "If a required check had already failed, name it",
        "a failure the change causes is a blocking finding",
        "otherwise submit the verdict and leave it to the merge gate",
        "the merge gate owns CI",
        "a platform the project supports",
        "the project's documented method",
        "the relevant tests ran rather than skipped",
        "Wait for CI only when the change is material to",
        "The reviewer judges materiality from the diff",
        "an assignment never states or hints at a judgement in either direction",
        "test code counts when it launches a subprocess or exercises paths, locks or encoding",
        "CI failure after approval takes the existing CI-REPAIR route and a "
        "re-review of the new head",
        "A finding never asks the implementer to confirm something in CI at the next head",
        "including verifying a step or job for a platform only CI can run",
        "name the job or test",
        "say the implementer submits with CI pending at submission",
        "confirm that evidence yourself at the reviewed head",
        "rather than requiring the implementer to wait for it",
        "a CI line explicitly labelled `at submit_result`",
        "valid submission-time snapshot",
        "State the materiality judgement and its reasoning in the review comment",
        "a test counts when it launches a subprocess or uses paths, locks or encodings",
    ):
        assert fragment in review, f"reviewer/{forge} Review missing {fragment!r}"

    submit = served_guide("reviewer", forge, "Submit `ReviewerResult`")
    for fragment in (
        "do not wait for the project's required CI checks by default",
        "whether CI was pending, passed, or had already failed at submission",
        "the merge gate owns CI",
        "a platform the project supports",
        "the project's documented method",
        "the relevant tests ran rather than skipped",
        "Wait for CI only when the change is material to",
        "approve only after the relevant checks have passed on that platform at the reviewed head",
        "Cite the CI result or the native validation command and outcome",
        "passed while they skipped, is not a pass",
    ):
        assert fragment in submit, f"reviewer/{forge} Submit missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_forbids_steering_the_review(forge: str) -> None:
    """#900 r1-2: pin the initial REVIEW and RE-REVIEW rules in their own paragraphs."""

    text = " ".join(
        bytes(guide_response(CHECKED_IN_GUIDES, "orchestrator", forge=forge).body)
        .decode("utf-8")
        .split()
    )
    initial = served_section(
        text, "CI belongs to the merge gate, not the review round", "For `changes_requested`"
    )
    for fragment in (
        "A REVIEW assignment carries no materiality statement in either direction",
        "no hint at one",
        'no hint at one ("normally material", "as before", "treat this as material", or a '
        "parenthetical naming tests or subprocesses)",
        "and no instruction about waiting for CI",
        '("wait for CI" or "do not wait for <platform> CI")',
        "It asks the reviewer to judge materiality from the diff",
        "name the CI-evidence method it used",
        "the neutral wording "
        '"Judge materiality from the diff and name the CI-evidence method you used."',
        "does not warn",
        "The hub warns when a review assignment's instructions mention materiality",
        "that warning means drop the steering from later assignments, not repeat it",
    ):
        assert fragment in initial, f"initial REVIEW paragraph missing {fragment!r}"

    rereview = served_section(text, "After a completed address task", "Apply `max_review_rounds`")
    for fragment in (
        "A RE-REVIEW assignment follows the same rule as a REVIEW",
        "no materiality statement in either direction",
        "no hint at one",
        "and no instruction about waiting for CI",
        "even when an earlier round or the implementer's summary framed it that way",
    ):
        assert fragment in rereview, f"RE-REVIEW paragraph missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_forbids_asking_the_implementer_to_confirm_ci(
    forge: str,
) -> None:
    """#1041: ADDRESS/fix assignments submit with CI pending; the reviewer confirms."""

    text = " ".join(
        bytes(guide_response(CHECKED_IN_GUIDES, "orchestrator", forge=forge).body)
        .decode("utf-8")
        .split()
    )
    address = served_section(
        text,
        "For `changes_requested`, assign the implementer an ADDRESS task",
        "After a completed address task",
    )
    for fragment in (
        "An ADDRESS or other fix assignment never asks the implementer",
        "never asks the implementer to confirm CI results or to wait for CI",
        "including verifying a step for a platform only CI can run "
        "at the next head or returning its evidence from CI",
        "It says to submit with CI pending",
        "saying in the result whether CI was pending, passed, or had already failed at submission",
        "the reviewer confirms any CI evidence at the reviewed head",
        "The hub warns when an implementer assignment's instructions steer toward "
        "waiting for or confirming CI",
        "drop the steering from later assignments, not repeat it",
        'The neutral wording "Submit with CI pending; the reviewer confirms CI '
        'evidence." does not warn',
    ):
        assert fragment in address, f"ADDRESS paragraph missing {fragment!r}"

    for fragment in (
        "any unfiltered run over the changed files listed separately from filtered "
        "acceptance commands, without the filter",
        "so the filter does not narrow it",
    ):
        assert fragment in text, f"orchestrator guide missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_triages_ci_failures_before_repair(forge: str) -> None:
    """#588: a failed check is diagnosed before any repair task is assigned."""

    text = served_guide("orchestrator", forge, "MERGE")
    for fragment in (
        "before assigning a repair, read the failed step",
        "compare its signature (exit code, killed process, message) with what the change does",
        "An identifiable infrastructure failure",
        "that re-run is not a code repair task",
        "reproduce it on the base under comparable conditions",
        "A passing same-head re-run alone leaves the cause unresolved",
        "say so in the log",
    ):
        assert fragment in text

    review = served_guide("orchestrator", forge, "REVIEW, ADDRESS, and RE-REVIEW")
    assert (
        "CI failure after approval takes the existing CI-REPAIR route and a "
        "re-review of the new head"
    ) in review


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_secures_followup_tracking_urls(forge: str) -> None:
    """#588: agreed deferrals and operator-only items have a tracked URL before merge."""

    text = served_guide("orchestrator", forge, "REVIEW, ADDRESS, and RE-REVIEW")
    for fragment in (
        (
            "secure an open tracking issue URL for each agreed deferral or "
            "operator-only item before merge"
        ),
        "`Closes #N` closes the source issue",
        "route operator-only work to an `operator-run` issue",
    ):
        assert fragment in text


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_guides_state_the_refused_filing_fallback(forge: str) -> None:
    """#366: a refused forge write becomes blocked, then an operator filing."""

    orchestrator = served_guide("orchestrator", forge, "REVIEW, ADDRESS, and RE-REVIEW")
    for fragment in (
        "FOLLOW-UP route keeps filing in the worker's hands with no permission change",
        "automatic approval review refuses that forge write",
        "returns `blocked` naming the rejection and uses no other publication route",
        "asks the operator with `ask_user` to file the issue by hand",
        "records the resulting issue number",
    ):
        assert fragment in orchestrator

    worker = served_guide("worker", forge, "Questions and blockers")
    for fragment in (
        "follow-up issue-filing or change-request (PR) creation task",
        "automatic approval review refuses the forge write",
        "return `blocked` naming the rejection and use no other publication route",
        "Alice then asks the operator, the operator files it, and Alice records the number",
        "no alternate connector, tool or identity",
        (
            "for a blocked PR creation, Alice routes it to the operator through "
            "generic escalation instead"
        ),
    ):
        assert fragment in worker


def test_github_appendix_uses_the_gh_cli_for_forge_writes() -> None:
    """#366: a built-in connector drew the refusal and posts under another identity."""

    appendix = (CHECKED_IN_GUIDES / "forge" / "github.md").read_text(encoding="utf-8")
    # The body-file and CLI rules sit in the appendix preamble, before its first
    # heading; the issue command lives in its own section.
    preamble = " ".join(appendix.split("## Change requests (pull requests)", 1)[0].split())
    for fragment in (
        "Make every forge write with the `gh` CLI",
        "not with a harness's built-in GitHub connector",
        "`codex_apps/github.*`",
        "posts under a different identity",
        "--body-file",
    ):
        assert fragment in preamble

    follow_up = " ".join(section(appendix, "Follow-up issues").split())
    assert "gh issue create --title" in follow_up


@pytest.mark.parametrize("role", ["worker", "implementer", "reviewer", "rebase", "orchestrator"])
@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_guides_never_pass_markdown_bodies_inline(role: str, forge: str) -> None:
    """#563: Bash and PowerShell silently mangle inline Markdown bodies."""

    text = bytes(guide_response(CHECKED_IN_GUIDES, role, forge=forge).body).decode("utf-8")
    for inline in ('--body "', '--description "', '--message "'):
        assert inline not in text, f"{role}/{forge} still shows inline {inline!r}"
    if forge == "github":
        assert "--body-file" in text


@pytest.mark.parametrize(
    "appendix",
    ["orchestrator-github.md", "orchestrator-gitlab.md"],
)
def test_orchestrator_appendices_read_back_the_merge_with_the_gate(appendix: str) -> None:
    """#553: the post-merge read-back records merged_sha in the hub, not the forge CLI."""

    text = " ".join((CHECKED_IN_GUIDES / "forge" / appendix).read_text(encoding="utf-8").split())
    assert "check_merge_gate(pr_url, expected_head_sha=<approved head>)" in text
    for required in ("`pr_state == merged`", "`head_matches`", "`merged_sha`"):
        assert required in text, f"{appendix} missing {required!r}"


def test_orchestrator_guide_posts_the_merge_record_comment_on_the_pr() -> None:
    """#707: the PR, not only the hub log, carries the path from approval to merge."""

    orchestrator = (CHECKED_IN_GUIDES / "orchestrator.md").read_text(encoding="utf-8")
    merge = " ".join(section(orchestrator, "MERGE").split())
    for fragment in (
        "After the merged read-back succeeds",
        "agent-identified comment on the PR",
        "`Orchestrator agent <name> on behalf of <account>`",
        "orchestrator's merge record",
        "`workflow.pr_url`",
        "`workflow.approved_sha`",
        "`workflow.delivery_merged_sha`",
        "final approving review",
        "last approving `ReviewerResult` before merge",
        "a clean rebase adds no review",
        "`reviewed_head_sha`",
        "report `Approved head SHA`",
        "report `Reviewed head`",
        "report `Review URL`",
        "`robomate report <run>`",
        "full 40-character SHA",
        "approving review-comment URL",
        "and the approved head when it differs",
        "rebased head that retained approval",
        "any CI failure on a reviewed or approved head along the path",
        "pre-existing flake",
        "matching failure on main at",
        "any repair or re-run",
        "the PR or issue that fixed it",
        "any rebase: the head before -> after",
        "the base before and after",
        "the new head",
        "`conflict_files: []`",
        "clean-rebase rule",
        "focused re-review URL",
        "any operator decision that changed the path",
        "`question_id`",
        "without speaking for the operator",
        "the final check names and results",
        "the merged SHA",
        "one or two lines",
    ):
        assert fragment in merge, f"MERGE missing {fragment!r}"

    wrap_up = " ".join(section(orchestrator, "WRAP-UP").split())
    for fragment in (
        "`deliver: pr`",
        "same agent-identified PR record comment",
        "unmerged by policy",
        "no merged SHA",
    ):
        assert fragment in wrap_up, f"WRAP-UP missing {fragment!r}"


@pytest.mark.parametrize(
    ("appendix", "command"),
    [
        ("orchestrator-github.md", "gh pr comment <pr_url> --body-file <file>"),
        (
            "orchestrator-gitlab.md",
            "glab api --hostname <host> --method POST "
            "projects/<group%2Fproject>/merge_requests/<iid>/notes -F body=@<file>",
        ),
    ],
)
def test_orchestrator_appendices_post_the_merge_record_comment(appendix: str, command: str) -> None:
    """#707: each orchestrator appendix carries the merge-record comment command."""

    text = " ".join((CHECKED_IN_GUIDES / "forge" / appendix).read_text(encoding="utf-8").split())
    assert command in text, f"{appendix} missing the comment command"
    for fragment in (
        "merge-record comment",
        "`Orchestrator agent <name> on behalf of <account>`",
        "reviewed head (full SHA)",
        "review-comment URL of the final approving review",
        "last approving `ReviewerResult` before merge",
        "clean rebase adds no review",
        "the approved head when it differs",
        "rebased head",
        "any CI failure on a reviewed or approved head along the path",
        "diagnosis and repair or re-run",
        "rebase's head before -> after",
        "`conflict_files`",
        "operator decision",
        "`question_id`",
        "final check names and results",
        "merged SHA",
        "`deliver: pr`",
        "unmerged by policy",
    ):
        assert fragment in text, f"{appendix} missing {fragment!r}"


@pytest.mark.parametrize(
    "appendix",
    ["github.md", "gitlab.md", "orchestrator-github.md", "orchestrator-gitlab.md"],
)
def test_forge_appendices_state_the_body_file_rule(appendix: str) -> None:
    """#563: each appendix says where the body file lives and that shells mangle inline Markdown."""

    text = (CHECKED_IN_GUIDES / "forge" / appendix).read_text(encoding="utf-8")
    normalized = " ".join(text.split())
    for fragment in (
        "uniquely named file",
        "agent's own temporary directory",
        "never a shared `/tmp` path",
        "Never pass Markdown inline",
        "POSIX shells and PowerShell",
    ):
        assert fragment in normalized, f"{appendix} missing {fragment!r}"
    if appendix.endswith("gitlab.md"):
        # glab api -F is key=value; the value starts with @ to read a file (r1-1).
        assert "`-F <field>=@<file>`" in normalized, f"{appendix} missing key=@file form"
        assert "`-F <field>@<file>`" not in normalized, f"{appendix} shows key@file without ="


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_guides_state_role_principle_and_reservation_decision_ownership(
    forge: str,
) -> None:
    """#88: served orchestrator, implementer and reviewer guides assign decisions to workers."""
    # The role principle sits in the preamble before the first heading; the
    # reservation rule lives in KICKOFF, so pin each where it is stated.
    orchestrator = served_guide("orchestrator", forge)
    for fragment in (
        "The orchestrator runs the process; it does not decide the work (spec §5).",
        '"Do not tell it which findings to accept"',
    ):
        assert fragment in orchestrator

    kickoff = served_guide("orchestrator", forge, "KICKOFF and PLAN")
    for fragment in (
        "The implementer proposes whether the work needs a shared monotonic counter",
        "Alice does not choose counter values or decide content questions about counters.",
        "Include the resolved reservations issue target in the assignment",
    ):
        assert fragment in kickoff

    implementer = served_guide("implementer", forge, "Implement or address")
    assert "Propose any shared-counter reservation decision in the change request" in implementer
    assert (
        "state the claimed counter and value in the change request for the reviewer to check"
        in implementer
    )

    reviewer = served_guide("reviewer", forge, "Review")
    assert "Check the implementer's proposed shared-counter reservation decision" in reviewer


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_guides_repeat_never_end_turn_at_interactive_break_points(forge: str) -> None:
    """#396: repeat never-end-turn and forbidden phrasing at all three #316 break points."""
    protocol = served_guide("worker", forge, "Protocol")
    for fragment in (
        "A timeout is normal: immediately call `await_assignment()` again",
        "even after many consecutive timeouts",
        "Never end your turn to wait for Alice or the operator",
        "interactive session",
        "silently idle at the prompt while the bridge keeps heartbeating",
        '"stopped holding"',
        '"ask me to keep waiting"',
        '"tell me when…"',
        "while waiting for an assignment, every reply must call `await_assignment()` "
        "until it delivers a task or returns `release: true`",
        "Immediately return to `await_assignment()` in the foreground after `submit_result`",
        "even while forge CI is still running or has failed",
        "Do not leave `await_assignment()` to watch, diagnose, or retry CI on your own",
        "Alice's merge gate owns CI",
        "Never end your turn after submitting a result",
    ):
        assert fragment in protocol, f"worker/{forge} Protocol missing {fragment!r}"

    waiting = served_guide("worker", forge, "Waiting")
    for fragment in (
        "interactive session",
        '"stopped holding"',
        '"ask me to keep waiting"',
        '"tell me when…"',
        "An interactive session does not exit",
        "sits silently at its prompt while its MCP bridge keeps heartbeating",
    ):
        assert fragment in waiting, f"worker/{forge} Waiting missing {fragment!r}"

    implementer = served_guide("implementer", forge, "Submit `ImplementerResult`")
    for fragment in (
        "After `submit_result` returns, immediately call `await_assignment()` in the foreground",
        "even while forge CI is still running or has failed",
        "Do not leave `await_assignment()` to watch or diagnose CI on your own",
        "Alice's merge gate owns CI",
        "never end your turn",
    ):
        assert fragment in implementer, f"implementer/{forge} missing {fragment!r}"

    event_loop = served_guide("orchestrator", forge, "Durable event loop")
    for fragment in (
        "A timeout is normal: immediately call `wait_for_event` again, "
        "and never end your turn on a timeout",
        "In an interactive session, ending your turn leaves you silently idle at the prompt "
        "while the MCP bridge keeps heartbeating",
        '"stopped holding"',
        '"ask me to keep waiting"',
        '"tell me when…"',
    ):
        assert fragment in event_loop, f"orchestrator/{forge} event loop missing {fragment!r}"

    escalation = served_guide("orchestrator", forge, "Escalation")
    for fragment in (
        "After `ask_user` returns, keep calling `wait_for_event` until the `user_answered` event",
        "a timeout is normal and means call `wait_for_event` again",
        "Never end the turn to wait for the operator",
        "in an interactive session that leaves you silently idle at the prompt "
        "while the bridge keeps heartbeating",
        '"stopped holding"',
        '"ask me to keep waiting"',
        '"tell me when…"',
    ):
        assert fragment in escalation, f"orchestrator/{forge} escalation missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_implementer_guide_maps_each_requested_item(forge: str) -> None:
    """#886: step 6 maps every requested item and keeps Validation lines current."""

    guide = served_guide("implementer", forge)
    step6 = guide.split("6. Push with `git push origin <branch>`", 1)[1].split(
        "7. Post necessary", 1
    )[0]
    for fragment in (
        "one row per item",
        "including items added in comments",
        "where the item lives (file or section)",
        "its test or pin",
        "why it is not in this change request",
        "an operator decision with its question id",
        "a follow-up issue `#N`",
        "copies of a shared behaviour or instruction you changed",
        "a rule, phrase, name, field, constant, query or validator",
        "each search hit you leave unchanged",
        "with the reason",
        "Validation lines up to date with the final results before `submit_result`",
        "no `running` or `pending` wording remains for a check that has since finished",
    ):
        assert fragment in step6, f"implementer/{forge} step 6 missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_reviewer_guide_checks_item_map_and_unchanged_hits(forge: str) -> None:
    """#886: the map, unchanged-hit reasons and Validation lines are checked."""

    guide = served_guide("reviewer", forge)
    step3 = guide.split("3. Review the actual diff", 1)[1].split(
        "4. Run tests for the changed code", 1
    )[0]
    for fragment in (
        "change-request description's item map against the issue, its comments and the statement",
        "including one added in a comment",
        "A missing row is an unmet item",
        "each search hit the implementer leaves unchanged",
        "what the copy says about itself",
        "whether an open issue or a documented procedure still uses it",
        "a reason that either check invalidates is a finding",
        "calls itself historical while an open issue still treats it as the live procedure",
        "Validation lines name the final result of each check",
        "no `running` or `pending` wording for a check that has finished",
    ):
        assert fragment in step3, f"reviewer/{forge} step 3 missing {fragment!r}"

    step6 = guide.split("6. Post the assessment", 1)[1].split(
        "## Task requirements and authority", 1
    )[0]
    for fragment in (
        "item-map row in that checklist",
        "Validation lines are current at this head",
    ):
        assert fragment in step6, f"reviewer/{forge} step 6 missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_reviewer_guide_compares_branches_and_inverse_operations(
    forge: str,
) -> None:
    """#891: a shared tool's new branch or inverse operation mirrors the original."""

    guide = served_guide("reviewer", forge)
    step3 = guide.split("3. Review the actual diff", 1)[1].split(
        "4. Run tests for the changed code", 1
    )[0]
    for fragment in (
        "adds a branch to a shared tool, or an inverse operation (uninstall, remove, revert)",
        "compare the new path with the original side by side",
        "guards, wrappers, identity updates and error mapping",
        "Report a difference the new path should have carried as a finding",
        "ask for a test with two consumers of the shared resource",
        "one exercised while the other stays configured",
    ):
        assert fragment in step3, f"reviewer/{forge} step 3 missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_routes_items_naming_it_as_decider(forge: str) -> None:
    """#886: an item naming the orchestrator is routed; open ones stay outstanding."""

    kickoff = served_guide("orchestrator", forge, "KICKOFF and PLAN")
    for fragment in (
        "names the orchestrator as its decider is routed, not taken",
        "a content question goes to the implementer to propose",
        "the reviewer to accept or challenge",
        "an operator question goes through `ask_user`",
        "Alice does not decide it",
    ):
        assert fragment in kickoff, f"orchestrator/{forge} KICKOFF missing {fragment!r}"

    wrap_up = served_guide("orchestrator", forge, "WRAP-UP")
    for fragment in (
        "An issue item routed under KICKOFF that is still open is listed in `outstanding_items`",
        "never reported as `none`",
    ):
        assert fragment in wrap_up, f"orchestrator/{forge} WRAP-UP missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_names_who_proposes_filed_decision_items(forge: str) -> None:
    """#886/#576: a filed issue names who proposes each decision, not the orchestrator."""

    guide = served_guide("orchestrator", forge)
    follow_up = guide.split("Through that same FOLLOW-UP route", 1)[1].split(
        "The FOLLOW-UP route keeps filing", 1
    )[0]
    for fragment in (
        "Any issue an agent files at the operator's request names who proposes each decision item",
        "a content decision names the implementing worker",
        "an operator decision is written as an open question for the operator",
        "the orchestrator is never named as the decider",
    ):
        assert fragment in follow_up, f"orchestrator/{forge} FOLLOW-UP missing {fragment!r}"


def _normalized_guide_file(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_worker_guide_rereads_the_change_request_before_closeout(forge: str) -> None:
    """#915: a closeout report's PR state comes from a fresh forge read."""

    guide = served_guide("worker", forge)
    section = guide.split(
        "A `{closeout_requested: true, run_id, deadline, instructions, "
        "closeout_context}` response is",
        1,
    )[1].split("3. When assigned", 1)[0]
    for fragment in (
        "Before you write `outstanding_items`",
        "or make any claim about the change request",
        "that it is open, merged, or has checks pending",
        "re-read its current state from the forge",
        "your forge appendix's change-request state read",
        "report what that read shows, with the time of the read",
    ):
        assert fragment in section, f"worker/{forge} closeout paragraph missing {fragment!r}"


@pytest.mark.parametrize(
    ("appendix", "command", "fields"),
    [
        (
            "github.md",
            "gh pr view <number> --json state,mergedAt,statusCheckRollup",
            ("state", "mergedAt", "statusCheckRollup"),
        ),
        (
            "gitlab.md",
            "glab api projects/<group%2Fproject>/merge_requests/<iid> --hostname <host>",
            (".state", ".merged_at", "pipeline"),
        ),
    ],
)
def test_forge_appendices_name_the_change_request_state_read(
    appendix: str, command: str, fields: tuple[str, ...]
) -> None:
    """#915: each worker appendix names the closeout state read in its PR section."""

    raw = (CHECKED_IN_GUIDES / "forge" / appendix).read_text(encoding="utf-8")
    title = (
        "Change requests (pull requests)"
        if appendix == "github.md"
        else "Change requests (merge requests)"
    )
    change_requests = " ".join(section(raw, title).split())
    assert "Read a change request's current state" in change_requests
    assert command in change_requests, f"{appendix} PR section missing {command!r}"
    assert "before a report states whether the change request is open or merged" in change_requests
    assert "time of the read" in change_requests
    for field in fields:
        assert field in change_requests, f"{appendix} PR section missing {field!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_rereads_before_reporting_change_request_state(
    forge: str,
) -> None:
    """#915: Alice's own report also reports only a fresh change-request read."""

    guide = served_guide("orchestrator", forge)
    section = guide.split(
        "Workers' one final report is labelled `collected_before_closeout`",
        1,
    )[1].split("Ordinary runs require no roadmap decision", 1)[0]
    for fragment in (
        "Before you write your report's `outstanding_items`",
        "or make any claim in it about a change request",
        "that it is open, merged, or has checks pending",
        "re-read its current state from the forge",
        "your forge appendix's change-request state read",
        "report what that read shows, with the time of the read",
    ):
        assert fragment in section, f"orchestrator/{forge} report paragraph missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_closeout_guide_rereads_before_reporting_change_request_state(
    forge: str,
) -> None:
    """#915: the CloseoutResult reports only a fresh change-request read."""

    guide = served_guide("closeout", forge)
    section = guide.split("Do not silently mark unfinished work done", 1)[1].split(
        "Submit a `CloseoutResult`", 1
    )[0]
    for fragment in (
        "Before any field of the `CloseoutResult`",
        "`summary`, an item, a step's `note`, or `blocker`",
        "states whether the change request is open, merged, or has checks pending",
        "re-read its current state from the forge",
        "your forge appendix's change-request state read",
        "report what that read shows, with the time of the read",
    ):
        assert fragment in section, f"closeout/{forge} missing {fragment!r}"


@pytest.mark.parametrize(
    ("appendix", "command", "fields"),
    [
        (
            "orchestrator-github.md",
            "gh pr view <pr_url> --json state,mergedAt,statusCheckRollup",
            ("mergedAt", "statusCheckRollup"),
        ),
        (
            "orchestrator-gitlab.md",
            "glab api --hostname <host> projects/<group%2Fproject>/merge_requests/<iid>",
            (".merged_at", "head pipeline"),
        ),
    ],
)
def test_orchestrator_appendices_name_the_change_request_state_read(
    appendix: str, command: str, fields: tuple[str, ...]
) -> None:
    """#915: each orchestrator appendix names the state read her report uses."""

    text = _normalized_guide_file(CHECKED_IN_GUIDES / "forge" / appendix)
    assert command in text, f"{appendix} missing {command!r}"
    assert "time of the read" in text
    for field in fields:
        assert field in text, f"{appendix} missing {field!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_tracks_triage_removed_checks(forge: str) -> None:
    """#887: a check triage removed from merge acceptance needs an open home."""

    guide = served_guide("orchestrator", forge)
    follow_up = guide.split("Through that same FOLLOW-UP route", 1)[1].split(
        "The FOLLOW-UP route keeps filing", 1
    )[0]
    for fragment in (
        "A check the issue's triage note removed from merge acceptance is not a "
        "team-agreed deferral",
        "needs no new tracking issue",
        "an entry in the repository's live-validation issue",
        "ordinary runs will exercise",
        "open operator-run issue (or a pointer comment on one)",
        "Until the repository publishes a proposed live-validation entry, its home "
        "is the open live-validation issue URL together with the proposal's name",
        "use the entry URL once it exists",
        "Before merge, make sure the change-request description lists the check with that home",
        "If the triage note names no home, route the check as an ordinary deferral",
        "the open tracking issue that route secures is its home",
    ):
        assert fragment in follow_up, f"orchestrator/{forge} FOLLOW-UP missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_implementer_guide_lists_triage_removed_checks(forge: str) -> None:
    """#887: the description gives each triage-removed check its home heading."""

    guide = served_guide("implementer", forge)
    step6 = guide.split("6. Push with `git push origin <branch>`", 1)[1].split(
        "7. Post necessary", 1
    )[0]
    for fragment in (
        "When the issue's triage note removed a check from merge acceptance",
        "under its own heading",
        "`Proposed live-validation entry: <check>`",
        "`Tracked on #N: <check>`",
        "an open operator-run issue or pointer comment",
        "for an ordinary deferral's open tracking issue when the triage note named no home",
        "name the repository's open live-validation issue URL until the entry is published",
        "the entry's own URL replaces it once it exists",
        "Do not edit the repository's live-validation issue yourself",
    ):
        assert fragment in step6, f"implementer/{forge} step 6 missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_reviewer_guide_checks_triage_removed_checks(forge: str) -> None:
    """#887: the reviewer checks each triage-removed check is listed with its home."""

    guide = served_guide("reviewer", forge)
    step5 = guide.split("5. Alice supplies an `r<number>-` prefix", 1)[1].split(
        "6. Post the assessment", 1
    )[0]
    for fragment in (
        "For each check the issue's triage note removed from merge acceptance",
        "check that the change-request description lists it with its home",
        "a published entry in the repository's live-validation issue",
        "the open live-validation issue URL with the named proposal until that entry is published",
        "an open operator-run issue or its pointer comment",
        "an ordinary deferral's open tracking issue when the triage note named no home",
        "A missing one is a finding",
    ):
        assert fragment in step5, f"reviewer/{forge} step 5 missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_reports_triage_removed_checks_outstanding(
    forge: str,
) -> None:
    """#887: the close-out report gives a triage-removed check its home URL."""

    wrap_up = served_guide("orchestrator", forge, "WRAP-UP")
    for fragment in (
        "A check the issue's triage note removed from merge acceptance is listed "
        "with its home's URL",
        "its live-validation entry, or the open live-validation issue URL with the "
        "named proposal until that entry is published",
        "the open operator-run issue or pointer comment",
        "an ordinary deferral's open tracking issue",
        "Never report it as `none`",
    ):
        assert fragment in wrap_up, f"orchestrator/{forge} WRAP-UP missing {fragment!r}"


_FORGE_STATE_FRAGMENTS = (
    "any other forge state",
    "whether a remote branch exists",
    "whether a follow-up issue has been filed and at what URL",
    "verify that claim live at write time rather than inferring it from a remembered guide rule",
    "branch-existence read",
    "appendix's issue read",
    "record where the claim is made how you verified it",
    "cannot be verified live, mark it unverified",
)


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_worker_guide_verifies_every_forge_state_claim_live(forge: str) -> None:
    """#1037: the worker live-check rule covers branches and follow-up issues, not only PR state."""

    guide = served_guide("worker", forge)
    section = guide.split(
        "A `{closeout_requested: true, run_id, deadline, instructions, "
        "closeout_context}` response is",
        1,
    )[1].split("3. When assigned", 1)[0]
    for fragment in _FORGE_STATE_FRAGMENTS:
        assert fragment in section, f"worker/{forge} closeout paragraph missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_verifies_every_forge_state_claim_live(forge: str) -> None:
    """#1037: Alice's own report carries the same all-forge-state live-check rule."""

    guide = served_guide("orchestrator", forge)
    section = guide.split(
        "Workers' one final report is labelled `collected_before_closeout`",
        1,
    )[1].split("Ordinary runs require no roadmap decision", 1)[0]
    for fragment in _FORGE_STATE_FRAGMENTS:
        assert fragment in section, f"orchestrator/{forge} report paragraph missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_closeout_guide_verifies_every_forge_state_claim_live(forge: str) -> None:
    """#1037: every CloseoutResult field's forge-state claims are verified live at write time."""

    guide = served_guide("closeout", forge)
    section = guide.split("Do not silently mark unfinished work done", 1)[1].split(
        "Submit a `CloseoutResult`", 1
    )[0]
    for fragment in (
        "any other forge state",
        "whether a remote branch exists",
        "whether a follow-up issue has been filed and at what URL",
        "verify that claim live at write time rather than inferring it from a remembered "
        "guide rule",
        "branch-existence read",
        "appendix's issue read",
        "record in that field how you verified it",
        "cannot be verified live, say so in that field",
    ):
        assert fragment in section, f"closeout/{forge} missing {fragment!r}"


_FINDING_STATE_AND_DESCRIPTION_FRAGMENTS = (
    "Before listing a finding as outstanding or resolved",
    "check its state in the hub's `closeout_context`",
    "report that state, not your memory of the review",
    "If an item concerns the PR/MR description",
    "re-read the description",
    "give the time of the read",
)


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_closeout_guide_checks_finding_state_and_rereads_description(forge: str) -> None:
    """#1102: closeout items use the hub's finding state and a fresh description read."""

    guide = served_guide("closeout", forge)
    section = guide.split("Complete the assigned run's close-out", 1)[1].split(
        "For every pending finding", 1
    )[0]
    for fragment in _FINDING_STATE_AND_DESCRIPTION_FRAGMENTS:
        assert fragment in section, f"closeout/{forge} missing {fragment!r}"
    for fragment in (
        "`pending_findings` lists what is still pending",
        "a finding absent from it is not pending",
        "change-request description read",
    ):
        assert fragment in section, f"closeout/{forge} missing {fragment!r}"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_uses_closeout_context_for_findings(forge: str) -> None:
    """#1102: Alice's report and CLOSE-OUT assignment use the hub's closeout context."""

    wrap_up = served_guide("orchestrator", forge, "WRAP-UP")
    report = wrap_up.split(
        "Workers' one final report is labelled `collected_before_closeout`",
        1,
    )[1].split("Ordinary runs require no roadmap decision", 1)[0]
    for fragment in (
        "Before listing a finding as outstanding or resolved in your report's `outstanding_items`",
        *_FINDING_STATE_AND_DESCRIPTION_FRAGMENTS[1:],
        "change-request description read",
    ):
        assert fragment in report, f"orchestrator/{forge} report paragraph missing {fragment!r}"

    assignment = wrap_up.split("Ordinary runs require no roadmap decision", 1)[1].split(
        "Only when the run used a counter", 1
    )[0]
    for fragment in (
        "State the findings summary in the CLOSE-OUT assignment from the closeout context, "
        "not from memory",
        "appends the closeout context to the assignment instructions",
        "refer to the attached context as the findings summary instead of asserting your own "
        "pending or resolved summary",
        "If you name a finding, derive its state from the typed results",
        "reviewer `nonblocking_findings` minus later implementer `resolved_finding_ids`",
        "compare the returned context and correct any mismatch",
        "A worker retrospective's `outstanding_items` is not finding state",
        "do not restate it as the context",
    ):
        assert fragment in assignment, (
            f"orchestrator/{forge} CLOSE-OUT paragraph missing {fragment!r}"
        )


@pytest.mark.parametrize(
    ("appendix", "command", "field"),
    [
        ("github.md", "gh pr view <number> --json state,mergedAt,statusCheckRollup,body", None),
        (
            "gitlab.md",
            "glab api projects/<group%2Fproject>/merge_requests/<iid> --hostname <host>",
            ".description",
        ),
        ("orchestrator-github.md", "gh pr view <pr_url> --json body", None),
        (
            "orchestrator-gitlab.md",
            "glab api --hostname <host> projects/<group%2Fproject>/merge_requests/<iid>",
            ".description",
        ),
    ],
)
def test_forge_appendices_name_the_description_read(
    appendix: str, command: str, field: str | None
) -> None:
    """#1102: each appendix says how a report re-reads a stale PR/MR description."""

    raw = _normalized_guide_file(CHECKED_IN_GUIDES / "forge" / appendix)
    if appendix in ("github.md", "gitlab.md"):
        slice_start = "Read a change request's current state"
        assert slice_start in raw, f"{appendix} missing {slice_start!r}"
        description = raw.split(slice_start, 1)[1].split("The same", 1)[0]
        assert "restates its description" in description
        read_time = "give the time of the read"
    elif appendix == "orchestrator-github.md":
        report = raw.split(
            "Before a report states whether the change request is open or merged", 1
        )[1].split("When the final merge gate invariant holds", 1)[0]
        slice_start = "Before a report restates the change request's description"
        assert slice_start in report, f"{appendix} missing {slice_start!r}"
        description = report.split(slice_start, 1)[1]
        assert "re-read it with" in description
        read_time = "give the time of the read"
    else:
        report = raw.split(
            "Before a report states whether the change request is open or merged", 1
        )[1]
        slice_start = "Before a report restates the change request's description"
        assert slice_start in report, f"{appendix} missing {slice_start!r}"
        description = report.split(slice_start, 1)[1]
        assert "re-read `.description`" in description
        read_time = "give the time of the read"
    assert command in description, f"{appendix} description read missing {command!r}"
    assert read_time in description, f"{appendix} description read missing {read_time!r}"
    if field is not None:
        assert field in description, f"{appendix} description read missing {field!r}"


_BRANCH_THREE_OUTCOME_FRAGMENTS = (
    "exactly one of three outcomes: present, absent only on confirmed absence, "
    "or unverified when the lookup fails",
    "a failed lookup is unverified, never absent or deleted",
    "Do not discard stderr when relying on an exit code",
)

_BRANCH_READ_COMMANDS = {
    "github": "gh api repos/<owner>/<repo>/git/matching-refs/heads/<branch> --method GET",
    "gitlab": (
        "glab api --hostname <host> projects/<group%2Fproject>/repository/branches/"
        "<branch with / encoded as %2F> --method GET"
    ),
}


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_closeout_guide_states_the_branch_three_way_rule(forge: str) -> None:
    """#1093: the closeout forge-state paragraph carries #945's three outcomes."""

    guide = served_guide("closeout", forge)
    section = guide.split("Do not silently mark unfinished work done", 1)[1].split(
        "Submit a `CloseoutResult`", 1
    )[0]
    for fragment in _BRANCH_THREE_OUTCOME_FRAGMENTS:
        assert fragment in section, f"closeout/{forge} missing {fragment!r}"
    assert _BRANCH_READ_COMMANDS[forge] in guide, f"closeout/{forge} missing its branch read"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_worker_closeout_paragraph_states_the_branch_three_way_rule(forge: str) -> None:
    """#1093: the worker retrospective paragraph carries the same three outcomes."""

    guide = served_guide("worker", forge)
    section = guide.split(
        "A `{closeout_requested: true, run_id, deadline, instructions, "
        "closeout_context}` response is",
        1,
    )[1].split("3. When assigned", 1)[0]
    for fragment in _BRANCH_THREE_OUTCOME_FRAGMENTS:
        assert fragment in section, f"worker/{forge} closeout paragraph missing {fragment!r}"
    assert _BRANCH_READ_COMMANDS[forge] in guide, f"worker/{forge} missing its branch read"


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_branch_steps_state_the_three_way_rule(forge: str) -> None:
    """#1093: Alice's MERGE cleanup step and WRAP-UP report paragraph carry the rule."""

    merge = served_guide("orchestrator", forge, "MERGE")
    wrap_up = served_guide("orchestrator", forge, "WRAP-UP")
    report = wrap_up.split(
        "Workers' one final report is labelled `collected_before_closeout`",
        1,
    )[1].split("Ordinary runs require no roadmap decision", 1)[0]
    for fragment in _BRANCH_THREE_OUTCOME_FRAGMENTS:
        assert fragment in merge, f"orchestrator/{forge} MERGE missing {fragment!r}"
        assert fragment in report, f"orchestrator/{forge} report paragraph missing {fragment!r}"
    assert _BRANCH_READ_COMMANDS[forge] in served_guide("orchestrator", forge)


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_worker_and_reviewer_branch_checks_keep_stderr(forge: str) -> None:
    """#1093: the sandbox branch-check copies also refuse an exit-code-only reading."""

    fragment = (
        "Do not discard stderr when relying on an exit code: a failed lookup is "
        "unverified, never absent or deleted"
    )
    worker = served_guide("worker", forge, "Workspace boundaries and git hygiene")
    assert fragment in worker, f"worker/{forge} branch check missing {fragment!r}"
    reviewer = served_guide("reviewer", forge, "Review")
    assert fragment in reviewer, f"reviewer/{forge} branch check missing {fragment!r}"


@pytest.mark.parametrize(
    ("appendix", "forge"),
    [
        ("github.md", "github"),
        ("gitlab.md", "gitlab"),
        ("orchestrator-github.md", "github"),
        ("orchestrator-gitlab.md", "gitlab"),
    ],
)
def test_forge_appendices_state_the_branch_three_way_rule(appendix: str, forge: str) -> None:
    """#1093: each appendix copy recommends its branch read and states the three outcomes.

    Each copy is pinned in its own slice (#888) so mutating one copy on its
    own fails, even when another copy of the rule still satisfies the file.
    """

    raw = _normalized_guide_file(CHECKED_IN_GUIDES / "forge" / appendix)
    command = _BRANCH_READ_COMMANDS[forge]

    def between(start: str, end: str) -> str:
        return raw.split(start, 1)[1].split(end, 1)[0]

    def assert_rule(slice_name: str, text: str) -> None:
        assert command in text, f"{appendix} {slice_name} missing its branch read"
        for fragment in _BRANCH_THREE_OUTCOME_FRAGMENTS:
            assert fragment in text, f"{appendix} {slice_name} missing {fragment!r}"
        assert "known-good" in text, f"{appendix} {slice_name} missing the known-good read"
        assert "same-credentials" in text, (
            f"{appendix} {slice_name} missing the access-confirmed read"
        )

    if appendix in ("github.md", "gitlab.md"):
        assert_rule(
            "branch read", between("Check whether a remote branch exists", "Follow-up issues")
        )
    elif appendix == "orchestrator-github.md":
        report = between("claim her report makes:", "When the final merge gate invariant holds")
        assert command in report, "orchestrator-github.md report paragraph missing its branch read"
        assert "reported unverified, not as fact" in report
        assert_rule("deletion verify", between("Verify the exact ref", "Log the reviewed SHA"))
    else:
        assert_rule(
            "deletion verify",
            between(
                "asks GitLab to delete the source branch on merge", "After the merged read-back"
            ),
        )
        # The report paragraph carries the command, the stderr clause and the
        # three outcomes; the access-confirmed wording lives in its deletion
        # slice above and in the worker appendix.
        report = raw.split("same live-verification rule covers every other forge-state", 1)[1]
        assert command in report, "orchestrator-gitlab.md report paragraph missing its branch read"
        assert "do not discard stderr when relying on an exit code" in report
        for fragment in _BRANCH_THREE_OUTCOME_FRAGMENTS[:2]:
            assert fragment in report, (
                f"orchestrator-gitlab.md report paragraph missing {fragment!r}"
            )


def test_github_default_branch_fetch_names_the_commit_sha_read() -> None:
    """#1093 r1-1: `.commit.sha` pairs with the branches read, not matching-refs.

    The matching-refs read returns an array, so a fetch bullet that points
    `.commit.sha` at the read below breaks when that read changes: the
    fetch bullet names its own read.
    """

    raw = _normalized_guide_file(CHECKED_IN_GUIDES / "forge" / "github.md")
    fetch = raw.split("Fetch the default branch inside a sandbox", 1)[1].split(
        "Check whether a remote branch exists", 1
    )[0]
    assert "`.commit.sha`" in fetch
    assert "`gh api repos/<owner>/<repo>/branches/<default-branch>`" in fetch
    assert "matching-refs" not in fetch


def test_gitlab_default_branch_fetch_names_the_commit_id_read() -> None:
    """#1093 r1-1: GitLab's `.commit.id` pairs with its repository-branches read."""

    raw = _normalized_guide_file(CHECKED_IN_GUIDES / "forge" / "gitlab.md")
    fetch = raw.split("Fetch the default branch inside a sandbox", 1)[1].split(
        "Check whether a remote branch exists", 1
    )[0]
    assert "`.commit.id`" in fetch
    branch_read = raw.split("Check whether a remote branch exists", 1)[1].split(
        "Follow-up issues", 1
    )[0]
    assert "projects/<group%2Fproject>/repository/branches/" in branch_read


@pytest.mark.parametrize(
    ("appendix", "command"),
    [
        ("github.md", "gh issue view <number> --json state,url,title"),
        (
            "gitlab.md",
            "glab api --hostname <host> projects/<group%2Fproject>/issues/<iid>",
        ),
    ],
)
def test_forge_appendices_name_the_issue_state_read(appendix: str, command: str) -> None:
    """#1037: each worker appendix names the read that verifies a follow-up issue claim."""

    raw = _normalized_guide_file(CHECKED_IN_GUIDES / "forge" / appendix)
    assert "Read an issue's current state" in raw, f"{appendix} missing the issue-state read"
    assert command in raw, f"{appendix} missing {command!r}"
    assert "follow-up issue has been filed" in raw


@pytest.mark.parametrize(
    ("appendix", "command"),
    [
        ("orchestrator-github.md", "gh issue view <number> --json state,url,title"),
        (
            "orchestrator-gitlab.md",
            "glab api --hostname <host> projects/<group%2Fproject>/issues/<iid>",
        ),
    ],
)
def test_orchestrator_appendices_name_the_issue_state_read(appendix: str, command: str) -> None:
    """#1037: Alice's appendices name the same follow-up issue read for her report."""

    raw = _normalized_guide_file(CHECKED_IN_GUIDES / "forge" / appendix)
    assert command in raw, f"{appendix} missing {command!r}"
    assert "follow-up issue has been filed" in raw


@pytest.mark.parametrize("role", ["orchestrator", "implementer", "reviewer"])
@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_guides_use_generic_live_validation_wording(role: str, forge: str) -> None:
    """#887: served guides name the repository's live-validation issue, never #800."""

    headings = {
        "orchestrator": "REVIEW, ADDRESS, and RE-REVIEW",
        "implementer": "Implement or address",
        "reviewer": "Review",
    }
    guide = served_guide(role, forge)
    text = served_guide(role, forge, headings[role])
    assert "the repository's live-validation issue" in text
    assert "#800" not in guide


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_reviewer_guide_checks_original_intent_before_limiting_behaviour(
    forge: str,
) -> None:
    """#1171: a cap or stop is checked against the behaviour's original intended use."""

    served = bytes(guide_response(CHECKED_IN_GUIDES, "reviewer", forge=forge).body).decode("utf-8")
    review = " ".join(section(served, "Review").split())
    step3 = review.split("3. Review the actual diff", 1)[1].split(
        "4. Run tests for the changed code", 1
    )[0]
    for fragment in (
        "When a change limits, caps, or stops existing behaviour (such as a retry loop)",
        "read the issue or history that introduced that behaviour",
        "ask which intended use looks the same as the failure being stopped",
        "Raise a finding if stopping the failure would also stop that intended use",
    ):
        assert fragment in step3, f"reviewer/{forge} step 3 missing {fragment!r}"
    # Beside the new-branch / inverse-operation rule, not elsewhere in step 3.
    assert (
        step3.index("one exercised while the other stays configured")
        < step3.index("limits, caps, or stops existing behaviour")
        < step3.index("name other issues the step takes or covers")
    )


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_implementer_guide_checks_original_intent_before_limiting_behaviour(
    forge: str,
) -> None:
    """#1171: before limiting behaviour, read why it exists and test its intended case."""

    served = bytes(guide_response(CHECKED_IN_GUIDES, "implementer", forge=forge).body).decode(
        "utf-8"
    )
    implement = " ".join(section(served, "Implement or address").split())
    step4 = implement.split("4. Make the smallest change that satisfies the issue", 1)[1].split(
        "5. During iteration", 1
    )[0]
    for fragment in (
        "Before limiting or stopping existing behaviour, read why it exists",
        "the issue or history that introduced it",
        "test its original intended case alongside the new failure case",
    ):
        assert fragment in step4, f"implementer/{forge} step 4 missing {fragment!r}"
    assert step4.index("Commit coherent increments as you go") < step4.index(
        "Before limiting or stopping existing behaviour"
    )


@pytest.mark.parametrize("forge", ["github", "gitlab"])
def test_served_orchestrator_guide_pins_closeout_final_ack_and_general_rule(
    forge: str,
) -> None:
    """#1107: point-of-use worker closeout final-ack rule and phase-independent ack rule."""

    wrap_up = served_guide("orchestrator", forge, "WRAP-UP")
    closeout_handling = wrap_up.split(
        "The worker returns `CloseoutResult`; inspect failed or blocked outcomes and route "
        "correction.",
        1,
    )[1].split("Retrospective reports are observations and do not replace this task.", 1)[0]
    for fragment in (
        "the worker's closeout `task_completed` is normally the final work event of the run",
        "no further event can arrive once no correction, task, question, or open collection "
        "remains",
        "After any reservation check below, proceed directly to your own "
        "`submit_closeout_report(run_id, report)` and then "
        '`set_workflow_status(status="done", run_id=...)`',
        "If you acknowledge that closeout `task_completed` delivery, pass `timeout_s=0` "
        "(`wait_for_event(ack=<delivery_id>, timeout_s=0)`)",
        "never call an ack-only `wait_for_event(ack=<delivery_id>)` with no timeout",
    ):
        assert fragment in closeout_handling, (
            f"orchestrator/{forge} closeout-handling point missing {fragment!r}"
        )

    durable = served_guide("orchestrator", forge, "Durable event loop")
    for fragment in (
        "Independent of phase, any `wait_for_event` whose only purpose is to acknowledge a "
        "delivery must pass `timeout_s=0` (`wait_for_event(ack=<delivery_id>, timeout_s=0)`)",
        "an ack-only wait with no timeout is a known failure mode that holds for the full "
        "default wait when nothing can arrive",
    ):
        assert fragment in durable, f"orchestrator/{forge} Durable event loop missing {fragment!r}"
