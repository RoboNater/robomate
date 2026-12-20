"""M2 Step 7a (#244): worktrees created at join, reused per (hub, agent).

The hub runs `git worktree add --detach <root>/<hub>/<agent>/ origin/<default>`
at join, writes the agent binding into the worktree's own git directory, and
locks the worktree with the hub's reason. A second join reuses it. The
orchestrator gets one the same way. An explicit `HUB_WORKSPACE` creates no
worktree and keeps its full-clone check; an explicit workspace with no matching
identity is refused, while the bridge-cwd fallback stays lenient (r2-2).
"""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from agent_hub import create_app
from agent_hub.database import SCHEMA_VERSION, database, initialize_database
from agent_hub.store import DEFAULT_GOAL, TAKEOVER_REFUSED_REMEDY, HubStore
from agent_hub.worktrees import (
    WorktreeError,
    WorktreeManager,
    worktree_lock_reason,
)
from agent_hub_common import (
    SCHEMA_VERSION as WIRE_SCHEMA_VERSION,
)
from agent_hub_common import (
    AgentProfile,
    AgentStatus,
    HubSettings,
    MetaKeys,
    TaskState,
)
from agent_hub_common.discovery import (
    checkout_git_dir,
    plan_hub_placement,
    read_binding,
    resolve_repository,
)
from agent_hub_common.workspace import create_clone, read_identity
from conftest import BASE_URL, CALLER_HEADERS, TOKEN, message, rpc


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def make_repo(tmp_path: Path, name: str = "repo") -> Path:
    """A git repo with a commit and an origin/<default> ref for worktree adds."""

    root = tmp_path / name
    root.mkdir(parents=True)
    _git(root, "init", "-b", "main")
    _git(root, "remote", "add", "origin", "git@github.com:example/repo.git")
    _git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    _git(
        root,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "start",
    )
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    return root


def make_manager(
    root: Path, tmp_path: Path, hub: str = "repo", agent: str = "bob"
) -> tuple[WorktreeManager, Path, Path]:
    repo = resolve_repository(root)
    from agent_hub_common.config_layers import load_config_layers
    from agent_hub_common.discovery import claim_worktree_root

    layered = load_config_layers(git_common_dir=repo.git_common_dir)
    assert layered.worktree_root is not None
    claim_worktree_root(layered.worktree_root, repo.git_common_dir)
    state, token = (
        layered.worktree_root / hub / "state",
        layered.worktree_root / hub / "token" / "token",
    )
    state.mkdir(parents=True, exist_ok=True)
    token.parent.mkdir(parents=True, exist_ok=True)
    manager = WorktreeManager(
        hub_id=f"hub-{hub}",
        hub_name=hub,
        checkout=repo.root,
        git_common_dir=repo.git_common_dir,
        default_branch=repo.default_branch,
        worktree_root=layered.worktree_root,
        state_dir=state,
        token_file=token,
    )
    return manager, layered.worktree_root, repo.git_common_dir


