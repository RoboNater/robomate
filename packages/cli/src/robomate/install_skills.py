"""Discover, audit and install the skill directories managed by robomate."""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .mcp_config_files import Snapshot
from .mcp_discovery import HARNESSES, home_dir, opencode_home, user_paths

CURRENT_SKILLS = ("worker", "alice-orchestrator")
RETIRED_SKILLS = ("alice-relay",)
ALL_SKILLS = (*CURRENT_SKILLS, *RETIRED_SKILLS)


@dataclass(frozen=True)
class SharedSkillSource:
    """The skill source a sharing harness resolves, or why it cannot be resolved."""

    path: Path | None
    reason: str = ""
    scope: str | None = None
    entry: str = ""
    effective_scope: str | None = None
    effective_entry: str = ""


def skill_roots(harness: str, cwd: Path, project: Path | None) -> dict[str, tuple[Path, ...]]:
    home = Path.home()
    agents = home / ".agents/skills"
    claude = home / ".claude/skills"
    gemini = home / ".gemini"
    directories = [p for p in (cwd, *cwd.parents) if project and p.is_relative_to(project)]
    users: list[Path]
    project_paths: list[str]
    nested: list[str] = []
    match harness:
        case "claude-code":
            users = [home_dir("CLAUDE_CONFIG_DIR", claude.parent) / "skills"]
            project_paths = [".claude/skills"]
        case "codex":
            users = [agents, user_paths(harness)[0].with_name("skills")]
            project_paths = [".agents/skills"]
            nested = project_paths
        case "opencode":
            config = opencode_home()
            users = [config / "skills", agents, claude, config / "skill"]
            if custom := os.environ.get("OPENCODE_CONFIG_DIR"):
                custom_path = cwd / Path(custom).expanduser()
                users.extend([custom_path / "skills", custom_path / "skill"])
            project_paths = [
                ".opencode/skills",
                ".claude/skills",
                ".agents/skills",
                ".opencode/skill",
            ]
            nested = project_paths
        case "antigravity":
            users = [
                gemini / name for name in ("config/skills", "antigravity-cli/skills", "skills")
            ]
            project_paths = [".agents/skills"]
            nested = project_paths
        case "devin":
            users = [user_paths(harness)[0].with_name("skills"), agents]
            project_paths = [".devin/skills", ".agents/skills"]
        case "cline":
            users = [home / ".cline/skills", agents]
            project_paths = [".cline/skills", ".agents/skills", ".clinerules/skills"]
        case _:
            raise ValueError(f"unsupported skill discovery for {harness}")
    projects = [project / path for path in project_paths] if project is not None else []
    projects.extend(directory / path for directory in directories for path in nested)
    return {
        scope: tuple(dict.fromkeys(path.resolve() for path in paths))
        for scope, paths in (("user", users), ("project", projects))
    }


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _tree(path: Path) -> dict[Path, bytes]:
    if not path.is_dir():
        raise ValueError(f"{path} is not a skill directory")
    files = {}
    for directory, dirs, names in path.walk(on_error=_raise_os_error):
        for name in dirs + names:
            if _link(directory / name):
                raise ValueError(f"{directory / name} is a link inside a skill")
        for name in names:
            file = directory / name
            if not file.is_file():
                raise ValueError(f"{file} is not a regular skill file")
            files[file.relative_to(path)] = file.read_bytes()
    if Path("SKILL.md") not in files:
        raise ValueError(f"{path} lacks SKILL.md")
    return files


def _raise_os_error(error: OSError) -> None:
    raise error


def _status(path: Path, source: Path, expected: dict[Path, bytes]) -> tuple[str, str]:
    if not _present(path):
        return "missing skill", ""
    if _link(path):
        try:
            target = path.resolve(strict=True)
        except (FileNotFoundError, RuntimeError):
            return "broken link", ""
        if target != source:
            return "other-checkout link", f"points to {target}, expected {source}"
    try:
        if _tree(path) == expected:
            return "current", f"linked to {source}" if _link(path) else "matching copy"
    except ValueError as exc:
        return "mismatched copy", str(exc)
    return "mismatched copy", f"contents differ from {source}"


