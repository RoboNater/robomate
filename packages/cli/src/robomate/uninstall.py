"""Remove robomate MCP entries, approvals, skills, join rules, and git excludes."""

from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Any

from worker_mcp.install_probe import source_identity

from .install import (
    _ALWAYS_ON,
    _ALWAYS_ON_HARNESSES,
    _RULE_END,
    _RULE_START,
    _backup_root,
    _command,
    _config_conflict,
    _flat_cline_entry,
    _legacy_source,
    _names,
    _pinned_executable,
    _project_file,
    _rule_path,
)
from .install_skills import (
    _present,
    plan_exclude_removal,
    plan_uninstall_skills,
    uninstall_skills,
)
from .mcp_config_files import Settings, Snapshot, apply_updates
from .mcp_discovery import (
    CODEX_SERVERS,
    HARNESSES,
    MCP_SERVERS,
    OPENCODE_V1,
    OPENCODE_V2,
    get_node,
    git_project,
    home_dir,
    user_paths,
)


def _scope_config_paths(harness: str, scope: str, project: Path | None) -> list[Path]:
    if scope == "user":
        return user_paths(harness)
    if project is None:
        return []
    match harness:
        case "claude-code":
            return [project / ".mcp.json"]
        case "codex":
            return [project / ".codex/config.toml"]
        case "opencode":
            return [project / "opencode.json", project / "opencode.jsonc"]
        case "antigravity":
            return [project / ".agents/mcp_config.json"]
        case "devin":
            return [project / ".devin/mcp_config.json"]
        case "cline":
            return []
        case _:
            return []


def _key_paths(harness: str) -> tuple[tuple[str, ...], ...]:
    if harness == "opencode":
        return (OPENCODE_V2, OPENCODE_V1)
    if harness == "codex":
        return (CODEX_SERVERS,)
    return (MCP_SERVERS,)


def _delete_path(config: Settings, keys: tuple[str, ...]) -> None:
    parents: list[tuple[Settings, str]] = []
    node: Any = config
    for key in keys[:-1]:
        parents.append((node, key))
        node = node[key]
    del node[keys[-1]]
    for parent, key in reversed(parents):
        if isinstance(parent.get(key), dict) and not parent[key]:
            del parent[key]
        else:
            break


def _extract_known_checkout(harness: str, entry: Settings) -> Path | None:
    command = _command(entry)
    if not command:
        return None
    if legacy := _legacy_source(command, harness):
        return legacy
    if (
        (pinned := _pinned_executable(command, harness))
        and pinned.parent.name in {"bin", "Scripts"}
        and pinned.parent.parent.name == ".venv"
    ):
        return pinned.parent.parent.parent
    return None


def _claude_approval_paths(scope: str, project: Path | None) -> list[Path]:
    if scope == "user":
        user_config = user_paths("claude-code")[0]
        return [home_dir("CLAUDE_CONFIG_DIR", user_config.parent / ".claude") / "settings.json"]
    if project is None:
        return []
    return [project / ".claude/settings.local.json", project / ".claude/settings.json"]


def _rule_targets(
    harness: str, scope: str, project: Path | None, config_paths: list[Path]
) -> list[Path]:
    if harness == "cline":
        base = Path.home() if scope == "user" else None
    else:
        base = config_paths[0] if config_paths else None
    path = _rule_path(harness, base, project, scope) if base else None
    targets = [path] if path else []
    if path and harness == "devin" and scope == "user":
        # Earlier installs wrote the rule here, where Devin doesn't read it.
        targets.append(path.parent / "rules/robomate.md")
    return targets


def _remove_rule_block(text: str, harness: str, filename: str) -> str | None:
    start = text.index(_RULE_START)
    end = text.index(_RULE_END) + len(_RULE_END)
    if text[end : end + 2] == "\r\n":
        end += 2
    elif text[end : end + 1] == "\n":
        end += 1
    before = text[:start]
    after = text[end:]
    if not after:
        if before.endswith("\r\n\r\n"):
            before = before[:-2]
        elif before.endswith("\n\n"):
            before = before[:-1]
        combined = before
    else:
        if before.endswith("\r\n\r\n") and after.startswith("\r\n"):
            after = after[2:]
        elif before.endswith("\n\n") and after.startswith("\n"):
            after = after[1:]
        combined = before + after
    stripped = combined.strip()
    own_file = filename == "robomate.md" and harness in _ALWAYS_ON_HARNESSES
    if own_file and stripped.replace("\r\n", "\n") == "\n".join(_ALWAYS_ON):
        return None
    if not stripped:
        return None
    return combined