def test_join_creates_detached_locked_worktree_with_binding_and_reuses(
    tmp_path: Path,
) -> None:
    """Plan Step 7a: create at origin/<default>, lock, bind, reuse per (hub, agent)."""

    root = make_repo(tmp_path)
    manager, worktree_root, common = make_manager(root, tmp_path)
    path, workspace_id = manager.ensure("bob")
    assert path == worktree_root / "repo" / "bob"
    assert path.is_dir()
    assert len(workspace_id) == 64 and all(c in "0123456789abcdef" for c in workspace_id)
    # Detached at origin/main, locked with the hub's reason.
    listing = subprocess.run(
        ["git", f"--git-dir={common}", "worktree", "list", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    # `git worktree list --porcelain` prints forward slashes even on Windows,
    # while `str(Path)` uses backslashes there.
    assert f"worktree {path.as_posix()}" in listing
    assert "detached" in listing
    assert worktree_lock_reason("repo") in listing
    # Agent binding in the worktree's own git directory, with the workspace id.
    binding = read_binding(checkout_git_dir(path))
    assert binding is not None
    assert binding.role == "agent" and binding.agent == "bob"
    assert binding.hub_id == "hub-repo" and binding.workspace_id == workspace_id
    # A second join reuses the same worktree and identity.
    again_path, again_id = manager.ensure("bob")
    assert (again_path, again_id) == (path, workspace_id)


def test_up_in_agent_worktree_is_refused_naming_the_hub(tmp_path: Path) -> None:
    """Spec §4: `up` runs in the owning checkout, never in an agent's worktree."""

    root = make_repo(tmp_path)
    manager, _, _ = make_manager(root, tmp_path)
    path, _ = manager.ensure("bob")
    repo = resolve_repository(path)
    with pytest.raises(Exception, match="hub repo.*agent 'bob'|agent.*bob"):
        plan_hub_placement(repo, None)


def test_state_and_token_are_refused_as_agent_names(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    manager, _, _ = make_manager(root, tmp_path)
    for reserved in ("state", "token"):
        with pytest.raises(WorktreeError, match="reserved"):
            manager.ensure(reserved)


def test_two_hubs_of_one_repository_create_worktrees_without_collision(
    tmp_path: Path,
) -> None:
    root = make_repo(tmp_path)
    first, worktree_root, _ = make_manager(root, tmp_path, hub="repo")
    second, _, _ = make_manager(root, tmp_path, hub="other")
    # Same agent name under two hub namespaces: distinct paths, both locked.
    first_path, first_id = first.ensure("bob")
    second_path, second_id = second.ensure("bob")
    assert first_path != second_path
    assert first_path == worktree_root / "repo" / "bob"
    assert second_path == worktree_root / "other" / "bob"
    assert first_id != second_id
    assert first_path.is_dir() and second_path.is_dir()


def _hub_app_with_repo(
    tmp_path: Path, hub: str = "repo"
) -> tuple[Any, HubStore, Path, Path, dict[str, Any]]:
    """An app whose hub knows its repository, so joins create worktrees."""

    root = make_repo(tmp_path / "app" / hub)
    repo = resolve_repository(root)
    from agent_hub_common.config_layers import load_config_layers
    from agent_hub_common.discovery import claim_worktree_root

    layered = load_config_layers(git_common_dir=repo.git_common_dir)
    assert layered.worktree_root is not None
    claim_worktree_root(layered.worktree_root, repo.git_common_dir)
    state = layered.worktree_root / hub / "state"
    state.mkdir(parents=True, exist_ok=True)
    settings = HubSettings(
        host="127.0.0.1",
        port=8420,
        public_url="http://hub.example:8420",
        state_dir=state,
        database_path=state / "hub.db",
        token=TOKEN,
        token_file=layered.worktree_root / hub / "token" / "token",
        guides_dir=tmp_path / "guides",
        default_wait_s=0.2,
        max_wait_s=1.0,
        lost_after_s=60.0,
        sweep_interval_s=3600.0,
    )
    settings.guides_dir.mkdir(parents=True, exist_ok=True)
    (settings.guides_dir / "worker.md").write_text("# Worker\n", encoding="utf-8")
    (settings.guides_dir / "implementer.md").write_text("# Impl\n", encoding="utf-8")
    (settings.guides_dir / "orchestrator.md").write_text("# Orch\n", encoding="utf-8")
    (settings.guides_dir / "forge").mkdir(parents=True, exist_ok=True)
    (settings.guides_dir / "forge" / "github.md").write_text("# GH\n", encoding="utf-8")
    (settings.guides_dir / "forge" / "orchestrator-github.md").write_text(
        "# Orch GH\n", encoding="utf-8"
    )
    hub_info: dict[str, Any] = {
        "hub_id": f"hub-{hub}-{uuid.uuid4().hex[:8]}",
        "name": hub,
        "checkout": str(repo.root),
        "repo_root": str(repo.root),
        "git_common_dir": str(repo.git_common_dir),
        "origin": repo.origin,
        "forge": repo.forge,
        "default_branch": repo.default_branch,
        "url": settings.public_url,
        "port": 8420,
    }
    app = create_app(settings, hub_info=hub_info)
    store: HubStore = app.state.store
    initialize_database(store.path)
    store.start_workflow(DEFAULT_GOAL)
    return app, store, layered.worktree_root, repo.git_common_dir, hub_info


async def _a2a_join(
    app: Any, name: str, role: str, *, explicit: bool = False, path: str | None = None
) -> tuple[dict[str, Any], HubStore]:
    store: HubStore = app.state.store
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        metadata: dict[str, Any] = {
            MetaKeys.AGENT: name,
            MetaKeys.STANDING_ROLE: role,
            MetaKeys.TAKEOVER: False,
            MetaKeys.CAPABILITIES: ["python"],
            MetaKeys.SCHEMA_VERSION: 1,
            MetaKeys.OPERATION_ID: uuid.uuid4().hex,
            MetaKeys.WORKER_INSTANCE_ID: f"{name}-instance",
            MetaKeys.WORKSPACE_EXPLICIT: explicit,
            MetaKeys.WORKSPACE_PATH: path or str(Path.cwd()),
        }
        payload = rpc("message/send", message("READY", metadata=metadata))
        response = await client.post("/a2a", json=payload)
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        return result, store


CODEX_PROFILE: dict[str, Any] = {
    MetaKeys.HARNESS: "codex",
    MetaKeys.HARNESS_VERSION: "6.1.0",
    MetaKeys.HARNESS_SOURCE: "env",
    MetaKeys.PROVIDER: "openai",
    MetaKeys.MODEL: "gpt-6.1-sol",
    MetaKeys.MODEL_SOURCE: "env",
}

OPENCODE_PROFILE: dict[str, Any] = {
    MetaKeys.HARNESS: "opencode",
    MetaKeys.HARNESS_VERSION: "1.19.3",
    MetaKeys.HARNESS_SOURCE: "env",
    MetaKeys.PROVIDER: "deepseek",
    MetaKeys.MODEL: "opencode-go/deepseek-v4.1-flash",
    MetaKeys.MODEL_SOURCE: "env",
}


async def _send_join(
    app: Any,
    *,
    instance: str,
    takeover: bool = False,
    path: str | None = None,
    explicit: bool = False,
    profile: dict[str, Any] | None = None,
    workspace_id: str | None = None,
) -> httpx.Response:
    metadata: dict[str, Any] = {
        MetaKeys.AGENT: "bob",
        MetaKeys.STANDING_ROLE: "implementer",
        MetaKeys.TAKEOVER: takeover,
        MetaKeys.CAPABILITIES: ["python"],
        MetaKeys.SCHEMA_VERSION: 1,
        MetaKeys.OPERATION_ID: uuid.uuid4().hex,
        MetaKeys.WORKER_INSTANCE_ID: instance,
        MetaKeys.WORKSPACE_EXPLICIT: explicit,
        MetaKeys.WORKSPACE_PATH: path if path is not None else str(Path.cwd()),
        **(profile or {}),
    }
    if workspace_id is not None:
        metadata[MetaKeys.WORKSPACE_ID] = workspace_id
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        return await client.post(
            "/a2a", json=rpc("message/send", message("READY", metadata=metadata))
        )


async def test_worker_join_creates_worktree_and_records_path_and_kind(
    tmp_path: Path,
) -> None:
    app, store, worktree_root, _, hub_info = _hub_app_with_repo(tmp_path)
    result, _ = await _a2a_join(app, "bob", "implementer")
    meta = result.get("metadata") or {}
    workspace_path = meta.get(MetaKeys.WORKSPACE_PATH)
    workspace_kind = meta.get(MetaKeys.WORKSPACE_KIND)
    workspace_id = meta.get(MetaKeys.WORKSPACE_ID)
    assert workspace_kind == "worktree"
    assert workspace_path == str(worktree_root / hub_info["name"] / "bob")
    assert isinstance(workspace_id, str) and len(workspace_id) == 64
    assert Path(str(workspace_path)).is_dir()
    agent = store.agent_by_name("bob")
    assert agent is not None
    assert (agent.workspace_path, agent.workspace_kind) == (workspace_path, "worktree")
    assert agent.workspace_id == workspace_id
    # The porcelain listing shows the worktree locked with the hub's reason.
    common = hub_info["git_common_dir"]
    listing = subprocess.run(
        ["git", f"--git-dir={common}", "worktree", "list", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    # `git worktree list --porcelain` prints forward slashes even on Windows.
    assert f"worktree {Path(str(workspace_path)).as_posix()}" in listing
    assert worktree_lock_reason(hub_info["name"]) in listing


async def test_second_join_reuses_the_worktree(tmp_path: Path) -> None:
    app, store, worktree_root, _, hub_info = _hub_app_with_repo(tmp_path)
    first, _ = await _a2a_join(app, "bob", "implementer")
    first_meta = first.get("metadata") or {}
    # A live name without takeover is refused; with takeover it reattaches.

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        metadata: dict[str, Any] = {
            MetaKeys.AGENT: "bob",
            MetaKeys.STANDING_ROLE: "implementer",
            MetaKeys.TAKEOVER: True,
            MetaKeys.CAPABILITIES: ["python"],
            MetaKeys.SCHEMA_VERSION: 1,
            MetaKeys.OPERATION_ID: uuid.uuid4().hex,
            MetaKeys.WORKER_INSTANCE_ID: "bob-second",
            MetaKeys.WORKSPACE_EXPLICIT: False,
            MetaKeys.WORKSPACE_PATH: str(first_meta.get(MetaKeys.WORKSPACE_PATH)),
        }
        payload = rpc("message/send", message("READY", metadata=metadata))
        response = await client.post("/a2a", json=payload)
        assert response.status_code == 200, response.text
        second_meta = response.json()["result"].get("metadata") or {}
    assert second_meta.get(MetaKeys.WORKSPACE_PATH) == first_meta.get(MetaKeys.WORKSPACE_PATH)
    assert second_meta.get(MetaKeys.WORKSPACE_ID) == first_meta.get(MetaKeys.WORKSPACE_ID)


async def test_foreign_takeover_is_refused_and_leaves_held_row_unchanged(
    tmp_path: Path,
) -> None:
    """A takeover from a different cwd and launcher profile is refused (#510)."""

    app, store, _, _, _ = _hub_app_with_repo(tmp_path)
    first = await _send_join(app, instance="bob-codex", profile=CODEX_PROFILE)
    assert first.status_code == 200, first.text
    task = store.assign_task("bob", "implementer", "IMPLEMENT for #510", "Implement the gate")
    before = store.agent_by_name("bob")
    assert before is not None

    refused = await _send_join(
        app,
        instance="bob-opencode",
        takeover=True,
        path=str(tmp_path / "prep-checkout"),
        profile=OPENCODE_PROFILE,
    )
    assert refused.status_code == 409, refused.text
    text = refused.json()["error"]["message"]
    assert text.startswith("takeover refused:")
    assert text.endswith(TAKEOVER_REFUSED_REMEDY)
    for field in ("workspace", "harness", "provider", "model"):
        assert f"{field}:" in text
    assert "codex" in text and "opencode" in text

    assert store.agent_by_name("bob") == before
    held_task = store.get_task(task.id)
    assert held_task is not None
    assert held_task.state is TaskState.SUBMITTED


async def test_matching_claimant_still_supersedes_and_reattaches(tmp_path: Path) -> None:
    """A bridge in the worktree with the same profile keeps today's resume path."""

    app, store, _, _, _ = _hub_app_with_repo(tmp_path)
    first = await _send_join(app, instance="bob-codex", profile=CODEX_PROFILE)
    assert first.status_code == 200, first.text
    first_meta = first.json()["result"]["metadata"]
    task = store.assign_task("bob", "implementer", "IMPLEMENT for #510", "Implement the gate")
    worktree = str(first_meta[MetaKeys.WORKSPACE_PATH])

    second = await _send_join(
        app,
        instance="bob-codex-2",
        takeover=True,
        path=str(Path(worktree) / "subdir"),
        profile=CODEX_PROFILE,
    )
    assert second.status_code == 200, second.text
    second_meta = second.json()["result"]["metadata"]
    reattached = second_meta.get(MetaKeys.REATTACHED_TASK) or {}
    assert reattached.get("task_id") == task.id
    agent = store.agent_by_name("bob")
    assert agent is not None
    assert agent.worker_instance_id == "bob-codex-2"
    assert agent.current_task_id == task.id


async def test_takeover_from_outside_the_worktree_names_only_the_workspace(
    tmp_path: Path,
) -> None:
    app, store, _, _, _ = _hub_app_with_repo(tmp_path)
    first = await _send_join(app, instance="bob-codex", profile=CODEX_PROFILE)
    assert first.status_code == 200, first.text
    store.assign_task("bob", "implementer", "IMPLEMENT for #510", "Implement the gate")

    refused = await _send_join(
        app,
        instance="bob-codex-2",
        takeover=True,
        path=str(tmp_path / "elsewhere"),
        profile=CODEX_PROFILE,
    )
    assert refused.status_code == 409, refused.text
    text = refused.json()["error"]["message"]
    assert "workspace:" in text
    for field in ("harness:", "provider:", "model:"):
        assert field not in text


async def test_join_after_detach_is_gated_on_the_claimant(tmp_path: Path) -> None:
    """An open task survives detach, so a foreign non-takeover join is refused."""

    app, store, _, _, _ = _hub_app_with_repo(tmp_path)
    first = await _send_join(app, instance="bob-codex", profile=CODEX_PROFILE)
    assert first.status_code == 200, first.text
    first_meta = first.json()["result"]["metadata"]
    task = store.assign_task("bob", "implementer", "IMPLEMENT for #510", "Implement the gate")
    assert store.detach("bob", "bob-codex") is True

    foreign = await _send_join(
        app,
        instance="bob-foreign",
        takeover=False,
        path=str(tmp_path / "elsewhere"),
        profile=OPENCODE_PROFILE,
    )
    assert foreign.status_code == 409, foreign.text
    assert foreign.json()["error"]["message"].startswith("takeover refused:")

    returning = await _send_join(
        app,
        instance="bob-returning",
        takeover=False,
        path=str(first_meta[MetaKeys.WORKSPACE_PATH]),
        profile=CODEX_PROFILE,
    )
    assert returning.status_code == 200, returning.text
    agent = store.agent_by_name("bob")
    assert agent is not None
    assert agent.worker_instance_id == "bob-returning"
    assert agent.current_task_id == task.id


async def test_released_agent_accepts_a_different_harness(tmp_path: Path) -> None:
    """The operator path: release_agent, then a fresh join with another harness."""

    app, store, _, _, _ = _hub_app_with_repo(tmp_path)
    first = await _send_join(app, instance="bob-codex", profile=CODEX_PROFILE)
    assert first.status_code == 200, first.text
    worktree = first.json()["result"]["metadata"][MetaKeys.WORKSPACE_PATH]
    store.assign_task("bob", "implementer", "IMPLEMENT for #520", "Fix release")
    store.release_agent("bob")

    joined = await _send_join(
        app,
        instance="bob-opencode",
        takeover=False,
        path=worktree,
        profile=OPENCODE_PROFILE,
    )
    assert joined.status_code == 200, joined.text
    agent = store.agent_by_name("bob")
    assert agent is not None
    assert agent.harness == "opencode"
    assert agent.status is AgentStatus.IDLE
    assert agent.current_task_id is None


async def test_orchestrator_join_creates_its_own_worktree(tmp_path: Path) -> None:
    app, store, worktree_root, _, hub_info = _hub_app_with_repo(tmp_path)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={
                "Authorization": f"Bearer {TOKEN}",
                **CALLER_HEADERS,
            },
        ) as client,
    ):
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "join",
            "params": {
                "name": "alice",
                "role": "orchestrator",
                "takeover": False,
                "profile": {},
                "workspace_path": str(Path.cwd()),
                "workspace_explicit": False,
            },
        }
        response = await client.post("/rpc", json=payload)
        assert response.status_code == 200, response.text
        result = response.json()["result"]
    assert result["workspace_kind"] == "worktree"
    assert result["workspace_path"] == str(worktree_root / hub_info["name"] / "alice")
    assert isinstance(result["workspace_id"], str) and len(result["workspace_id"]) == 64
    agent = store.agent_by_name("alice")
    assert agent is not None
    assert agent.standing_role.value == "orchestrator"
    assert (agent.workspace_path, agent.workspace_kind) == (
        result["workspace_path"],
        "worktree",
    )


async def test_explicit_workspace_creates_no_worktree_and_keeps_clone(
    tmp_path: Path,
) -> None:
    """An explicit HUB_WORKSPACE join records a clone and creates no worktree."""

    app, store, worktree_root, _, hub_info = _hub_app_with_repo(tmp_path)
    origin = tmp_path / "origin"
    subprocess.run(["git", "init", "--initial-branch=main", str(origin)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(origin),
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@e.com",
            "commit",
            "--allow-empty",
            "-m",
            "base",
        ],
        check=True,
        capture_output=True,
    )
    destination = tmp_path / "bob-clone"
    create_clone(destination, str(origin), "bob")
    identity = read_identity(destination, "bob")
    # Join with the provisioned identity so the hub records the clone.

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        metadata: dict[str, Any] = {
            MetaKeys.AGENT: "bob2",
            MetaKeys.STANDING_ROLE: "implementer",
            MetaKeys.TAKEOVER: False,
            MetaKeys.CAPABILITIES: ["python"],
            MetaKeys.SCHEMA_VERSION: 1,
            MetaKeys.OPERATION_ID: uuid.uuid4().hex,
            MetaKeys.WORKER_INSTANCE_ID: "bob2-instance",
            MetaKeys.WORKSPACE_ID: identity["workspace_id"],
            MetaKeys.WORKSPACE_EXPLICIT: True,
            MetaKeys.WORKSPACE_PATH: str(destination),
        }
        payload = rpc("message/send", message("READY", metadata=metadata))
        response = await client.post("/a2a", json=payload)
        assert response.status_code == 200, response.text
        meta = response.json()["result"].get("metadata") or {}
    assert meta.get(MetaKeys.WORKSPACE_KIND) == "clone"
    assert meta.get(MetaKeys.WORKSPACE_PATH) == str(destination)
    agent = store.agent_by_name("bob2")
    assert agent is not None
    assert (agent.workspace_path, agent.workspace_kind) == (str(destination), "clone")
    # No worktree was created for the explicit clone.
    assert not (worktree_root / hub_info["name"] / "bob2").exists()


async def test_explicit_mismatch_is_refused_while_fallback_stays_lenient(
    tmp_path: Path,
) -> None:
    app, _, _, _, _ = _hub_app_with_repo(tmp_path)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        # Explicit with no identity: refused (r2-2).
        refused = await client.post(
            "/a2a",
            json=rpc(
                "message/send",
                message(
                    "READY",
                    metadata={
                        MetaKeys.AGENT: "bob",
                        MetaKeys.STANDING_ROLE: "implementer",
                        MetaKeys.TAKEOVER: False,
                        MetaKeys.SCHEMA_VERSION: 1,
                        MetaKeys.OPERATION_ID: uuid.uuid4().hex,
                        MetaKeys.WORKER_INSTANCE_ID: "bob-explicit",
                        MetaKeys.WORKSPACE_EXPLICIT: True,
                        MetaKeys.WORKSPACE_PATH: str(tmp_path / "missing"),
                    },
                ),
            ),
        )
        assert refused.status_code == 200, refused.text
        assert "error" in refused.json()
        assert "HUB_WORKSPACE" in refused.json()["error"]["message"]
        # Fallback with no identity: lenient, creates a worktree.
        ok = await client.post(
            "/a2a",
            json=rpc(
                "message/send",
                message(
                    "READY",
                    metadata={
                        MetaKeys.AGENT: "bob",
                        MetaKeys.STANDING_ROLE: "implementer",
                        MetaKeys.TAKEOVER: False,
                        MetaKeys.SCHEMA_VERSION: 1,
                        MetaKeys.OPERATION_ID: uuid.uuid4().hex,
                        MetaKeys.WORKER_INSTANCE_ID: "bob-fallback",
                        MetaKeys.WORKSPACE_EXPLICIT: False,
                        MetaKeys.WORKSPACE_PATH: str(Path.cwd()),
                    },
                ),
            ),
        )
        assert ok.status_code == 200, ok.text
        assert (ok.json()["result"].get("metadata") or {}).get(MetaKeys.WORKSPACE_KIND) == (
            "worktree"
        )


def test_db_records_workspace_path_and_kind_and_rejects_other_kinds(
    tmp_path: Path,
) -> None:
    path = tmp_path / "hub.db"
    initialize_database(path)
    store = HubStore(path)
    store.start_workflow(DEFAULT_GOAL)
    store.register_worker(
        "bob",
        AgentProfile(),
        standing_role="implementer",
        worker_instance_id="i-1",
        workspace_path="/wt/repo/bob",
        workspace_kind="worktree",
    )
    agent = store.agent_by_name("bob")
    assert agent is not None
    assert (agent.workspace_path, agent.workspace_kind) == ("/wt/repo/bob", "worktree")
    with pytest.raises(Exception, match="workspace_kind|CHECK|constraint"):
        store.register_worker(
            "charlie",
            AgentProfile(),
            standing_role="implementer",
            worker_instance_id="i-2",
            workspace_path="/wt/repo/charlie",
            workspace_kind="yurt",
        )


def test_migration_from_v24_leaves_workspace_path_and_kind_null(
    tmp_path: Path,
) -> None:
    import sqlite3

    fixture = Path(__file__).resolve().parent / "fixtures" / "schema_v24.sql"
    path = tmp_path / "v24.db"
    with sqlite3.connect(path) as connection:
        connection.executescript(fixture.read_text(encoding="utf-8"))
        connection.execute(
            "INSERT INTO agent (name, status, context_id, last_seen)"
            " VALUES ('bob', 'idle', 'ctx-bob', '2026-10-22T00:00:00Z')"
        )
    initialize_database(path)
    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        row = connection.execute(
            "SELECT workspace_path, workspace_kind FROM agent WHERE name = 'bob'"
        ).fetchone()
        assert (row["workspace_path"], row["workspace_kind"]) == (None, None)


def test_wire_schema_version_stays_1() -> None:
    assert WIRE_SCHEMA_VERSION == 1
    assert SCHEMA_VERSION == 38


async def test_explicit_join_revalidates_identity_for_join_name(tmp_path: Path) -> None:
    """r1-1: a clone configured for bob cannot authorize a join as charlie."""

    from agent_hub_common.discovery import HubEndpoint
    from worker_mcp.client import WorkerHubClient, WorkerProtocolError
    from worker_mcp.config import WorkerSettings

    app, store, worktree_root, _, hub_info = _hub_app_with_repo(tmp_path)
    origin = tmp_path / "origin-r11"
    subprocess.run(["git", "init", "--initial-branch=main", str(origin)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(origin),
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@e.com",
            "commit",
            "--allow-empty",
            "-m",
            "base",
        ],
        check=True,
        capture_output=True,
    )
    destination = tmp_path / "bob-clone-r11"
    create_clone(destination, str(origin), "bob")
    env = {
        "ROBOMATE_HUB_URL": BASE_URL,
        "ROBOMATE_TOKEN": TOKEN,
        "AGENT_NAME": "bob",
        "HUB_WORKSPACE": str(destination),
    }
    settings = WorkerSettings.from_discovered(
        HubEndpoint(BASE_URL, TOKEN), agent_name="bob", environ=env
    )
    # The configured profile carries bob's clone ID before join runs.
    assert settings.profile.workspace_id is not None
    import httpx

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
        WorkerHubClient(settings, http_client=http) as bridge,
    ):
        with pytest.raises(WorkerProtocolError, match="HUB_WORKSPACE"):
            await bridge.join(name="charlie", role="implementer")
    # No worktree was created for the refused explicit join.
    assert not (worktree_root / hub_info["name"] / "charlie").exists()
    assert store.agent_by_name("charlie") is None


async def test_from_env_settings_join_honors_explicit_workspace(tmp_path: Path) -> None:
    """r1-2: `from_env` workspace (environ=None) still joins as a clone."""

    from worker_mcp.client import WorkerHubClient
    from worker_mcp.config import WorkerSettings

    app, store, worktree_root, _, hub_info = _hub_app_with_repo(tmp_path)
    origin = tmp_path / "origin-r12"
    subprocess.run(["git", "init", "--initial-branch=main", str(origin)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(origin),
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@e.com",
            "commit",
            "--allow-empty",
            "-m",
            "base",
        ],
        check=True,
        capture_output=True,
    )
    destination = tmp_path / "bob-clone-r12"
    create_clone(destination, str(origin), "bob")
    identity = read_identity(destination, "bob")
    settings = WorkerSettings.from_env(
        {
            "HUB_URL": BASE_URL,
            "HUB_TOKEN": TOKEN,
            "AGENT_NAME": "bob",
            "HUB_WORKSPACE": str(destination),
        }
    )
    assert settings.workspace is not None and settings.environ is None
    assert settings.profile.workspace_id == identity["workspace_id"]
    import httpx

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
        WorkerHubClient(settings, http_client=http) as bridge,
    ):
        res = await bridge.join(name="bob", role="implementer")
    assert res["workspace_kind"] == "clone"
    assert res["workspace_path"] == str(destination)
    assert res["workspace_id"] == identity["workspace_id"]
    assert not (worktree_root / hub_info["name"] / "bob").exists()
    agent = store.agent_by_name("bob")
    assert agent is not None
    assert (agent.workspace_path, agent.workspace_kind) == (str(destination), "clone")