def audit_skills(
    harness: str,
    cwd: Path,
    project: Path | None,
    source: Path,
    *,
    emit: Callable[[str], None] = print,
) -> bool:
    """Audit all discovered robomate names without modifying any root."""
    source = source.resolve(strict=True)
    roots = skill_roots(harness, cwd, project)
    effective = tuple(dict.fromkeys((*roots["user"], *roots["project"])))
    ok = True
    for name in CURRENT_SKILLS:
        expected = _tree(source / name)
        found = False
        for root in effective:
            path = root / name
            state, detail = _status(path, source / name, expected)
            if state == "missing skill":
                continue
            found = True
            emit(f"skill {state}: {path}" + (f" ({detail})" if detail else ""))
            ok = ok and state == "current"
        if not found:
            emit(f"missing skill: {name} (searched {', '.join(map(str, effective))})")
            ok = False
    for root in effective:
        for name in RETIRED_SKILLS:
            if _present(root / name):
                emit(f"retired skill: {root / name}")
                ok = False
    return ok


def _git(project: Path, *args: str) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(project), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            check=True,
            timeout=10,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"cannot check project skill paths: {exc.stderr.strip()}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError("timed out checking project skill paths") from exc


def _exclude_pattern(relative_posix: str) -> bytes:
    escaped = "".join("\\" + char if char in "\\*?[] " else char for char in relative_posix)
    return ("/" + escaped).encode("utf-8")


def _project_exclusions(project: Path, paths: list[Path]) -> tuple[Path, bytes]:
    relative = []
    for path in paths:
        if not path.parent.is_relative_to(project):
            raise ValueError(f"{path.parent} resolves outside the current project")
        relative.append(path.relative_to(project).as_posix())
    if tracked := _git(project, "--literal-pathspecs", "ls-files", "--", *relative):
        raise ValueError(f"tracked skill conflict: {tracked.strip()}")
    exclude = project / _git(project, "rev-parse", "--git-path", "info/exclude").strip()
    patterns = [_exclude_pattern(name) for name in relative]
    existing = exclude.read_bytes() if exclude.exists() else b""
    lines = existing.splitlines()
    additions = [pattern for pattern in patterns if pattern not in lines]
    return exclude, b"\n".join(additions) + b"\n" if additions else b""


def _create_link(source: Path, destination: Path) -> None:
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(source), str(destination))
    else:
        destination.symlink_to(source, target_is_directory=True)


def _remove(path: Path) -> None:
    if path.is_junction():
        path.rmdir()
    elif path.is_symlink() or not path.is_dir():
        path.unlink()
    else:
        shutil.rmtree(path)


def _move(source: Path, destination: Path) -> None:
    # shutil.move can recursively copy a junction on a cross-volume rename.
    try:
        source.rename(destination)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        if source.is_junction():
            _create_link(source.readlink(), destination)
            source.rmdir()
        elif source.is_symlink():
            destination.symlink_to(source.readlink(), target_is_directory=True)
            source.unlink()
        else:
            shutil.move(source, destination)


