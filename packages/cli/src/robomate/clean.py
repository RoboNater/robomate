"""Operator cleanup of one hub's bound agent worktrees and temp areas (spec §6)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from agent_hub.gitlab_gate import GitLabProject
from agent_hub.merge_gate import GitHubProject
from agent_hub_common.discovery import (
    Binding,
    DiscoveryError,
    LocalHub,
    Repository,
    checkout_git_dir,
    find_hub,
    hub_checkout,
    read_binding,
    resolve_repository,
)
from agent_hub_common.registry import process_alive, recorded_entries

_SHA = re.compile(r"[0-9a-f]{40}")
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_LAUNCH_EVENTS = ("start", "resume", "manual_resume")
_END_EVENTS = ("exit", "stop")
_TEMP_FIELDS = ("lane_tmp_dir", "uv_cache_dir")
_FINISHED_RUN_STATUSES = ("done", "abandoned")


def git(repo: Repository, *args: str, cwd: Path | None = None) -> str:
    """Run a bounded local git command, preserving porcelain separators."""

    command = (
        ["git", "-C", str(cwd), *args]
        if cwd
        else ["git", f"--git-dir={repo.git_common_dir}", *args]
    )
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"git {' '.join(args)}: {exc}") from exc
    if result.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout


def merged_on_forge(repo: Repository, branch: str, head: str) -> bool:
    """Prove an exact branch/head was merged into the fetched default branch.

    Query only the repository's configured origin. An absent CLI, failed read,
    unexpected JSON or ambiguous match never authorizes deletion.
    """

    try:
        if repo.forge == "github":
            executable = shutil.which("gh")
            if executable is None:
                return False
            project = GitHubProject.from_origin(repo.origin)
            command = [
                executable,
                "pr",
                "list",
                "--repo",
                project.web_url,
                "--state",
                "merged",
                "--head",
                branch,
                "--base",
                repo.default_branch,
                "--limit",
                "100",
                "--json",
                "state,headRefName,headRefOid,baseRefName,mergeCommit",
            ]
        elif repo.forge == "gitlab":
            executable = shutil.which("glab")
            if executable is None:
                return False
            gitlab = GitLabProject.from_origin(repo.origin)
            command = [
                executable,
                "api",
                "--hostname",
                gitlab.host,
                f"projects/{quote(gitlab.path, safe='')}/merge_requests?state=merged"
                f"&scope=all&source_branch={quote(branch, safe='')}"
                f"&target_branch={quote(repo.default_branch, safe='')}&per_page=100",
            ]
        else:
            return False
        result = subprocess.run(
            command,
            cwd=repo.root,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
        if result.returncode:
            return False
        data = json.loads(result.stdout)
        if not isinstance(data, list):
            return False
        matches = []
        for row in data:
            if not isinstance(row, dict):
                return False
            if repo.forge == "github":
                merge = row.get("mergeCommit")
                merge_sha = merge.get("oid") if isinstance(merge, dict) else None
                exact = (
                    row.get("state") == "MERGED"
                    and row.get("headRefName") == branch
                    and row.get("headRefOid") == head
                    and row.get("baseRefName") == repo.default_branch
                )
            else:
                merge_sha = row.get("merge_commit_sha") or row.get("squash_commit_sha")
                exact = (
                    row.get("state") == "merged"
                    and row.get("source_branch") == branch
                    and row.get("sha") == head
                    and row.get("target_branch") == repo.default_branch
                )
            if exact and isinstance(merge_sha, str) and _SHA.fullmatch(merge_sha):
                matches.append(merge_sha)
        if len(matches) != 1:
            return False
        # The forge's merge must still be present in the locally fetched base;
        # a force-reset default branch or stale fetch cannot discard work.
        git(repo, "merge-base", "--is-ancestor", matches[0], f"origin/{repo.default_branch}")
        return True
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        return False


@dataclass(frozen=True)
class AgentWorktree:
    path: Path
    binding: Binding
    lock_reason: str | None


def agent_worktrees(repo: Repository) -> list[AgentWorktree]:
    """Discover linked worktrees through git and their own binding records."""

    result = []
    for record in git(repo, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        fields = record.split("\0")
        if not fields[0].startswith("worktree "):
            continue
        path = Path(fields[0].removeprefix("worktree "))
        # A missing checkout cannot be inspected for unpublished work. Leave its
        # registration alone rather than using prune/force to bypass git's guard.
        if not path.is_dir() or "bare" in fields:
            continue
        git_dir = checkout_git_dir(path)
        # A full-clone fallback may also have an agent binding; it is never
        # a generated linked worktree and must not be removed by clean.
        if git_dir.resolve() == repo.git_common_dir.resolve():
            continue
        binding = read_binding(git_dir)
        if binding is None or binding.role != "agent":
            continue
        reason = next(
            (
                f.removeprefix("locked").lstrip()
                for f in fields
                if f == "locked" or f.startswith("locked ")
            ),
            None,
        )
        result.append(AgentWorktree(path, binding, reason))
    return result


def registered_worktrees(repo: Repository) -> list[Path]:
    """Every worktree git knows, including the main checkout and missing ones.

    Temp-area cleanup refuses these paths so the worktree guards in
    ``clean_worktrees`` stay in charge (#914 r2-1).
    """

    paths = []
    for record in git(repo, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        fields = record.split("\0")
        if fields[0].startswith("worktree "):
            paths.append(Path(fields[0].removeprefix("worktree ")))
    return paths


def cleanup_target(cwd: Path, selector: str | None) -> tuple[Repository, LocalHub]:
    """Resolve locally, including a selected hub whose state was removed by hand."""

    # Discovery can prune registry entries whose state vanished. Retain their
    # repository/identity information long enough to locate the orphan bindings.
    entries = recorded_entries()
    try:
        hub = find_hub(cwd, selector=selector)
    except DiscoveryError:
        matches = (
            (
                [e for e in entries if e.get("hub_id") == selector]
                or [e for e in entries if e.get("name") == selector]
            )
            if selector
            else []
        )
        # Orphan recovery must not resolve an ambiguous registry selection
        # by silently choosing the repository containing the caller.
        if len(matches) > 1:
            raise
        selected_checkout = hub_checkout(matches[0]) if matches else None
        if selected_checkout is None and selector and any(c in selector for c in "/\\.~:"):
            selected_checkout = Path(selector).expanduser()
        repo = resolve_repository(selected_checkout or cwd)
        bound = read_binding(checkout_git_dir(repo.root))
        candidates = [item.binding for item in agent_worktrees(repo)]
        if bound is not None:
            candidates.append(bound)
        if selector:
            selected_path = Path(selector).expanduser().resolve()
            candidates = [
                b
                for b in candidates
                if (matches and b.hub_id == matches[0].get("hub_id"))
                or (
                    not matches
                    and (selector in (b.name, b.hub_id) or b.checkout.resolve() == selected_path)
                )
            ]
        else:
            candidates = [b for b in candidates if bound is not None and b.hub_id == bound.hub_id]
        if not candidates or len({b.hub_id for b in candidates}) != 1:
            raise
        binding = candidates[0]
        if binding.state_dir.exists():
            raise
        hub = LocalHub(
            binding.checkout,
            {"hub_id": binding.hub_id, "name": binding.name},
            binding.state_dir,
            binding.token_file,
        )
        return repo, hub
    if not isinstance(hub, LocalHub):
        raise DiscoveryError("robomate clean requires a local hub; select it with --hub")
    return resolve_repository(hub.checkout), hub


def unpublished_commits(repo: Repository, head: str) -> bool:
    """True when no remote-tracking ref reaches a commit reachable from ``head``."""

    return bool(git(repo, "rev-list", head, "--not", "--remotes").strip())


def announce_unpublished(label: str, head: str, *, dirty_files: bool = False) -> None:
    """Name unpublished work before removal, flushed so a redirected log has it.

    ``head`` keeps its commits recoverable until git's garbage collection; it
    cannot carry uncommitted files, so a dirty worktree says they go with it.
    """

    dirty = (
        "; uncommitted changes are removed with the worktree and are not in that commit"
        if dirty_files
        else ""
    )
    print(
        f"Unpublished work in {label}: HEAD {head}{dirty}. "
        f"Commits reachable from it can be recovered with `git branch <name> {head}` "
        f"before git gc runs",
        flush=True,
    )


def clean_worktrees(repo: Repository, hub: LocalHub, *, safe: bool = False) -> None:
    """Remove this hub's agent worktrees and its local agent branches.

    The default removes a worktree however dirty, detached or unpublished it is,
    and deletes this hub's local ``robomate/<hub>/...`` branches whether or not
    a merge is proven. Before dropping work that no remote-tracking ref reaches,
    it prints the worktree path or branch name and head SHA so the operator can
    recover the commits until git's garbage collection.

    ``safe`` keeps the conservative behaviour: it refuses a worktree with
    uncommitted changes or unpublished commits and keeps a branch unless its
    exact tip is proven merged.

    Unpublished commits include detached HEADs. Remote refs must already have
    been fetched by the operator; stale/missing refs conservatively keep work in
    safe mode.
    """

    failures = []
    prefix = f"robomate/{hub.name}/" if hub.name else ""
    branches = (
        dict(
            line.removeprefix("refs/heads/").split(" ", 1)
            for line in git(
                repo,
                "for-each-ref",
                "--format=%(refname) %(objectname)",
                f"refs/heads/{prefix}",
            ).splitlines()
        )
        if prefix
        else {}
    )
    proven: dict[str, str] = {}
    if safe:
        ancestry_merged = (
            {
                ref.removeprefix("refs/heads/")
                for ref in git(
                    repo,
                    "for-each-ref",
                    f"--merged=origin/{repo.default_branch}",
                    "--format=%(refname)",
                    f"refs/heads/{prefix}",
                ).splitlines()
            }
            if prefix
            else set()
        )
        proven = {
            branch: head
            for branch, head in branches.items()
            if branch in ancestry_merged or merged_on_forge(repo, branch, head)
        }
        for branch in branches.keys() - proven.keys():
            print(f"Retained branch {branch}: no exact merge proof (unmerged or forge unavailable)")
        doomed = proven
    else:
        # The default claims the whole hub namespace. Only refs/heads/ is ever
        # touched, so a remote branch is never deleted.
        doomed = branches
    for item in agent_worktrees(repo):
        if item.binding.hub_id != hub.hub_id:
            continue
        path = item.path
        orphan = not item.binding.state_dir.exists()
        if orphan:
            print(f"Orphaned agent worktree: {path} (hub {item.binding.name})")
        try:
            if path.resolve() == Path.cwd().resolve() or Path.cwd().resolve().is_relative_to(
                path.resolve()
            ):
                raise RuntimeError("cannot remove the current working directory")
            if any(
                place.resolve().is_relative_to(path.resolve())
                for place in (
                    hub.state_dir,
                    hub.token_file,
                    item.binding.state_dir,
                    item.binding.token_file,
                )
            ):
                raise RuntimeError("worktree contains hub state or credentials")
            head = git(repo, "rev-parse", "HEAD", cwd=path).strip()
            dirty = bool(
                git(repo, "status", "--porcelain", "--untracked-files=all", cwd=path).strip()
            )
            foreign_lock = item.lock_reason is not None and (
                item.lock_reason != f"robomate hub {item.binding.name}"
            )
            if safe:
                if dirty:
                    raise RuntimeError("uncommitted changes")
                # A proven merged tip needs no reachability walk: the merge is
                # its publication proof, and an unrelated unreadable remote ref
                # must not turn it into a refusal.
                if head not in proven.values() and unpublished_commits(repo, head):
                    raise RuntimeError("unpushed commits (not reachable from a remote ref)")
                if foreign_lock:
                    raise RuntimeError(f"worktree has another lock: {item.lock_reason}")
            else:
                if foreign_lock:
                    raise RuntimeError(f"worktree has another lock: {item.lock_reason}")
                # The notice is advisory: an unreadable remote-tracking ref must
                # not stop the default removal, so treat the work as unpublished.
                try:
                    unpublished = unpublished_commits(repo, head)
                except RuntimeError:
                    unpublished = True
                if dirty or unpublished:
                    announce_unpublished(f"worktree {path}", head, dirty_files=dirty)
            if item.lock_reason is not None:
                git(repo, "worktree", "unlock", str(path))
            try:
                git(repo, "worktree", "remove", *(["--force"] if not safe else []), str(path))
            except RuntimeError:
                if item.lock_reason is not None:
                    git(repo, "worktree", "lock", "--reason", item.lock_reason, str(path))
                raise
            print(f"Removed agent worktree: {path}")
        except RuntimeError as exc:
            failures.append(f"{path}: {exc}")
            print(f"Refused {path}: {exc}")
    checked_out = set(
        field.removeprefix("branch refs/heads/")
        for field in git(repo, "worktree", "list", "--porcelain", "-z").split("\0")
        if field.startswith("branch refs/heads/")
    )
    for branch, head in doomed.items():
        try:
            if branch in checked_out:
                raise RuntimeError("branch is still checked out in a worktree")
            if not safe:
                # As for worktrees, an unreadable remote ref must not stop the
                # default removal or hide the branch's head from the operator.
                try:
                    unpublished = unpublished_commits(repo, head)
                except RuntimeError:
                    unpublished = True
                if unpublished:
                    announce_unpublished(f"branch {branch}", head)
            # A compare-and-delete refuses an unverified newer tip and, in safe
            # mode, protects against ref changes after the merge proof.
            git(repo, "update-ref", "-d", f"refs/heads/{branch}", head)
            print(f"{'Pruned merged branch' if safe else 'Removed agent branch'}: {branch}")
        except RuntimeError as exc:
            failures.append(f"{branch}: {exc}")
            print(f"Refused branch {branch}: {exc}")
    if failures:
        raise RuntimeError("cleanup incomplete; refused work was kept: " + "; ".join(failures))


@dataclass(frozen=True)
class TempArea:
    """One per-agent temp directory a launch row recorded for this hub."""

    path: Path
    agents: frozenset[str]
    run_ids: frozenset[str]
    kinds: frozenset[str]

    def label(self) -> str:
        if self.kinds == frozenset({"lane_tmp_dir"}):
            return "lane tmp directory"
        if self.kinds == frozenset({"uv_cache_dir"}):
            return "uv cache"
        return "temp area"


def session_logs(state_dir: Path) -> list[Path]:
    """This hub's session records, current and archived for another harness.

    ``agent-launcher.py`` keeps an earlier harness's log beside the current one
    as ``<agent>.<n>.jsonl``, so both can still name an area this hub created.
    """

    directory = state_dir / "sessions"
    try:
        entries = list(directory.iterdir())
    except OSError:
        return []
    return sorted(path for path in entries if path.is_file() and path.name.endswith(".jsonl"))


def _session_rows(path: Path) -> list[dict[str, Any]]:
    """Complete JSON rows only: a line still being appended is not evidence."""

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _child_exited(rows: list[dict[str, Any]], index: int) -> bool:
    """Whether the launch row's own harness has an end record.

    End rows close the launch immediately before them: scanning stops at the
    next launch row, so a newer run's pid-less exit cannot mask an older live
    harness (#914 r1-4). Inside that launch's window, a row closes the child
    when it names the child's PID or has none (older rows).
    """

    launch_pid = rows[index].get("pid")
    for row in rows[index + 1 :]:
        if row.get("event") in _LAUNCH_EVENTS:
            break
        if row.get("event") not in _END_EVENTS:
            continue
        end_pid = row.get("pid")
        if launch_pid is None or end_pid is None or end_pid == launch_pid:
            return True
    return False


def _launch_running(rows: list[dict[str, Any]], index: int) -> bool:
    """Whether either process the launch row recorded may still use the area.

    The launcher is the supervisor process, not the harness child: it stays
    alive between harness runs and writes ``exit`` for a finished child, so its
    liveness is independent of the child's end record (#914 r1-4). A child
    without its own end record and a live PID is still running. A reused PID
    keeps the area, which is the safe direction.
    """

    launch = rows[index]
    launcher_pid = launch.get("launcher_pid")
    if isinstance(launcher_pid, int) and launcher_pid > 0 and process_alive(launcher_pid):
        return True
    pid = launch.get("pid")
    if not isinstance(pid, int) or pid <= 0 or not process_alive(pid):
        return False
    return not _child_exited(rows, index)


def recorded_temp_areas(state_dir: Path, hub_id: str) -> tuple[list[TempArea], set[str]]:
    """Every per-agent temp area this hub's session records name, and live ones.

    Only ``agent-launcher.py`` launch rows record ``lane_tmp_dir`` and
    ``uv_cache_dir``; a repository search finds no other writer (#914). Rows
    that name another hub are ignored, and a bad row is skipped rather than
    trusted.
    """

    records: dict[str, dict[str, set[str]]] = {}
    busy: set[str] = set()
    for log in session_logs(state_dir):
        rows = _session_rows(log)
        for index, row in enumerate(rows):
            if row.get("event") not in _LAUNCH_EVENTS:
                continue
            row_hub = row.get("hub_id")
            if isinstance(row_hub, str) and row_hub and row_hub != hub_id:
                continue
            agent = row.get("agent")
            run_id = row.get("run_id")
            if not isinstance(agent, str) or not agent:
                continue
            if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
                continue
            recorded_here: list[str] = []
            for field in _TEMP_FIELDS:
                value = row.get(field)
                if not isinstance(value, str) or not value.strip():
                    continue
                path = Path(value)
                if not path.is_absolute():
                    continue
                recorded_here.append(str(path))
                entry = records.setdefault(
                    str(path), {"agents": set(), "run_ids": set(), "kinds": set()}
                )
                entry["agents"].add(agent)
                entry["run_ids"].add(run_id)
                entry["kinds"].add(field)
            if recorded_here and _launch_running(rows, index):
                busy.update(recorded_here)
    areas = [
        TempArea(
            Path(path),
            frozenset(entry["agents"]),
            frozenset(entry["run_ids"]),
            frozenset(entry["kinds"]),
        )
        for path, entry in records.items()
    ]
    return areas, busy


def _uv_cache_candidates() -> list[Path]:
    """The real uv cache directory plus the platform defaults it could be."""

    candidates: list[Path] = []
    configured = os.environ.get("UV_CACHE_DIR")
    if configured:
        candidates.append(Path(configured).expanduser())
    uv = shutil.which("uv")
    if uv is not None:
        try:
            done = subprocess.run(
                [uv, "cache", "dir"],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            done = None
        if done is not None and done.returncode == 0 and done.stdout.strip():
            candidates.append(Path(done.stdout.strip()))
    home = Path.home()
    candidates.append(home / ".cache" / "uv")
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        candidates.append(Path(xdg) / "uv")
    if sys.platform == "darwin":
        candidates.append(home / "Library" / "Caches" / "uv")
    elif sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "uv" / "cache")
    return candidates


def _gh_cache_dir() -> Path | None:
    """The cache directory ``gh`` resolves, with ``agent-launcher.py``'s rules."""

    base: Path | None = None
    name = "gh"
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        base = Path(xdg)
    elif sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            base, name = Path(local), "GitHub CLI"
    if base is None:
        home = os.environ.get("USERPROFILE") if sys.platform == "win32" else os.environ.get("HOME")
        if home:
            base, name = Path(home) / ".cache", "gh"
    if base is None or not base.is_absolute():
        return None
    return base / name


def _shared_user_caches() -> list[tuple[str, Path]]:
    caches = [("the real uv cache directory", path) for path in _uv_cache_candidates()]
    gh = _gh_cache_dir()
    if gh is not None:
        caches.append(("the shared gh cache", gh))
    return caches


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path.absolute()


def _key(path: Path) -> Path:
    """A resolved path comparable across case-insensitive filesystems."""

    return Path(os.path.normcase(str(_resolved(path))))


def _lexical(path: Path) -> Path:
    """A path's spelling, comparable without following links.

    Used where a link's target must not change identity decisions: recorded
    paths are compared with each other as the launcher wrote them.
    """

    return Path(os.path.normcase(os.path.abspath(str(path))))


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(os.path, "isjunction", None)
    return bool(is_junction is not None and is_junction(path))


def _redirected_component(path: Path) -> Path | None:
    """The first symlink or junction from the filesystem anchor to ``path``.

    A recorded path can be redirected after the launcher wrote it: replacing an
    ancestor with a link makes removal reach another directory. Every component
    is checked, including the leaf and native Windows junctions (#914 r1-1).
    """

    current = Path(os.path.abspath(str(path)))
    anchor = Path(current.anchor)
    while True:
        if _is_link(current):
            return current
        if current == anchor:
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _is_within(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def _covers(path: Path, root: Path) -> bool:
    return path == root or root.is_relative_to(path)


def lane_tmp_roots(areas: list[TempArea]) -> set[Path]:
    """The lane tmp root each recorded ``<root>/<run_id>/<agent>`` names."""

    roots: set[Path] = set()
    for area in areas:
        if "lane_tmp_dir" not in area.kinds:
            continue
        parent = area.path.parent
        if parent.name in area.run_ids:
            roots.add(parent.parent)
    return roots


def _run_problem(state_dir: Path, hub_id: str, run_id: str) -> str | None:
    """Why this run's areas must be kept, or None when it is finished."""

    manifest_path = state_dir / "runs" / run_id / "manifest.json"
    try:
        raw = manifest_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return f"run {run_id} has no manifest, so it cannot be shown finished"
    except OSError as exc:
        return f"run {run_id}'s manifest is unreadable ({exc})"
    try:
        manifest = json.loads(raw)
    except ValueError as exc:
        return f"run {run_id}'s manifest is unreadable ({exc})"
    if not isinstance(manifest, dict) or manifest.get("run_id") != run_id:
        return f"run {run_id}'s manifest does not describe it"
    saved_hub = manifest.get("hub")
    saved_id = saved_hub.get("hub_id") if isinstance(saved_hub, dict) else None
    if isinstance(saved_id, str) and saved_id and hub_id and saved_id != hub_id:
        return f"run {run_id} records another hub ({saved_id})"
    status = manifest.get("status")
    if status not in _FINISHED_RUN_STATUSES:
        return f"run {run_id} is not finished (status {status or 'unknown'})"
    return None


def platform_temp_roots() -> list[Path]:
    """The host's usual shared temp directories, independent of the environment.

    ``TMPDIR``/``TEMP``/``TMP`` can point into a workspace; the host's own
    shared directories are still never removable (#914 r3-1).
    """

    if os.name == "nt":
        roots = []
        system_root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or "C:\\Windows"
        roots.append(Path(system_root) / "Temp")
        local = os.environ.get("LOCALAPPDATA")
        if local:
            roots.append(Path(local) / "Temp")
        profile = os.environ.get("USERPROFILE")
        if profile:
            roots.append(Path(profile) / "AppData" / "Local" / "Temp")
        return roots
    return [Path("/tmp"), Path("/var/tmp"), Path("/usr/tmp")]


def shared_temp_roots() -> list[Path]:
    """The effective temp root, every override, and the platform defaults."""

    roots = [Path(tempfile.gettempdir())]
    for name in ("TMPDIR", "TEMP", "TMP"):
        value = os.environ.get(name)
        if value:
            roots.append(Path(value).expanduser())
    roots.extend(platform_temp_roots())
    unique: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        key = _key(root)
        if key not in seen:
            seen.add(key)
            unique.append(root)
    return unique


def _protected_problem(
    path: Path,
    roots: set[Path],
    hub: LocalHub,
    shared_caches: list[tuple[str, Path]],
    worktrees: list[Path],
    *,
    label: str,
) -> str | None:
    """Why a path or one of its ancestors is a protected location (#914 r1-3, r2-1).

    Shared caches and registered worktrees are protected in both directions:
    the path itself, a descendant, and an ancestor whose recursive removal
    would take them with it.
    """

    resolved = _key(path)
    anchor = Path(resolved.anchor)
    if resolved == anchor:
        return f"{label} is the filesystem root"
    if _covers(resolved, _key(Path.home())):
        return f"{label} is or contains the user's home directory"
    for temp_root in shared_temp_roots():
        if _covers(resolved, _key(temp_root)):
            return f"{label} is or contains a system temp root ({temp_root})"
    for name, cache in shared_caches:
        cache_key = _key(cache)
        if _is_within(resolved, cache_key) or _covers(resolved, cache_key):
            return f"{label} is, contains or lies inside {name} ({cache})"
    for name, target in (
        ("hub state", hub.state_dir),
        ("the hub token directory", hub.token_file.parent),
        ("the hub checkout", hub.checkout),
        ("the current working directory", Path.cwd()),
    ):
        target_key = _key(target)
        if _is_within(resolved, target_key) or _covers(resolved, target_key):
            return f"{label} is, contains or lies inside {name} ({target})"
    for worktree in worktrees:
        worktree_key = _key(worktree)
        if _is_within(resolved, worktree_key) or _covers(resolved, worktree_key):
            return f"{label} is, contains or lies inside the registered worktree {worktree}"
    for root in roots:
        if _covers(resolved, _key(root)):
            return f"{label} is or contains the lane tmp root ({root})"
    return None


def _temp_area_problem(
    area: TempArea,
    areas: list[TempArea],
    roots: set[Path],
    hub: LocalHub,
    shared_caches: list[tuple[str, Path]],
    worktrees: list[Path],
) -> str | None:
    """Why this recorded path must not be removed, or None when it is safe."""

    path = area.path
    if not path.is_absolute():
        return "recorded path is not absolute"
    if _is_link(path):
        return "recorded path is a symlink or junction"
    redirected = _redirected_component(path)
    if redirected is not None:
        return f"recorded path is redirected through {redirected}"
    if not path.exists():
        return None
    try:
        if not path.is_dir():
            return "recorded path is not a directory"
    except OSError as exc:
        return f"recorded path cannot be read ({exc})"

    problem = _protected_problem(path, roots, hub, shared_caches, worktrees, label="recorded path")
    if problem is not None:
        return problem
    resolved = _key(path)
    for other in areas:
        if other.path == path:
            continue
        other_key = _key(other.path)
        if _covers(resolved, other_key) and (
            other.agents != area.agents or other.run_ids != area.run_ids
        ):
            return f"recorded path contains another recorded temp area ({other.path})"
    return None


def _area_run_problem(area: TempArea, state_dir: Path, hub_id: str) -> str | None:
    for run_id in sorted(area.run_ids):
        problem = _run_problem(state_dir, hub_id, run_id)
        if problem is not None:
            return problem
    return None


def clean_temp_areas(repo: Repository, hub: LocalHub) -> None:
    """Remove the per-agent temp areas this hub's finished runs recorded (§6, #914).

    Both clean modes remove them: they hold scratch files, never unmerged work.
    Only recorded paths are removed, and only when every path component still
    leads where the record did. A path that is or passes through a symlink or
    junction, escapes into a shared cache, the hub's own state or a registered
    worktree, contains an area that cannot be removed, or still belongs to a
    running launcher or unfinished run is refused or skipped with a message.

    Eligibility is decided for every area before anything is deleted, so an
    area inside a live or unfinished one is protected too (#914 r1-4). An empty
    run parent is removed only when no recorded area beneath it was kept.
    """

    areas, busy = recorded_temp_areas(hub.state_dir, hub.hub_id)
    if not areas:
        return
    roots = lane_tmp_roots(areas)
    shared_caches = _shared_user_caches()
    worktrees = registered_worktrees(repo)
    failures: list[str] = []
    busy_keys = {_lexical(Path(path)): path for path in busy}
    # Every path that cannot be removed, and the reason; blocked areas are
    # derived from these before any deletion, in both directions of containment.
    ineligible: list[tuple[Path, str]] = []
    usage_blocked: list[tuple[Path, str]] = []
    messages: dict[str, tuple[str, str]] = {}
    for area in areas:
        key = str(area.path)
        if _lexical(area.path) in busy_keys:
            reason = "its agent launcher is still running"
            messages[key] = ("Skipped", reason)
            ineligible.append((area.path, reason))
            usage_blocked.append((area.path, reason))
            continue
        problem = _area_run_problem(area, hub.state_dir, hub.hub_id)
        if problem is not None:
            messages[key] = ("Skipped", problem)
            ineligible.append((area.path, problem))
            usage_blocked.append((area.path, problem))
            continue
        problem = _temp_area_problem(area, areas, roots, hub, shared_caches, worktrees)
        if problem is not None:
            messages[key] = ("Refused", problem)
            ineligible.append((area.path, problem))
    for path_text in busy_keys.values():
        path = Path(path_text)
        if not any(_lexical(path) == _lexical(blocked) for blocked, _ in ineligible):
            ineligible.append((path, "its agent launcher is still running"))
            usage_blocked.append((path, "its agent launcher is still running"))
    for area in areas:
        key = str(area.path)
        if key in messages:
            continue
        lexical = _lexical(area.path)
        for blocked, reason in usage_blocked:
            blocked_key = _lexical(blocked)
            if lexical != blocked_key and _is_within(lexical, blocked_key):
                messages[key] = (
                    "Refused",
                    f"recorded path is inside {blocked}, which cannot be removed ({reason})",
                )
                break
        if key in messages:
            continue
        for blocked, reason in ineligible:
            blocked_key = _lexical(blocked)
            if lexical != blocked_key and _covers(lexical, blocked_key):
                messages[key] = (
                    "Refused",
                    f"recorded path contains {blocked}, which cannot be removed ({reason})",
                )
                break
    ordered = sorted(areas, key=lambda item: (len(item.path.parts), str(item.path)), reverse=True)
    for area in ordered:
        path = area.path
        key = str(path)
        if key in messages:
            verb, reason = messages[key]
            print(f"{verb} {path}: {reason}")
            continue
        if not path.exists():
            continue
        try:
            shutil.rmtree(path)
        except OSError as exc:
            failures.append(f"{path}: {exc}")
            print(f"Failed to remove {path}: {exc}")
        else:
            print(f"Removed agent {area.label()}: {path}")
    recorded = {_lexical(area.path) for area in areas}
    parents = {
        area.path.parent
        for area in areas
        if "lane_tmp_dir" in area.kinds
        for run_id in area.run_ids
        if area.path.parent.name == run_id
    }
    for parent in sorted(parents, key=lambda item: (len(item.parts), str(item)), reverse=True):
        parent_key = _lexical(parent)
        if parent_key in recorded or not parent.exists():
            continue
        kept = [
            blocked
            for blocked, _ in ineligible
            if blocked != parent and _is_within(_lexical(blocked), parent_key)
        ]
        if kept:
            print(
                f"Skipped {parent}: it still holds a recorded temp area that was kept ({kept[0]})"
            )
            continue
        problem = _protected_problem(
            parent, roots, hub, shared_caches, worktrees, label="lane tmp run directory"
        )
        if problem is not None:
            print(f"Refused {parent}: {problem}")
            continue
        redirected = _redirected_component(parent)
        if redirected is not None:
            print(f"Refused {parent}: lane tmp run directory is redirected through {redirected}")
            continue
        try:
            if not parent.is_dir() or any(parent.iterdir()):
                continue
            parent.rmdir()
            print(f"Removed empty lane tmp run directory: {parent}")
        except OSError as exc:
            failures.append(f"{parent}: {exc}")
            print(f"Failed to remove {parent}: {exc}")
    if failures:
        raise RuntimeError("cleanup incomplete; temp areas were kept: " + "; ".join(failures))