# M2 Step 7c (#315): the hub names `robomate/<hub>/<agent>/<label>` in the
# run's first implementer assignment, refuses an existing local or origin ref,
# reuses it for later tasks, records it on the workflow, and namespaces two
# hubs of one repository without collision.


def test_invalid_branch_label_explains_how_to_correct_the_statement() -> None:
    from agent_hub.branches import BranchError, branch_name

    with pytest.raises(BranchError, match="correct the issue reference or slug") as error:
        branch_name("hub", "bob", "private detail " * 1500)
    assert "1 to 40" in str(error.value) and "private detail" not in str(error.value)


def test_branch_ref_lookup_failure_routes_recovery_to_the_operator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_hub.branches import BranchError, ensure_branch_available

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("private git error")

    monkeypatch.setattr("agent_hub.branches.subprocess.run", fail)
    with pytest.raises(BranchError, match="ask the operator to check Git in the hub checkout"):
        ensure_branch_available(tmp_path, "robomate/hub/bob/7")


def test_branch_label_derivation_prefers_issue_number_and_slugifies() -> None:
    from agent_hub.branches import derive_branch_label

    assert derive_branch_label("Address issue `RoboNater/robomate#315`, merge it.") == "315"
    assert derive_branch_label("Fix login") == "fix-login"
    assert derive_branch_label("  ") != ""
    # Reserved words (hub/agent name rules) fall back to a SHA prefix, so the
    # hub never names a branch it would then refuse (r1-2).
    for reserved in ("Token", "con", "State"):
        label = derive_branch_label(reserved)
        assert label not in ("token", "con", "state")
        assert len(label) == 8