@contextmanager
def install_skills(
    harness: str,
    scope: str,
    cwd: Path,
    project: Path | None,
    source: Path,
    backup_root: Path,
    shared_source: Callable[[str], SharedSkillSource | None],
) -> Iterator[tuple[bool, list[str]]]:
    """Apply selected-scope changes and undo them if configuration installation fails."""
    source = source.resolve(strict=True)
    roots = skill_roots(harness, cwd, project)
    selected = roots[scope]
    all_roots = {client: skill_roots(client, cwd, project) for client in HARNESSES}
    primary = selected[0]
    managed = [primary / name for name in CURRENT_SKILLS]
    actions: dict[Path, Path | None] = {}
    notices = []
    for name in CURRENT_SKILLS:
        canonical = source / name
        expected = _tree(canonical)
        if _link(canonical):
            raise ValueError(f"canonical skill {canonical} must be a directory in its source")
        for root in dict.fromkeys((*selected, *roots["user"], *roots["project"])):
            path = root / name
            state, detail = _status(path, canonical, expected)
            if root not in selected:
                if state not in {"current", "missing skill"}:
                    notices.append(f"skill {state} in the other scope: {path} ({detail})")
                continue
            retarget = False
            if state == "other-checkout link":
                sharing = [
                    client
                    for client, locations in all_roots.items()
                    if client != harness and any(root in group for group in locations.values())
                ]
                sources = {
                    client: resolved
                    for client in sharing
                    if (resolved := shared_source(client)) is not None
                }
                disagreeing = {
                    client: resolved
                    for client, resolved in sources.items()
                    if resolved.path is None
                    or (resolved.path / name).resolve(strict=False) != canonical
                }
                if disagreeing:
                    expected_by = "; ".join(
                        f"{client} expects an unresolved source ({resolved.reason})"
                        if resolved.path is None
                        else f"{client} expects {resolved.path / name}"
                        + (f" from its {resolved.scope}-scope entry" if resolved.scope else "")
                        for client, resolved in sources.items()
                    )
                    first = next(iter(disagreeing))
                    chosen = disagreeing[first]
                    if chosen.path is None:
                        next_step = f"fix {first}'s robomate entry so it resolves"
                    elif (
                        chosen.scope in {"user", "project"}
                        and chosen.scope == chosen.effective_scope
                    ):
                        next_step = (
                            f"run robomate uninstall {first} --scope {chosen.scope}, then "
                            f"robomate install {first} --scope {chosen.scope}"
                        )
                    else:
                        next_step = (
                            f"update the robomate entry at "
                            f"{chosen.effective_entry or chosen.entry} so it uses "
                            f"{canonical.parent}"
                        )
                    raise ValueError(
                        f"{path} is shared by {harness} and {', '.join(sources)} and "
                        f"points to {_link_target(path)}; {harness} expects {canonical}; "
                        f"{expected_by}; {next_step}"
                    )
                retarget = bool(sources)
                if retarget:
                    notices.append(
                        f"skill retargeted: {path} → {canonical} (also serves {', '.join(sources)})"
                    )
            if state != "current" and (root == primary or retarget or state != "missing skill"):
                actions[path] = canonical if root == primary or retarget else None
    for root in selected:
        for name in RETIRED_SKILLS:
            path = root / name
            if _present(path):
                actions[path] = None
    for root in set((*roots["user"], *roots["project"])) - set(selected):
        for name in RETIRED_SKILLS:
            if _present(root / name):
                notices.append(f"retired skill in the other scope: {root / name}")

    exclusions = None
    if scope == "project":
        assert project is not None
        exclusions = _project_exclusions(project, list(dict.fromkeys([*managed, *actions])))
    backup_root = backup_root.resolve()
    if any(
        backup_root.is_relative_to(root)
        for locations in all_roots.values()
        for group in locations.values()
        for root in group
    ):
        raise ValueError(f"skill backup root {backup_root} is inside a discovery root")

    backup = None
    backups: dict[Path, Path] = {}
    created = []
    previous_exclude = None
    try:
        for path, replacement in actions.items():
            if _present(path):
                if backup is None:
                    backup_root.mkdir(parents=True, exist_ok=True)
                    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                    backup = Path(tempfile.mkdtemp(prefix=f"skills-{stamp}-", dir=backup_root))
                saved = backup / str(len(backups)) / path.name
                saved.parent.mkdir()
                _move(path, saved)
                backups[path] = saved
                notices.append(f"skill backup: {path} → {saved}")
            if replacement is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                created.append(path)
                try:
                    _create_link(replacement, path)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    notices.append(f"skill link failed for {path}: {exc}; copying {replacement}")
                    if _present(path):
                        _remove(path)
                    shutil.copytree(replacement, path)
        if exclusions is not None:
            exclude, additions = exclusions
            if additions:
                exclude.parent.mkdir(parents=True, exist_ok=True)
                with exclude.open("ab+") as stream:
                    stream.seek(0)
                    previous_exclude = stream.read()
                    if previous_exclude and not previous_exclude.endswith(b"\n"):
                        stream.write(b"\n")
                    stream.write(additions)
        yield bool(actions), notices
    except BaseException:
        if exclusions is not None and previous_exclude is not None:
            exclusions[0].write_bytes(previous_exclude)
        for path in reversed(created):
            if _present(path):
                _remove(path)
        for path, saved in reversed(list(backups.items())):
            _move(saved, path)
        raise


def _link_target(path: Path) -> Path:
    raw = os.readlink(path)
    if sys.platform == "win32":
        raw = raw.removeprefix("\\\\?\\")
    target = Path(raw)
    if not target.is_absolute():
        target = path.parent / target
    return target.resolve(strict=False)


def _is_robomate_checkout(root: Path) -> bool:
    return (root / "uv.lock").is_file() and (
        (root / "packages/worker_mcp/src/worker_mcp/main.py").is_file()
        or (root / "packages/cli/src/robomate/__init__.py").is_file()
    )


