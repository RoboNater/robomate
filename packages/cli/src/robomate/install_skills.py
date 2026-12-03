"""Discover, audit and install the skill directories managed by robomate."""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .mcp_discovery import HARNESSES, home_dir, opencode_home, user_paths

CURRENT_SKILLS = ("worker", "alice-orchestrator")
RETIRED_SKILLS = ("alice-relay",)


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


def audit_skills(harness: str, cwd: Path, project: Path | None, source: Path) -> bool:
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
            print(f"  skill {state}: {path}" + (f" ({detail})" if detail else ""))
            ok = ok and state == "current"
        if not found:
            print(f"  missing skill: {name} (searched {', '.join(map(str, effective))})")
            ok = False
    for root in effective:
        for name in RETIRED_SKILLS:
            if _present(root / name):
                print(f"  retired skill: {root / name}")
                ok = False
    return ok


def _git(project: Path, *args: str) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(project), *args],
            capture_output=True,
            encoding="utf-8",
            check=True,
            timeout=10,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"cannot check project skill paths: {exc.stderr.strip()}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError("timed out checking project skill paths") from exc


def _project_exclusions(project: Path, paths: list[Path]) -> tuple[Path, bytes]:
    relative = []
    for path in paths:
        if not path.parent.is_relative_to(project):
            raise ValueError(f"{path.parent} resolves outside the current project")
        relative.append(path.relative_to(project).as_posix())
    if tracked := _git(project, "--literal-pathspecs", "ls-files", "--", *relative):
        raise ValueError(f"tracked skill conflict: {tracked.strip()}")
    exclude = project / _git(project, "rev-parse", "--git-path", "info/exclude").strip()
    patterns = [
        "/" + "".join("\\" + char if char in "\\*?[] " else char for char in name)
        for name in relative
    ]
    existing = exclude.read_bytes() if exclude.exists() else b""
    lines = existing.splitlines()
    additions = [pattern.encode("utf-8") for pattern in patterns if pattern.encode() not in lines]
    return exclude, b"\n".join(additions) + b"\n" if additions else b""


def _create_link(source: Path, destination: Path) -> None:
    if os.name != "nt":
        destination.symlink_to(source, target_is_directory=True)
        return
    import _winapi

    _winapi.CreateJunction(str(source), str(destination))  # type: ignore[attr-defined]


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
    configured: Callable[[str], bool],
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
            if state == "other-checkout link":
                shared = [
                    client
                    for client, locations in all_roots.items()
                    if client != harness
                    and any(root in group for group in locations.values())
                    and configured(client)
                ]
                if shared:
                    raise ValueError(
                        f"{path} is shared by {harness} and {', '.join(shared)} and {detail}; "
                        "select a common source or fix the conflicting scope"
                    )
            if state != "current" and (root == primary or state != "missing skill"):
                actions[path] = canonical if root == primary else None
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