def _branch_store(
    tmp_path: Path, hub: str = "myhub", goal: str = "Address issue `o/r#42`"
) -> tuple[HubStore, Path]:
    repo = make_repo(tmp_path / f"branch-{hub}")
    _, _, common = make_manager(repo, tmp_path, hub=hub)
    path = tmp_path / f"{hub}.db"
    initialize_database(path)
    store = HubStore(path, hub_name=hub, git_common_dir=common)
    store.start_workflow(goal)
    store.register_worker(
        "bob", AgentProfile(), standing_role="implementer", worker_instance_id="i-bob"
    )
    store.register_worker(
        "bob2", AgentProfile(), standing_role="implementer", worker_instance_id="i-bob2"
    )
    return store, common


def test_first_implementer_assignment_names_branch_and_reuses(tmp_path: Path) -> None:
    store, _ = _branch_store(tmp_path, hub="myhub", goal="Address issue `o/r#42`, merge it.")
    first = store.assign_task("bob", "implementer", "Build", "build it")
    assert first.branch == "robomate/myhub/bob/42"
    assert first.run_id is not None
    state = store.get_state()
    assert state["workflow"]["branch"] == "robomate/myhub/bob/42"
    # Later tasks of the same run reuse the same branch, even for another agent.
    second = store.assign_task("bob2", "implementer", "Build more", "more")
    assert second.branch == first.branch
    assert store.get_state()["workflow"]["branch"] == first.branch