def _is_robomate_skill_link(
    path: Path,
    name: str,
    *,
    known_skills_dir: Path | None,
    known_checkouts: set[Path],
) -> tuple[bool, Path]:
    target = _link_target(path)
    if known_skills_dir is not None and target == (known_skills_dir / name).resolve(strict=False):
        return True, target
    if target.name == name and target.parent.name == "skills":
        parent = target.parent.parent
        if parent.name == "robomate_assets":
            return True, target
        if target.exists():
            if _is_robomate_checkout(parent):
                return True, target
        elif parent in known_checkouts or "robomate" in parent.name.lower():
            return True, target
    return False, target


def _matches_known_skill_copy(path: Path, name: str, known_skills_dir: Path | None) -> bool:
    if known_skills_dir is None:
        return False
    canonical = known_skills_dir / name
    if not canonical.is_dir():
        return False
    try:
        return _tree(path) == _tree(canonical)
    except (OSError, ValueError):
        return False


def plan_uninstall_skills(
    harness: str,
    scope: str,
    cwd: Path,
    project: Path | None,
    *,
    known_skills_dir: Path | None,
    known_checkouts: set[Path],
    configured: Callable[[str], bool] | None = None,
) -> tuple[list[Path], list[tuple[Path, str]], list[tuple[Path, str]]]:
    """Classify discovered robomate skill paths into removable, kept-shared, and left-alone."""
    roots = skill_roots(harness, cwd, project)[scope]
    all_roots = (
        {client: skill_roots(client, cwd, project)[scope] for client in HARNESSES}
        if configured is not None
        else {}
    )
    to_remove: list[Path] = []
    kept_shared: list[tuple[Path, str]] = []
    left_alone: list[tuple[Path, str]] = []
    for root in roots:
        sharing = (
            [
                client
                for client, client_roots in all_roots.items()
                if client != harness and root in client_roots and configured(client)
            ]
            if configured is not None
            else []
        )
        for name in ALL_SKILLS:
            path = root / name
            if not _present(path):
                continue
            if _link(path):
                is_ours, target = _is_robomate_skill_link(
                    path,
                    name,
                    known_skills_dir=known_skills_dir,
                    known_checkouts=known_checkouts,
                )
                if not is_ours:
                    left_alone.append((path, f"link points outside robomate ({target})"))
                    continue
            elif not _matches_known_skill_copy(path, name, known_skills_dir):
                left_alone.append((path, "does not match a known robomate skill"))
                continue
            if sharing and name in CURRENT_SKILLS:
                kept_shared.append((path, f"shared with configured harness: {', '.join(sharing)}"))
            else:
                to_remove.append(path)
    return to_remove, kept_shared, left_alone


@contextmanager
def uninstall_skills(
    to_remove: list[Path],
    backup_root: Path,
) -> Iterator[list[tuple[Path, Path]]]:
    """Back up and remove planned skills, rolling back if a later write fails."""
    backup: Path | None = None
    backups: dict[Path, Path] = {}
    try:
        for path in to_remove:
            if not _present(path):
                continue
            if backup is None:
                backup_root.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                backup = Path(
                    tempfile.mkdtemp(prefix=f"skills-uninstall-{stamp}-", dir=backup_root)
                )
            saved = backup / str(len(backups)) / path.name
            saved.parent.mkdir()
            _move(path, saved)
            backups[path] = saved
        yield list(backups.items())
    except BaseException:
        for path, saved in reversed(list(backups.items())):
            _move(saved, path)
        raise


def plan_exclude_removal(
    harness: str,
    cwd: Path,
    project: Path,
    *,
    kept_paths: set[Path],
) -> tuple[Snapshot, bytes] | None:
    """Plan removal of installer-added skill patterns from Git local info/exclude."""
    roots = skill_roots(harness, cwd, project)["project"]
    patterns: set[bytes] = set()
    for root in roots:
        if not root.is_relative_to(project):
            continue
        for name in ALL_SKILLS:
            path = root / name
            if path in kept_paths:
                continue
            patterns.add(_exclude_pattern(path.relative_to(project).as_posix()))
    if not patterns:
        return None
    exclude = project / _git(project, "rev-parse", "--git-path", "info/exclude").strip()
    if not exclude.exists():
        return None
    snapshot = Snapshot.read(exclude)
    assert snapshot.original is not None
    lines = snapshot.original.splitlines(keepends=True)
    kept = [line for line in lines if line.rstrip(b"\r\n") not in patterns]
    if len(kept) == len(lines):
        return None
    return snapshot, b"".join(kept)
