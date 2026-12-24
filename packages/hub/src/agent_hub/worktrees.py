"""Generate agent worktrees at join (M2 Step 7a, #244; mvp-spec §6).

The hub owns worktree creation: at join it runs
`git worktree add --detach <root>/<hub>/<agent>/ origin/<default>`, writes the
agent binding into the worktree's own git directory, and locks the worktree
with the hub's reason. A join that finds its worktree already there reuses it.
The orchestrator gets one the same way. An explicit `HUB_WORKSPACE` creates no
worktree; that path stays a full clone (Step 9 keeps the identity file).
"""

from __future__ import annotations

import hashlib
import os
import secrets
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agent_hub_common.discovery import (
    Binding,
    DiscoveryError,
    check_worktree_root,
    checkout_git_dir,
    claim_worktree_root,
    read_binding,
    resolve_checkout,
    validate_agent_name,
    write_binding,
)


class WorktreeError(RuntimeError):
    """A worktree cannot be created, reused, or locked for this join."""


def worktree_lock_reason(hub_name: str) -> str:
    """The `git worktree lock --reason` the hub holds its agent worktrees with."""

    return f"robomate hub {hub_name}"


def agent_worktree_path(worktree_root: Path, hub_name: str, agent_name: str) -> Path:
    """Where an agent's worktree lives: `<root>/<hub>/<agent>/` (spec §6)."""

    return worktree_root / hub_name / agent_name