def test_reserved_word_statement_still_names_a_branch(tmp_path: Path) -> None:
    """r1-2: a reserved-word slug falls back instead of failing every assignment."""

    store, _ = _branch_store(tmp_path, hub="myhub", goal="Token")
    task = store.assign_task("bob", "implementer", "Build", "build it")
    assert task.branch is not None
    assert task.branch.startswith("robomate/myhub/bob/")
    assert task.branch.split("/")[-1] not in ("token", "con", "state")


def test_existing_local_ref_is_refused(tmp_path: Path) -> None:
    from agent_hub.store import ConflictError

    store, common = _branch_store(tmp_path, hub="myhub", goal="Address issue `o/r#43`")
    # Create the local branch ref the hub would name.
    subprocess.run(
        ["git", f"--git-dir={common}", "branch", "robomate/myhub/bob/43"],
        check=True,
        capture_output=True,
        cwd=common.parent if common.name == ".git" else Path.cwd(),
    )
    with pytest.raises(ConflictError, match="ask the operator to resolve the collision"):
        store.assign_task("bob", "implementer", "Build", "build it")


def test_existing_origin_ref_is_refused(tmp_path: Path) -> None:
    from agent_hub.store import ConflictError

    store, common = _branch_store(tmp_path, hub="myhub", goal="Address issue `o/r#44`")
    cwd = common.parent if common.name == ".git" else Path.cwd()
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True, cwd=cwd
    ).stdout.strip()
    subprocess.run(
        [
            "git",
            f"--git-dir={common}",
            "update-ref",
            "refs/remotes/origin/robomate/myhub/bob/44",
            head,
        ],
        check=True,
        capture_output=True,
        cwd=cwd,
    )
    with pytest.raises(ConflictError, match="ask the operator to resolve the collision"):
        store.assign_task("bob", "implementer", "Build", "build it")