def _known_skills_dir() -> Path | None:
    skills = source_identity().get("skills")
    if isinstance(skills, str):
        path = Path(skills)
        if path.is_dir():
            return path.resolve()
    return None


def _is_harness_configured(client: str, scope: str, project: Path | None) -> bool:
    try:
        paths = _scope_config_paths(client, scope, project)
    except (OSError, ValueError):
        return True
    for config_path in paths:
        if not _present(config_path):
            continue
        try:
            resolved = _project_file(config_path, project, scope)
            config = Snapshot.read(resolved).config()
            if any(get_node(config, keys) is not None for keys in _key_paths(client)):
                return True
        except (OSError, ValueError):
            return True
    return False


def _uninstall_harness(
    harness: str,
    *,
    scope: str,
    cwd: Path,
    project: Path | None,
    dry_run: bool,
    excluded_clients: set[str],
) -> int:
    updates: list[tuple[Snapshot, bytes | None]] = []
    removed: list[str] = []
    left_alone: list[tuple[Path, str]] = []
    errors: list[str] = []
    known_checkouts: set[Path] = set()

    try:
        config_paths = _scope_config_paths(harness, scope, project)
    except (OSError, ValueError) as exc:
        errors.append(str(exc))
        config_paths = []

    # 1. MCP entries (including embedded approvals like Codex tools.* and Cline autoApprove)
    for config_path in config_paths:
        if not _present(config_path):
            continue
        try:
            resolved = _project_file(config_path, project, scope)
            snapshot = Snapshot.read(resolved)
            config = snapshot.config()
        except (OSError, ValueError) as exc:
            errors.append(f"{config_path}: {exc}")
            continue
        desired = copy.deepcopy(config)
        removed_from_file = False
        for keys in _key_paths(harness):
            try:
                entry = get_node(desired, keys)
            except ValueError as exc:
                errors.append(f"{resolved}: {exc}")
                continue
            if entry is None:
                continue
            if not isinstance(entry, dict):
                left_alone.append((resolved, f"{'.'.join(keys)} is not an object"))
                continue
            if harness == "cline":
                entry = _flat_cline_entry(entry)
            if conflict := _config_conflict(harness, entry):
                left_alone.append((resolved, conflict))
                continue
            if checkout := _extract_known_checkout(harness, entry):
                known_checkouts.add(checkout)
            _delete_path(desired, keys)
            removed_from_file = True
        if removed_from_file:
            try:
                updated = snapshot.update(desired)
            except (OSError, ValueError) as exc:
                errors.append(f"{resolved}: {exc}")
            else:
                updates.append((snapshot, updated))
                removed.append(f"MCP entry: {resolved}")

    # 2. Separate approval entries (Claude Code enabledMcpjsonServers)
    if harness == "claude-code":
        for approval_path in _claude_approval_paths(scope, project):
            if not _present(approval_path):
                continue
            try:
                resolved = _project_file(approval_path, project, scope)
                snapshot = Snapshot.read(resolved)
                config = snapshot.config()
                enabled = _names(config, "enabledMcpjsonServers")
            except (OSError, ValueError) as exc:
                errors.append(f"{approval_path}: {exc}")
                continue
            if "robomate" not in enabled:
                continue
            desired = copy.deepcopy(config)
            remaining = [name for name in desired["enabledMcpjsonServers"] if name != "robomate"]
            if remaining:
                desired["enabledMcpjsonServers"] = remaining
            else:
                del desired["enabledMcpjsonServers"]
            try:
                updated = snapshot.update(desired)
            except (OSError, ValueError) as exc:
                errors.append(f"{resolved}: {exc}")
            else:
                updates.append((snapshot, updated))
                removed.append(f"approval: {resolved}")

    # 3. Join rule (--with-rules)
    for rule_path in filter(_present, _rule_targets(harness, scope, project, config_paths)):
        try:
            resolved = _project_file(rule_path, project, scope)
            snapshot = Snapshot.read(resolved)
            text = snapshot.text()
        except (OSError, ValueError) as exc:
            errors.append(f"{rule_path}: {exc}")
        else:
            start_count = text.count(_RULE_START)
            end_count = text.count(_RULE_END)
            if start_count != end_count or start_count > 1:
                left_alone.append((resolved, "mismatched robomate rule markers"))
            elif start_count == 0:
                if resolved.name == "robomate.md" and text.strip():
                    left_alone.append((resolved, "unmanaged rule file"))
            elif text.index(_RULE_START) > text.index(_RULE_END):
                left_alone.append((resolved, "out-of-order robomate rule markers"))
            else:
                remaining_text = _remove_rule_block(text, harness, resolved.name)
                new_bytes = None if remaining_text is None else snapshot.encode(remaining_text)
                updates.append((snapshot, new_bytes))
                removed.append(f"join rule: {resolved}")

    # 4. Skills (current + retired)
    def _other_configured(client: str) -> bool:
        return client not in excluded_clients and _is_harness_configured(client, scope, project)

    skills_to_remove, kept_shared_skills, left_alone_skills = plan_uninstall_skills(
        harness,
        scope,
        cwd,
        project,
        known_skills_dir=_known_skills_dir(),
        known_checkouts=known_checkouts,
        configured=_other_configured,
    )
    left_alone.extend(left_alone_skills)
    for skill_path in skills_to_remove:
        removed.append(f"skill: {skill_path}")

    # 5. Git local excludes (project scope)
    if scope == "project" and project is not None:
        kept_skill_paths = {path for path, _ in (*left_alone_skills, *kept_shared_skills)}
        try:
            exclude_update = plan_exclude_removal(
                harness, cwd, project, kept_paths=kept_skill_paths
            )
        except (OSError, ValueError) as exc:
            errors.append(f"git excludes: {exc}")
        else:
            if exclude_update is not None:
                updates.append(exclude_update)
                removed.append(f"git excludes: {exclude_update[0].path}")

    # 6. Apply changes (unless dry-run)
    backups: list[Path] = []
    if not dry_run and (updates or skills_to_remove):
        backup_root = _backup_root()
        try:
            with uninstall_skills(skills_to_remove, backup_root) as skill_backups:
                file_backups = apply_updates(
                    updates,
                    backup_root,
                    shareable=set(),
                    backup_prefix="uninstall-",
                )
            backups.extend(file_backups)
            backups.extend(saved for _, saved in skill_backups)
        except (OSError, ValueError) as exc:
            errors.append(f"failed to apply changes: {exc}")
            removed.clear()

    # 7. Print summary and return exit code
    verb = "would remove" if dry_run else "removed"
    if errors and removed:
        status_text = f"{verb} with errors"
    elif errors:
        status_text = "error"
    elif left_alone and removed:
        status_text = f"{verb} (some items left alone)"
    elif left_alone:
        status_text = "left alone"
    elif removed:
        status_text = verb
    else:
        status_text = "nothing to remove"

    print(f"{harness} ({scope}): {status_text}")
    for item in removed:
        print(f"  {verb} {item}")
    for path, reason in kept_shared_skills:
        print(f"  kept skill: {path} ({reason})")
    for path, reason in left_alone:
        print(f"  left alone: {path} ({reason})")
    for error in errors:
        print(f"  error: {error}")
    for backup in backups:
        print(f"  backup: {backup}")

    if errors:
        return 2
    if left_alone:
        return 1
    return 0


def run_uninstall(
    harness: str | None,
    *,
    all_harnesses: bool,
    scope: str,
    dry_run: bool,
) -> int:
    cwd = Path.cwd().resolve()
    project = git_project(cwd)
    if scope == "project" and project is None:
        print("robomate: --scope project requires a Git worktree", file=sys.stderr)
        return 2
    targets: tuple[str, ...] = tuple(HARNESSES) if all_harnesses else (harness or "",)
    excluded_clients = set(targets)
    status = 0
    for client in targets:
        code = _uninstall_harness(
            client,
            scope=scope,
            cwd=cwd,
            project=project,
            dry_run=dry_run,
            excluded_clients=excluded_clients,
        )
        status = max(status, code)
    return status