def _git(common: Path, *args: str, cwd: Path | None = None) -> str:
    try:
        completed = subprocess.run(
            ["git", f"--git-dir={common}", *args],
            cwd=cwd or Path.cwd(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise WorktreeError(f"git {' '.join(args)} timed out; check the repository") from exc
    except OSError as exc:
        raise WorktreeError(f"cannot run git {' '.join(args)}: {exc}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise WorktreeError(
            f"git {' '.join(args)} failed: {detail or f'exit {completed.returncode}'}"
        )
    try:
        return completed.stdout.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise WorktreeError(f"cannot decode git {' '.join(args)} output: {exc}") from exc


def _worktree_paths(common: Path) -> dict[str, dict[str, str]]:
    """Parse `git worktree list --porcelain` into {path: {branch, detached, locked}}."""

    listing = _git(common, "worktree", "list", "--porcelain")
    entries: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    current_path: str | None = None
    for line in listing.splitlines():
        if line.startswith("worktree "):
            if current_path is not None and current is not None:
                entries[current_path] = current
            current_path = line.removeprefix("worktree ").strip()
            current = {}
        elif current is not None and current_path is not None:
            if line.startswith("branch "):
                current["branch"] = line.removeprefix("branch ").strip()
            elif line == "detached":
                current["detached"] = "true"
            elif line.startswith("locked"):
                current["locked"] = line.removeprefix("locked").strip()
    if current_path is not None and current is not None:
        entries[current_path] = current
    return entries


def is_locked_worktree(common: Path, path: Path) -> tuple[bool, str]:
    """Whether `path` is a locked worktree of this repository, and its reason."""

    try:
        entries = _worktree_paths(common)
    except WorktreeError:
        return False, ""
    info = entries.get(str(path))
    if info is None:
        # Resolve symlinks/case: compare resolved paths.
        resolved = str(path.resolve()) if path.exists() else str(path)
        for candidate, details in entries.items():
            try:
                if str(Path(candidate).resolve()) == resolved:
                    info = details
                    break
            except OSError:
                continue
    if info is None:
        return False, ""
    reason = info.get("locked", "")
    return ("locked" in info, reason)


class WorktreeManager:
    """Create and reuse `<root>/<hub>/<agent>/` worktrees for one hub."""

    def __init__(
        self,
        *,
        hub_id: str,
        hub_name: str,
        checkout: Path,
        git_common_dir: Path,
        default_branch: str,
        worktree_root: Path,
        state_dir: Path,
        token_file: Path,
    ) -> None:
        self.hub_id = hub_id
        self.hub_name = hub_name
        self.checkout = checkout
        self.common = git_common_dir
        self.default_branch = default_branch
        self.root = worktree_root
        self.state_dir = state_dir
        self.token_file = token_file

    @classmethod
    def from_hub_info(
        cls,
        hub_info: Mapping[str, Any] | None,
        *,
        state_dir: Path,
        token_file: Path,
        worktree_root: Path | None,
    ) -> WorktreeManager | None:
        """Build a manager when the hub knows its repository, else None.

        Test hubs created without `hub_info` (no git context) get None and keep
        the pre-worktree behaviour: the bridge's path is echoed with no
        worktree created.
        """

        if hub_info is None or worktree_root is None:
            return None
        try:
            hub_id = str(hub_info.get("hub_id") or "")
            hub_name = str(hub_info.get("name") or hub_info.get("hub_name") or "")
            checkout_raw = hub_info.get("checkout") or hub_info.get("repo_root")
            common_raw = hub_info.get("git_common_dir")
            default_branch = str(hub_info.get("default_branch") or "")
            if not hub_id or not hub_name or not checkout_raw or not common_raw:
                return None
            if not default_branch:
                return None
            return cls(
                hub_id=hub_id,
                hub_name=hub_name,
                checkout=Path(str(checkout_raw)),
                git_common_dir=Path(str(common_raw)),
                default_branch=default_branch,
                worktree_root=worktree_root,
                state_dir=state_dir,
                token_file=token_file,
            )
        except (TypeError, ValueError):
            return None

    def ensure(self, agent_name: str) -> tuple[Path, str]:
        """Create or reuse an agent's worktree; return (path, workspace_id).

        Writes the agent binding into the worktree's own git directory and
        locks the worktree with the hub's reason. Raises `WorktreeError` when
        the name is reserved, the root belongs to another repository, or git
        refuses.
        """

        try:
            validate_agent_name(agent_name)
        except ValueError as exc:
            raise WorktreeError(str(exc)) from exc
        try:
            check_worktree_root(self.root, self.common)
        except DiscoveryError as exc:
            raise WorktreeError(str(exc)) from exc
        # The root records its repository on first creation; a missing or empty
        # root is claimed here so a join never runs against an unowned one.
        try:
            claim_worktree_root(self.root, self.common)
        except DiscoveryError as exc:
            raise WorktreeError(str(exc)) from exc
        path = agent_worktree_path(self.root, self.hub_name, agent_name)
        if path.exists():
            return self._reuse(path, agent_name)
        return self._create(path, agent_name)

    def _reuse(self, path: Path, agent_name: str) -> tuple[Path, str]:
        try:
            git_dir = checkout_git_dir(path)
        except DiscoveryError as exc:
            raise WorktreeError(
                f"agent path {path} exists but is not a worktree of this repository; "
                "move it away before joining"
            ) from exc
        binding = read_binding(git_dir)
        if (
            binding is None
            or binding.role != "agent"
            or binding.hub_id != self.hub_id
            or binding.agent != agent_name
        ):
            raise WorktreeError(
                f"agent path {path} exists but is not bound to hub {self.hub_name} "
                f"as agent {agent_name!r}; move it away before joining"
            )
        workspace_id = binding.workspace_id
        if workspace_id is None:
            # Bindings written by hand in Step 6 tests carry no workspace_id;
            # mint one now so the reused worktree still has an identity.
            workspace_id = secrets.token_hex(32)
            write_binding(
                git_dir,
                Binding(
                    "agent",
                    self.hub_id,
                    self.hub_name,
                    self.checkout,
                    self.state_dir,
                    self.token_file,
                    agent_name,
                    workspace_id,
                ),
            )
        self._lock(path)
        return path, workspace_id

    def _create(self, path: Path, agent_name: str) -> tuple[Path, str]:
        start = f"origin/{self.default_branch}"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            _git(self.common, "worktree", "add", "--detach", str(path), start)
        except WorktreeError as exc:
            raise WorktreeError(
                f"cannot create worktree {path} at {start}: {exc}; "
                "the hub needs the default branch fetched as origin/<default>"
            ) from exc
        try:
            git_dir = checkout_git_dir(path)
        except DiscoveryError as exc:
            raise WorktreeError(f"created {path} but cannot find its git directory: {exc}") from exc
        workspace_id = secrets.token_hex(32)
        write_binding(
            git_dir,
            Binding(
                "agent",
                self.hub_id,
                self.hub_name,
                self.checkout,
                self.state_dir,
                self.token_file,
                agent_name,
                workspace_id,
            ),
        )
        self._lock(path)
        return path, workspace_id

    def _lock(self, path: Path) -> None:
        locked, reason = is_locked_worktree(self.common, path)
        if locked and reason == worktree_lock_reason(self.hub_name):
            return
        try:
            _git(
                self.common,
                "worktree",
                "lock",
                "--reason",
                worktree_lock_reason(self.hub_name),
                str(path),
            )
        except WorktreeError as exc:
            raise WorktreeError(f"cannot lock worktree {path}: {exc}") from exc


def _normalize_origin_url(url: str) -> str:
    """Normalize a git remote URL for same-repository comparison."""

    text = url.strip().rstrip("/")
    if text.endswith(".git"):
        text = text[:-4]
    return text.lower()


def _paths_overlap(a: Path, b: Path) -> bool:
    ra = Path(os.path.realpath(a))
    rb = Path(os.path.realpath(b))
    return ra == rb or ra.is_relative_to(rb) or rb.is_relative_to(ra)


def validate_adopted_workspace(
    reported_path: str | None,
    *,
    agent_name: str,
    store: Any,
    settings: Any,
    worktree_manager: WorktreeManager | None,
    hub_id: str | None = None,
) -> tuple[str, str]:
    """Validate an operator-authorized live-session checkout for in-place adoption (#809).

    Returns ``(canonical_checkout_path, workspace_id)`` or raises ``WorktreeError``
    when the directory is missing, not a checkout of the hub's repository,
    overlaps hub state/token directories, is bound to another agent or hub, or
    is occupied by another live agent.
    """

    if not reported_path or not reported_path.strip():
        raise WorktreeError(
            "workspace adoption requires the bridge's current checkout path; "
            "run the harness inside a checkout of this repository"
        )
    candidate = Path(reported_path).expanduser().resolve()
    if not candidate.is_dir():
        raise WorktreeError(f"cannot adopt workspace {reported_path}: directory does not exist")

    sensitive_dirs = [settings.state_dir]
    if getattr(settings, "token_file", None) is not None:
        sensitive_dirs.append(settings.token_file.parent)

    def _check_not_hub_state(target: Path) -> None:
        for sensitive in sensitive_dirs:
            if _paths_overlap(target, sensitive):
                raise WorktreeError(
                    f"cannot adopt workspace {target}: it contains or overlaps the hub's "
                    "state or token directory (relocate a legacy hub with `robomate relocate` "
                    "before adopting its owning checkout)"
                )

    _check_not_hub_state(candidate)

    if worktree_manager is not None:
        try:
            adopted_root, adopted_common = resolve_checkout(candidate)
        except DiscoveryError as exc:
            raise WorktreeError(f"cannot adopt workspace {candidate}: {exc}") from exc
        _check_not_hub_state(adopted_root)
        same_common = os.path.normcase(os.path.realpath(adopted_common)) == os.path.normcase(
            os.path.realpath(worktree_manager.common)
        )
        if not same_common:
            try:
                hub_origin = _git(worktree_manager.common, "remote", "get-url", "origin")
                adopted_origin = _git(adopted_common, "remote", "get-url", "origin")
            except WorktreeError:
                hub_origin, adopted_origin = "", ""
            if (
                not hub_origin
                or not adopted_origin
                or _normalize_origin_url(hub_origin) != _normalize_origin_url(adopted_origin)
            ):
                raise WorktreeError(
                    f"cannot adopt workspace {adopted_root}: it belongs to a different "
                    f"repository than hub {worktree_manager.hub_name}"
                )
        try:
            git_dir = checkout_git_dir(adopted_root)
            binding = read_binding(git_dir)
        except DiscoveryError as exc:
            raise WorktreeError(f"cannot adopt workspace {adopted_root}: {exc}") from exc
        if binding is not None:
            if binding.role == "agent" and (
                binding.hub_id != worktree_manager.hub_id or binding.agent != agent_name
            ):
                raise WorktreeError(
                    f"cannot adopt workspace {adopted_root}: it is bound to hub "
                    f"{binding.name or binding.hub_id} as agent {binding.agent!r}"
                )
            if binding.role == "owner" and binding.hub_id != worktree_manager.hub_id:
                raise WorktreeError(
                    f"cannot adopt workspace {adopted_root}: it is the owning checkout of "
                    f"a different hub ({binding.name or binding.hub_id})"
                )
        final_path = adopted_root
        effective_hub_id = worktree_manager.hub_id
    else:
        final_path = candidate
        effective_hub_id = hub_id or "hub"

    for other in store.agents():
        if other.name == agent_name:
            continue
        if other.status.value not in ("idle", "busy"):
            continue
        if not other.workspace_path:
            continue
        if _paths_overlap(final_path, Path(other.workspace_path)):
            raise WorktreeError(
                f"cannot adopt workspace {final_path}: it is currently occupied by "
                f"live agent {other.name}"
            )

    workspace_id = hashlib.sha256(
        f"adopted:{effective_hub_id}:{agent_name}:{final_path}".encode()
    ).hexdigest()
    return str(final_path), workspace_id