def test_two_hubs_name_branches_without_collision(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "two-hubs")
    _, _, common = make_manager(repo, tmp_path, hub="repo")
    first_path = tmp_path / "first.db"
    second_path = tmp_path / "second.db"
    for p in (first_path, second_path):
        initialize_database(p)
    first = HubStore(first_path, hub_name="repo", git_common_dir=common)
    second = HubStore(second_path, hub_name="other", git_common_dir=common)
    for s in (first, second):
        s.start_workflow("Address issue `o/r#45`, merge it.")
        s.register_worker(
            "bob", AgentProfile(), standing_role="implementer", worker_instance_id="i-b"
        )
    first_task = first.assign_task("bob", "implementer", "Build", "build")
    second_task = second.assign_task("bob", "implementer", "Build", "build")
    assert first_task.branch == "robomate/repo/bob/45"
    assert second_task.branch == "robomate/other/bob/45"
    assert first_task.branch != second_task.branch


def test_migration_from_v25_leaves_branch_null(tmp_path: Path) -> None:
    import sqlite3

    fixture = Path(__file__).resolve().parent / "fixtures" / "schema_v25.sql"
    path = tmp_path / "v25.db"
    with sqlite3.connect(path) as connection:
        connection.executescript(fixture.read_text(encoding="utf-8"))
        connection.execute(
            "INSERT INTO workflow (id, run_id, goal, status, created)"
            " VALUES ('wf', '20261022_deadbeef', 'Goal', 'active', '2026-10-22T00:00:00Z')"
        )
    initialize_database(path)
    with database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        row = connection.execute("SELECT branch FROM workflow WHERE id = 'wf'").fetchone()
        assert row["branch"] is None


@pytest.mark.parametrize("terminal", [False, True])
async def test_operator_replaces_worker_in_own_worktree(tmp_path: Path, terminal: bool) -> None:
    from agent_hub.rpc import OPERATOR_HEADER, OPERATOR_REQUIRED
    from agent_hub.store import ConflictError

    app, store, _, _, _ = _hub_app_with_repo(tmp_path)
    first = await _send_join(app, instance="old", profile=CODEX_PROFILE)
    path = first.json()["result"]["metadata"][MetaKeys.WORKSPACE_PATH]
    task = store.assign_task("bob", "implementer", "Implement", "Keep this", pr_head_sha="a" * 40)
    if terminal:
        store.set_task_state(task.id, TaskState.FAILED, "partial progress")
    before = store.agent_by_name("bob")
    profile = OPENCODE_PROFILE if terminal else CODEX_PROFILE | {MetaKeys.MODEL: "new"}
    params = {"agent": "bob", "model": profile[MetaKeys.MODEL]}
    if terminal:
        params["harness"] = "opencode"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        app.state.rpc.operator_token = "operator-secret"
        payload = rpc("hub.replace_agent", params)
        for headers in ({}, CALLER_HEADERS, {OPERATOR_HEADER: TOKEN}):
            refused = await client.post("/rpc", json=payload, headers=headers)
            assert refused.json().get("error", {}).get("code") == OPERATOR_REQUIRED
            assert store.agent_by_name("bob") == before
        response = await client.post(
            "/rpc", json=payload, headers={OPERATOR_HEADER: "operator-secret"}
        )
        assert "result" in response.json(), response.text
        new_id = response.json()["result"]["new_task_id"]
    assert (new_id != task.id) == terminal
    assert not store.heartbeat("bob", "old", new_id)
    held = store.agent_by_name("bob")
    assert held and held.current_task_id == new_id and not held.worker_instance_id
    while (event := store.lease_next_event()) is not None:
        if event.kind == "agent_replaced":
            break
        store.ack_event(event.delivery_id)
    assert event and event.workflow_id == task.workflow_id
    assert event.payload["old_task_id"] == task.id and event.payload["new_task_id"] == new_id
    assert event.payload["old_profile"]["model"] == CODEX_PROFILE[MetaKeys.MODEL]
    assert event.payload["new_profile"]["model"] == profile[MetaKeys.MODEL]
    with pytest.raises(ConflictError, match="control event"):
        store.assign_task("bob", "implementer", "Duplicate", "No", source_event_id=event.id)
    if terminal:
        # A correction while fenced must not revive the old instance.
        store.replace_agent("bob", params["model"], params["harness"])
        held = store.agent_by_name("bob")
        assert held and held.current_task_id == new_id
    else:
        (store.path.parent / "config.toml").write_text(
            '[agents.bob]\nmodel = "stale-pin"\n', encoding="utf-8"
        )
    stale = await _send_join(app, instance="old", takeover=True, path=path, profile=profile)
    assert stale.status_code == 409
    for cwd, identity in (
        (str(tmp_path), profile),
        (path, CODEX_PROFILE),
        (path, profile | {MetaKeys.MODEL: "third"}),
        (path, profile | {MetaKeys.MODEL_SOURCE: "declared"}),
        (path, profile | {MetaKeys.HARNESS: "other"}),
        (path, profile | {MetaKeys.STANDING_ROLE: "reviewer"}),
    ):
        denied = await _send_join(app, instance="wrong", path=cwd, profile=identity, takeover=True)
        assert denied.status_code == 409 and denied.json()["error"]["message"].startswith(
            "takeover refused:"
        )
        assert store.agent_by_name("bob") == held
    joined = await _send_join(app, instance="new", path=path, profile=profile)
    assert joined.status_code == 200, joined.text
    work = joined.json()["result"]["metadata"][MetaKeys.REATTACHED_TASK]
    assert work["task_id"] == new_id and work["state"] == TaskState.WORKING.value
    assert work["branch"] == task.branch and task.branch
    assert work["pr_head_sha"] == task.pr_head_sha
    assert work["run_id"] == task.run_id and work["statement_sha256"] == task.statement_sha256
    assert work["role"] == task.role and task.instructions in work["instructions"]
    if terminal:
        assert task.id in work["instructions"] and "partial progress" in work["instructions"]
        assert str(task.branch) in work["instructions"]
    current = store.agent_by_name("bob")
    assert current and current.model == profile[MetaKeys.MODEL]
    report = store.read_run_report()
    assert CODEX_PROFILE[MetaKeys.MODEL] in report and profile[MetaKeys.MODEL] in report
    assert store.heartbeat("bob", "new", new_id)
    assert not store.heartbeat("bob", "old", new_id)
    refused = await _send_join(app, instance="old", takeover=True, path=path, profile=CODEX_PROFILE)
    assert refused.status_code == 409


async def test_cancel_clears_pending_worker_replacement(tmp_path: Path) -> None:
    app, store, _, _, _ = _hub_app_with_repo(tmp_path)
    first = await _send_join(app, instance="old", profile=CODEX_PROFILE)
    path = first.json()["result"]["metadata"][MetaKeys.WORKSPACE_PATH]
    task = store.assign_task("bob", "implementer", "Implement", "Work")
    store.replace_agent("bob", "other-model")
    store.cancel_task(task.id)

    joined = await _send_join(app, instance="fresh", path=path, profile=CODEX_PROFILE)
    assert joined.status_code == 200, joined.text
    assert MetaKeys.REATTACHED_TASK not in joined.json()["result"]["metadata"]
    agent = store.agent_by_name("bob")
    assert agent and agent.status is AgentStatus.IDLE and agent.current_task_id is None
