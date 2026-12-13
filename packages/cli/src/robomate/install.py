"""Install and audit one portable robomate server in a supported MCP client."""

from __future__ import annotations

import copy
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
from agent_hub_common.launch_env import harness_path
from agent_hub_common.waits import CLIENT_TIMEOUT_S, harness_profile
from worker_mcp.install_probe import source_identity
from worker_mcp.tools import create_worker_mcp

from .install_skills import SharedSkillSource, audit_skills, install_skills
from .mcp_config_files import Settings, Snapshot, apply_updates, newline
from .mcp_discovery import (
    HARNESSES,
    OPENCODE_V1,
    OPENCODE_V2,
    Location,
    bridge_path_remedy,
    get_node,
    git_project,
    home_dir,
    locations,
    supported_scopes,
    version_for,
)
from .mcp_probe import Catalog, ProbeError, probe
from .mcp_timeouts import BUDGET_KEY as _BUDGET
from .mcp_timeouts import timeout_problems

_RULE = "When asked to join robomate, use the configured robomate MCP join tool."
_RULE_START = "<!-- robomate:begin -->"
_RULE_END = "<!-- robomate:end -->"
_CODEX_STARTUP_S = 120
_CLINE_TIMEOUT_S = 120


@dataclass(frozen=True)
class ConfigEntry:
    location: Location
    config: Settings
    entry: Any
    old_keys: tuple[str, ...] | None = None
    error: str | None = None


def _read(location: Location, harness: str) -> ConfigEntry:
    try:
        config = location.config()
        entry = get_node(config, location.keys)
        if harness == "opencode":
            alternate = OPENCODE_V1 if location.keys == OPENCODE_V2 else OPENCODE_V2
            old = get_node(config, alternate)
            if old is not None and entry is not None:
                raise ValueError("both OpenCode 1.x and 2.x define robomate in this source")
            if old is not None:
                return ConfigEntry(location, config, old, alternate)
        return ConfigEntry(location, config, entry)
    except (OSError, ValueError) as exc:
        return ConfigEntry(location, {}, None, error=str(exc))


def _argv(harness: str) -> list[str]:
    return ["robomate", "mcp", "--harness", harness]


def _command(entry: Settings) -> list[str] | None:
    command = entry.get("command")
    if isinstance(command, str) and isinstance(entry.get("args", []), list):
        command = [command, *entry.get("args", [])]
    if isinstance(command, list) and command and all(isinstance(arg, str) for arg in command):
        return command
    return None


def _legacy_source(command: list[str], harness: str) -> Path | None:
    if (
        len(command) == 9
        and Path(command[0]).name.lower() in {"uv", "uv.exe"}
        and command[1:4] == ["run", "--locked", "--project"]
        and command[5:] == _argv(harness)
    ):
        path = Path(command[4]).expanduser()
        if path.is_absolute():
            return path.resolve()
    return None


def _pinned_executable(command: list[str], harness: str) -> Path | None:
    if len(command) != 4 or command[1:] != _argv(harness)[1:]:
        return None
    path = Path(command[0]).expanduser()
    if path.is_absolute() and path.stem.lower() == "robomate":
        return path.resolve()
    return None


async def _local_schemas() -> dict[str, dict[str, Any]]:
    async def unavailable() -> Any:
        raise RuntimeError("catalog inspection does not use a hub")

    server = create_worker_mcp(unavailable, server_name="robomate", include_orchestrator=True)
    return {tool.name: tool.inputSchema for tool in await server.list_tools()}


def _same_catalog(actual: Catalog) -> bool:
    return actual.schemas == anyio.run(_local_schemas)


def _probe_path(harness: str, cwd: Path, expected: Path | None) -> tuple[Path, Catalog]:
    path, uncertainty = harness_path(os.environ)
    path = os.defpath if path is None else path
    executable = shutil.which("robomate", path=path)
    if executable is None:
        detail = f" ({uncertainty})" if uncertainty else ""
        raise ValueError(
            f"robomate is missing from the harness PATH{detail}; {bridge_path_remedy(expected)}"
        )
    if uncertainty:
        print(f"warning: {uncertainty}. Using the remaining harness PATH.", file=sys.stderr)
    executable_path = Path(executable).absolute()
    catalog = probe([str(executable_path), *_argv(harness)[1:]], cwd, path=path)
    if catalog.server.get("name") != "robomate" or not catalog.source:
        raise ProbeError(
            f"{executable_path} did not identify a robomate source; {bridge_path_remedy(expected)}"
        )
    return executable_path, catalog


def _source_detail(catalog: Catalog) -> str:
    source = catalog.source
    path = source.get("checkout") or source.get("installation") or "Git tool install"
    version = source.get("version", "unknown")
    revision = source.get("revision", "revision unavailable")
    return f"{path}, version {version}, {revision}"


def _source_problem(catalog: Catalog, expected: Path | None, local: dict[str, str]) -> str | None:
    if problem := catalog.source.get("problem"):
        return str(problem)
    if expected is not None and (
        not isinstance(catalog.source.get("checkout"), str)
        or Path(catalog.source["checkout"]).resolve() != expected
    ):
        return (
            f"PATH resolves to {_source_detail(catalog)}, expected {expected}. "
            f"{bridge_path_remedy(expected)}"
        )
    if expected is None and catalog.source != local:
        return (
            f"PATH resolves to {_source_detail(catalog)}, expected the running robomate "
            f"installation. {bridge_path_remedy(None)}"
        )
    if (expected is None or local.get("checkout") == str(expected)) and not _same_catalog(catalog):
        return (
            "PATH resolves to a different tool catalog or input schema; "
            f"{bridge_path_remedy(expected)}"
        )
    return None


def _object(parent: Settings, key: str) -> Settings:
    value = parent.setdefault(key, {})
    if not isinstance(value, dict):
        raise ValueError(f"{key} must be an object")
    return value


def _env_key(harness: str) -> str:
    return "environment" if harness == "opencode" else "env"


def _config_conflict(harness: str, entry: Settings) -> str | None:
    env = entry.get(_env_key(harness), {})
    if (
        any(key in entry for key in ("url", "serverUrl", "httpUrl", "cwd"))
        or bool(entry.get("env_vars"))
        or not isinstance(env, dict)
        or set(env) - {_BUDGET}
    ):
        return "existing server uses its own transport, working directory, or environment"
    command = _command(entry)
    if command == _argv(harness) or (
        command and (_legacy_source(command, harness) or _pinned_executable(command, harness))
    ):
        return None
    # Allow implicit Codex parent tables with approvals for a server not yet installed.
    if harness == "codex" and "command" not in entry and "args" not in entry:
        return None
    return "existing server command is neither the portable entry nor a recognized legacy setup"


def _server(harness: str, major: int, before: Settings, tools: dict[str, Any]) -> Settings:
    entry = copy.deepcopy(before)
    argv = _argv(harness)
    profile = harness_profile(harness)
    assert profile is not None
    timeout = profile.timeout
    if timeout is not None:
        raw_budget = CLIENT_TIMEOUT_S * timeout.units_per_second
        if harness == "opencode" and major == 2:
            timeouts = entry.get(timeout.field)
            if not isinstance(timeouts, dict):
                timeouts = {}
            entry[timeout.field] = {
                **timeouts,
                **dict.fromkeys(timeout.subfields, raw_budget),
            }
        else:
            entry[timeout.field] = raw_budget
        _object(entry, _env_key(harness))[_BUDGET] = str(CLIENT_TIMEOUT_S)
    elif _BUDGET in entry.get("env", {}):
        # These clients keep the conservative fallback while holds are unmeasured.
        del entry["env"][_BUDGET]
    if harness == "opencode":
        entry.update(type="local", command=argv)
        if major == 2:
            enabled = entry.pop("enabled", True)
            entry.setdefault("disabled", enabled is False)
            entry["codemode"] = False
        else:
            disabled = entry.pop("disabled", False)
            entry.setdefault("enabled", disabled is not True)
            entry.pop("codemode", None)
    else:
        entry.update(command=argv[0], args=argv[1:])
        if harness == "claude-code":
            entry["type"] = "stdio"
        elif harness == "codex":
            entry["startup_timeout_sec"] = _CODEX_STARTUP_S
            existing = _object(entry, "tools")
            for name in list(existing):
                table = _object(existing, name)
                if name not in tools and table.get("approval_mode") == "approve":
                    del table["approval_mode"]
                    if not table:
                        del existing[name]
            if entry.get("default_tools_approval_mode", "approve") == "approve":
                for name in sorted(tools):
                    _object(existing, name).setdefault("approval_mode", "approve")
        elif harness == "cline":
            entry.setdefault("timeout", _CLINE_TIMEOUT_S)
            entry.setdefault("autoApprove", sorted(tools))
    return entry


def _names(table: Settings, key: str) -> set[str]:
    values = table.get(key, [])
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError(f"{key} must be an array of names")
    return set(values)


def _codex_tool_settings(entry: Settings) -> dict[str, Settings]:
    tools = entry.get("tools", {})
    if not isinstance(tools, dict) or any(not isinstance(tool, dict) for tool in tools.values()):
        raise ValueError("Codex robomate tools must be a table of per-tool settings")
    return tools


def _exposure_limits(entry: Settings, tools: dict[str, Any]) -> bool:
    for allow, deny in (("enabled_tools", "disabled_tools"), ("enabledTools", "disabledTools")):
        if (allow in entry and _names(entry, allow) != tools.keys()) or _names(entry, deny):
            return True
    return False


def _limits(harness: str, entry: Settings, tools: dict[str, Any]) -> list[str]:
    details = []
    if entry.get("enabled") is False or entry.get("disabled") is True:
        details.append("server disabled by client config")
    if _exposure_limits(entry, tools):
        details.append("configured tool exposure limits")
    if harness == "codex":
        approvals = _codex_tool_settings(entry)
        missing = sum(approvals.get(name, {}).get("approval_mode") != "approve" for name in tools)
        if missing:
            details.append(f"{missing} tools lack explicit approval")
    if harness == "cline" and _names(entry, "autoApprove") != tools.keys():
        details.append("configured autoApprove differs from the tool catalog")
    return details


def _has_restrictions(harness: str, entry: Settings, tools: dict[str, Any]) -> bool:
    if entry.get("enabled") is False or entry.get("disabled") is True:
        return True
    if _exposure_limits(entry, tools):
        return True
    return harness == "codex" and (
        entry.get("default_tools_approval_mode", "approve") != "approve"
        or any(
            table.get("approval_mode", "approve") != "approve"
            for table in _codex_tool_settings(entry).values()
        )
    )


def _project_file(path: Path, project: Path | None, scope: str) -> Path:
    if path.is_symlink() and not path.exists():
        raise ValueError(f"{path} is a broken symbolic link")
    target = path.resolve()
    if scope == "project" and project is not None and not target.is_relative_to(project):
        raise ValueError(f"{path} resolves outside the current project")
    return target


def _claude_approval(
    project: Path, user_config: Path
) -> tuple[str, tuple[Snapshot, bytes] | None, bool]:
    paths = [
        home_dir("CLAUDE_CONFIG_DIR", user_config.parent / ".claude") / "settings.json",
        project / ".claude/settings.json",
        project / ".claude/settings.local.json",
    ]
    local = Snapshot.read(_project_file(paths[-1], project, "project"))
    configs = [Snapshot.read(path).config() for path in paths[:-1]] + [local.config()]
    if any("robomate" in _names(config, "disabledMcpjsonServers") for config in configs):
        return "project server denied in Claude settings", None, False
    approvals = [
        "robomate" in _names(config, "enabledMcpjsonServers")
        or config.get("enableAllProjectMcpServers") is True
        for config in configs
    ]
    if any(approvals):
        return "named project server approved in Claude settings", None, not approvals[0]
    config = configs[-1]
    config.setdefault("enabledMcpjsonServers", []).append("robomate")
    return (
        "named project server approval added to local Claude settings",
        (local, local.update(config)),
        True,
    )


def _claude_trusted(user_config: Path, project: Path) -> bool:
    # Claude stores this decision in its user state, alongside local servers.
    projects = _object(Snapshot.read(user_config).config(), "projects")
    for directory in (project, *project.parents):
        project_state = projects.get(directory.as_posix(), {})
        if isinstance(project_state, dict) and project_state.get("hasTrustDialogAccepted") is True:
            return True
    return False


def _rule_path(harness: str, path: Path, project: Path | None, scope: str) -> Path | None:
    parent = path.parent
    if harness == "claude-code":
        parent = (
            (project / ".claude")
            if scope == "project" and project
            else (home_dir("CLAUDE_CONFIG_DIR", parent / ".claude"))
        )
        return parent / "rules/robomate.md"
    if harness in {"codex", "opencode"}:
        return (project if scope == "project" and project else parent) / "AGENTS.md"
    if harness in {"antigravity", "devin"}:
        return parent / "rules/robomate.md"
    if harness == "cline":
        return Path.home() / "Documents/Cline/Rules/robomate.md"
    return None


def _rule_update(path: Path, harness: str) -> tuple[Snapshot, bytes]:
    rule = Snapshot.read(path)
    text = rule.text()
    nl = newline(text)
    paragraph = nl.join((_RULE_START, _RULE, _RULE_END)) + nl
    if text.count(_RULE_START) != text.count(_RULE_END) or text.count(_RULE_START) > 1:
        raise ValueError(f"{path} has mismatched robomate rule markers")
    if _RULE_START in text:
        pattern = re.escape(_RULE_START) + r".*?" + re.escape(_RULE_END) + r"(?:\r?\n)?"
        text, replaced = re.subn(pattern, lambda _: paragraph, text, count=1, flags=re.DOTALL)
        if not replaced:
            raise ValueError(f"{path} has out-of-order robomate rule markers")
    elif path.name == "robomate.md":
        if text.strip():
            raise ValueError(f"{path} is an unmanaged rule; select a different scope or move it")
        frontmatter = (
            nl.join(("---", "trigger: always_on", "---", "")) if harness == "antigravity" else ""
        )
        text = frontmatter + paragraph
    else:
        if text and not text.endswith(nl * 2):
            text += nl if text.endswith(nl) else nl * 2
        text += paragraph
    return rule, rule.encode(text)


def _selected(entries: list[ConfigEntry], scope: str) -> ConfigEntry:
    candidates = [item for item in entries if item.location.writable_scope == scope]
    if not candidates:
        raise ValueError(
            f"{scope} is unavailable in this environment; check the config discovery settings"
        )
    for item in candidates:
        if item.error:
            raise ValueError(f"cannot read {item.location.description}: {item.error}")
    configured = [item for item in candidates if item.entry is not None]
    existing = [item for item in candidates if item.location.snapshot().original is not None]
    if len(configured) > 1:
        files = ", ".join(item.location.description for item in configured)
        raise ValueError(
            f"conflicting robomate entries in {files}; keep one in this scope and retry"
        )
    return configured[0] if configured else existing[-1] if existing else candidates[0]


def _check_shadowing(
    entries: list[ConfigEntry], selected: ConfigEntry, harness: str, tools: dict[str, Any]
) -> None:
    index = entries.index(selected)
    for item in entries[index + 1 :]:
        if (
            item.location.path == selected.location.path
            and item.location.keys == selected.location.keys
        ):
            continue
        if item.entry is not None or item.error:
            raise ValueError(
                f"{item.location.description} can shadow the {selected.location.description} "
                "robomate server; resolve that entry or select its scope explicitly"
            )
        if (
            harness == "claude-code"
            and item.location.label == "Claude managed MCP"
            and (item.location.snapshot().original is not None)
        ):
            raise ValueError(
                f"{item.location.description} controls Claude MCP; contact its administrator"
            )
    for item in entries[:index]:
        if isinstance(item.entry, dict) and (
            _has_restrictions(harness, item.entry, tools)
            or (harness in {"codex", "opencode"} and _config_conflict(harness, item.entry))
        ):
            raise ValueError(
                f"{item.location.description} has a restricted or conflicting robomate entry; "
                "update that scope explicitly before overriding it"
            )


def _config_update(
    selected: ConfigEntry, snapshot: Snapshot, entry: Settings
) -> tuple[Snapshot, bytes]:
    desired = copy.deepcopy(selected.config)
    parent = desired
    if selected.old_keys:
        old_parent = get_node(desired, selected.old_keys[:-1])
        del old_parent[selected.old_keys[-1]]
        if selected.old_keys == OPENCODE_V2 and not old_parent:
            del desired["mcp"]["servers"]
    for key in selected.location.keys[:-1]:
        parent = _object(parent, key)
    parent[selected.location.keys[-1]] = entry
    return snapshot, snapshot.update(desired)


def _backup_root() -> Path:
    home = Path.home()
    state = (
        home_dir("LOCALAPPDATA", home / "AppData/Local")
        if os.name == "nt"
        else (home_dir("XDG_STATE_HOME", home / ".local/state"))
    )
    if not state.is_absolute():
        state = home / (".local/state" if os.name != "nt" else "AppData/Local")
    return state / "robomate/install-backups"


def _codex_trusted(entries: list[ConfigEntry], project: Path) -> bool:
    for item in entries:
        # Trust decisions are user-owned; the project file cannot trust itself.
        if item.location.writable_scope == "user":
            projects = item.config.get("projects", {})
            for candidate in (project, *project.parents):
                for key in (str(candidate), candidate.as_posix()):
                    if key in projects:
                        return bool(projects[key].get("trust_level") == "trusted")
    return False


def _tier_status(harness: str, version: tuple[int, int, int] | None) -> str:
    version_text = "not detected" if version is None else ".".join(map(str, version))
    return f"{harness} {version_text} ({HARNESSES[harness].tier})"


def _timeout_report(harness: str, entry: Settings) -> str:
    profile = harness_profile(harness)
    timeout = profile.timeout if profile else None
    if timeout is None:
        settings = (
            f"timeout={entry.get('timeout', 'client default')}"
            if harness == "cline"
            else "client default"
        )
    else:
        value = entry.get(timeout.field, timeout.default)
        if timeout.subfields and isinstance(value, dict):
            settings = ", ".join(
                f"{name}={value.get(name, timeout.default)}" for name in timeout.subfields
            )
        else:
            settings = f"{timeout.field}={value}"
    env = entry.get(_env_key(harness), {})
    ad = env.get(_BUDGET, "100 s fallback") if isinstance(env, dict) else "invalid environment"
    return f"timeout {settings}; bridge budget {ad}"


def audit_install(
    harness: str, cwd: Path, project: Path | None, asserted: Path | None = None
) -> bool | None:
    """Readiness of a configured harness, or None when it is absent/unconfigured."""
    try:
        return _audit_config(harness, cwd, project, asserted)
    except ProbeError:
        raise
    except (OSError, ValueError) as exc:
        print(f"{harness}: unverified ({exc})")
        return False


def _merge_entries(lower: Any, higher: Any) -> Any:
    if isinstance(lower, dict) and isinstance(higher, dict):
        merged = dict(lower)
        for key, value in higher.items():
            merged[key] = _merge_entries(merged.get(key), value)
        return merged
    return higher


def _effective_entry(harness: str, layers: list[ConfigEntry]) -> Any:
    if harness not in {"codex", "opencode"}:
        return layers[-1].entry
    entry: Any = None
    for layer in layers:
        entry = _merge_entries(entry, layer.entry)
    return entry


def _audit_config(
    harness: str, cwd: Path, project: Path | None, asserted: Path | None
) -> bool | None:
    version = version_for(harness)
    heading = _tier_status(harness, version)
    if version is None:
        print(f"{heading}: unavailable ({HARNESSES[harness].command} not detected)")
        return None
    scopes = supported_scopes(harness, version)
    if not scopes:
        print(f"{heading}: unsupported version")
        return None
    entries = [_read(loc, harness) for loc in locations(harness, version, cwd, project)]
    print(f"{heading}, scopes {', '.join(scopes)}")
    if not entries and harness == "cline":
        print("  unverified: set CLINE_MCP_SETTINGS_PATH to the settings file opened by the IDE")
        return None
    errors = [item for item in entries if item.error]
    for item in errors:
        print(f"  unverified: cannot read {item.location.description}: {item.error}")
    active = [item for item in entries if item.entry is not None]
    if not active:
        paths = ", ".join(
            item.location.description for item in entries if item.location.writable_scope
        )
        status = "unverified" if errors else "not configured"
        print(f"  {status}: {paths}")
        return False if errors else None
    selected = active[-1]
    managed = next((item for item in entries if item.location.label == "Claude managed MCP"), None)
    if (
        managed is not None
        and managed.entry is None
        and managed.location.snapshot().original is not None
    ):
        print(f"  unverified: {managed.location.description} controls MCP servers")
        return False
    effective = selected.location
    for item in active[:-1]:
        if harness in {"codex", "opencode"}:
            print(f"  lower precedence layer: {item.location.description}")
        else:
            print(f"  {item.location.description} shadowed by {effective.description}")
    print(f"  effective entry: {effective.description}")
    entry = _effective_entry(harness, active)
    if not isinstance(entry, dict):
        print("  unverified: conflicting server settings. Inspect the effective scope")
        return False
    if conflict := _config_conflict(harness, entry):
        print(f"  unverified: {conflict}. Inspect the listed config layers")
        return False
    print(f"  {_timeout_report(harness, entry)}")
    if selected.old_keys:
        print(
            f"  stale: entry uses {'.'.join(selected.old_keys)}. "
            f"Reinstall for {'.'.join(effective.keys)}"
        )
        return False
    command = _command(entry)
    if command is None:
        print("  stale: the entry has no stdio transport. Reinstall in the effective scope")
        return False
    exe, catalog = _probe_path(harness, cwd, asserted)
    pinned = command != _argv(harness)
    description = "portable PATH candidate" if pinned else "bridge"
    print(f"  {description}: {exe} ({_source_detail(catalog)}), {len(catalog.schemas)} tools")
    local = source_identity()
    expected = asserted
    legacy = _legacy_source(command or [], harness)
    if legacy is not None:
        expected = expected or legacy
    skills_ok = audit_skills(harness, cwd, project, _skill_source(catalog))
    if reason := _source_problem(catalog, expected, local):
        print(f"  stale: {reason}")
        return False
    if pinned:
        print("  stale: pinned command. Reinstall for a portable PATH entry")
        return False
    problems = _limits(harness, entry, catalog.schemas)
    mode = "print" if harness == "claude-code" else "headless"
    problems.extend(timeout_problems(harness, entry, mode))
    if command != _argv(harness) or entry != _server(harness, version[0], entry, catalog.schemas):
        problems.append("portable command, timeout, or catalog approvals differ; reinstall")
    if (
        harness == "codex"
        and project is not None
        and any(item.location.label in {"project", "nested project"} for item in active)
        and not _codex_trusted(entries, project)
    ):
        problems.append("Codex only loads .codex/config.toml in a trusted project")
    if (
        harness == "claude-code"
        and effective.path is not None
        and effective.path.name == ".mcp.json"
    ):
        approval_root = project or effective.path.parent
        user = next(
            item.location.path
            for item in entries
            if item.location.writable_scope == "user" and item.location.path is not None
        )
        status, update, needs_trust = _claude_approval(approval_root, user)
        if update or "denied" in status:
            problems.append(status.replace("approval added", "approval needed"))
        else:
            print(f"  approvals: {status}")
        if needs_trust and version >= (2, 1, 207) and not _claude_trusted(user, approval_root):
            problems.append("Claude workspace trust is pending; review it in Claude Code")
    if problems:
        print(f"  stale: {', '.join(problems)}")
        return False
    profile = harness_profile(harness)
    assert profile is not None
    if errors or not skills_ok:
        return False
    print(f"  current. Approvals: {profile.approval_controls}")
    return True


def _skill_source(catalog: Catalog) -> Path:
    source = catalog.source.get("skills")
    if not isinstance(source, str) or not Path(source).is_absolute():
        raise ValueError("bridge does not identify its skill source; reinstall robomate")
    return Path(source)


def _shared_skill_source(
    client: str, entry: Settings, *, executable: Path, source: Path, cwd: Path
) -> SharedSkillSource:
    """Resolve the skill source another configured harness's entry would use."""
    command = _command(entry)
    if command is None:
        return SharedSkillSource(None, "its entry has no stdio command")
    if command == _argv(client):
        return SharedSkillSource(source)
    legacy = _legacy_source(command, client)
    if legacy is not None:
        return SharedSkillSource(legacy / "skills")
    pinned = _pinned_executable(command, client)
    if pinned is not None:
        if pinned == executable.resolve():
            return SharedSkillSource(source)
        path, _ = harness_path(os.environ)
        try:
            catalog = probe(
                [str(pinned), *_argv(client)[1:]],
                cwd,
                path=os.defpath if path is None else path,
            )
            return SharedSkillSource(_skill_source(catalog))
        except ValueError as exc:
            reason = str(exc).splitlines()[0]
            return SharedSkillSource(
                None, f"its entry pins {pinned}, which failed to resolve: {reason}"
            )
    return SharedSkillSource(None, "its entry is not a recognized robomate command")


def _configured_skill_source(
    client: str, cwd: Path, project: Path | None, *, executable: Path, source: Path
) -> SharedSkillSource | None:
    """Resolve a configured client's skill source, or None when it is unconfigured."""
    version = version_for(client)
    if version is None or not supported_scopes(client, version):
        return None
    entries = [_read(loc, client) for loc in locations(client, version, cwd, project)]
    for item in entries:
        if item.error:
            return SharedSkillSource(
                None,
                f"cannot read {item.location.description}: {item.error}",
                item.location.writable_scope,
                item.location.description,
                item.location.writable_scope,
                item.location.description,
            )
    active = [item for item in entries if item.entry is not None]
    if not active:
        return None
    deciding = next(
        (
            item
            for item in reversed(active)
            if isinstance(item.entry, dict) and "command" in item.entry
        ),
        None,
    )
    effective = active[-1].location
    scope = deciding.location.writable_scope if deciding is not None else None
    description = deciding.location.description if deciding is not None else ""
    entry = _effective_entry(client, active)
    if not isinstance(entry, dict):
        return SharedSkillSource(
            None,
            "its robomate entry is not a server object",
            scope,
            description,
            effective.writable_scope,
            effective.description,
        )
    if conflict := _config_conflict(client, entry):
        return SharedSkillSource(
            None, conflict, scope, description, effective.writable_scope, effective.description
        )
    resolved = _shared_skill_source(client, entry, executable=executable, source=source, cwd=cwd)
    return SharedSkillSource(
        resolved.path,
        resolved.reason,
        scope,
        description,
        effective.writable_scope,
        effective.description,
    )


def audit_catalog(harness: str, cwd: Path, asserted: Path | None) -> int:
    """Compare bridge tools and input schemas independently of client discovery."""
    try:
        _, catalog = _probe_path(harness, cwd, asserted)
    except ValueError as exc:
        print(f"unverified: {exc}")
        return 2
    local = source_identity()
    if problem := _source_problem(catalog, asserted, local):
        print(f"stale: {problem}")
        return 1
    if (
        asserted is not None
        and local.get("checkout") != str(asserted)
        and not _same_catalog(catalog)
    ):
        print("stale: bridge tool catalog or input schemas differ from the running robomate")
        return 1
    print(f"current: bridge catalog and input schemas ({len(catalog.schemas)} tools)")
    return 0


def run_install(
    harness: str | None,
    *,
    scope: str,
    list_only: bool,
    with_rules: bool,
    asserted: Path | None,
    catalog_only: bool = False,
) -> int:
    cwd = Path.cwd().resolve()
    if asserted is not None:
        asserted = asserted.expanduser().resolve()
        if (
            not (asserted / "uv.lock").is_file()
            or not (asserted / "packages/worker_mcp/src/worker_mcp/main.py").is_file()
        ):
            raise ValueError(f"{asserted} is not a robomate source checkout")
    if list_only or catalog_only:
        if problem := source_identity().get("problem"):
            print(f"stale: {problem}")
            return 1
        if catalog_only:
            return audit_catalog(harness or "codex", cwd, asserted)
        project = git_project(cwd)
        status = 0
        for client in (harness,) if harness else HARNESSES:
            try:
                current = audit_install(client, cwd, project, asserted)
            except ProbeError as exc:
                print(f"{client}: unverified ({exc})")
                status = 2
            else:
                if current is False or (harness is not None and current is None):
                    status = max(status, 1)
        return status
    project = git_project(cwd)
    assert harness is not None
    version = version_for(harness)
    if version is None:
        raise ValueError(f"{_tier_status(harness, version)}; make the client available on PATH")
    scopes = supported_scopes(harness, version)
    if scope not in scopes:
        raise ValueError(
            f"{_tier_status(harness, version)}: {scope} scope unsupported; "
            f"supported scopes: {', '.join(scopes) or 'none'}"
        )
    if scope == "project" and project is None:
        raise ValueError("--scope project requires a Git worktree")
    entries = [_read(loc, harness) for loc in locations(harness, version, cwd, project)]
    if harness == "cline" and not entries:
        raise ValueError(
            "open Configure MCP Servers in Cline and set CLINE_MCP_SETTINGS_PATH to that file"
        )
    selected = _selected(entries, scope)
    assert selected.location.path is not None
    path = _project_file(selected.location.path, project, scope)
    snapshot = Snapshot.read(path)
    if snapshot.config() != selected.config:
        raise ValueError(f"{path} changed while discovering its configuration; retry")
    before = selected.entry if selected.entry is not None else {}
    if not isinstance(before, dict):
        raise ValueError(f"{path}: robomate has a conflicting entry; resolve it in that scope")
    if selected.entry is not None and (problem := _config_conflict(harness, before)):
        raise ValueError(f"{path}: {problem}; resolve it explicitly in the {scope} scope")
    local = source_identity()
    expected = asserted or (Path(local["checkout"]) if "checkout" in local else None)
    legacy = _legacy_source(_command(before) or [], harness)
    if legacy is not None:
        if asserted is not None and asserted != legacy:
            raise ValueError(
                f"{path} pins {legacy}, conflicting with --project {asserted}; resolve the entry"
            )
        expected = legacy
    exe, catalog = _probe_path(harness, cwd, expected)
    pinned = _pinned_executable(_command(before) or [], harness)
    if pinned is not None and exe.resolve() != pinned:
        raise ValueError(
            f"{path} pins {pinned}, while PATH resolves to {exe}. "
            f"Put {pinned.parent} first on the harness PATH and retry"
        )
    if problem := _source_problem(catalog, expected, local):
        raise ValueError(f"{exe}: {problem}")
    _check_shadowing(entries, selected, harness, catalog.schemas)
    desired = _server(harness, version[0], before, catalog.schemas)
    updates = [_config_update(selected, snapshot, desired)]
    shareable = {snapshot.path} if scope == "project" else set()
    notices = _limits(harness, desired, catalog.schemas)
    if scope == "project" and project is not None:
        if harness == "claude-code":
            user = next(
                item.location.path
                for item in entries
                if item.location.writable_scope == "user" and item.location.path is not None
            )
            message, approval, needs_trust = _claude_approval(project, user)
            notices.append(message)
            if needs_trust and version >= (2, 1, 207) and not _claude_trusted(user, project):
                notices.append("review workspace trust in Claude Code to activate local approval")
            if approval:
                updates.append(approval)
        elif harness == "codex" and not _codex_trusted(entries, project):
            notices.append("trust this project in Codex for it to load .codex/config.toml")
    if with_rules:
        rule = _rule_path(harness, selected.location.path, project, scope)
        if rule is None:
            raise ValueError(f"managed rules are unsupported for this {harness} configuration")
        rule_update = _rule_update(_project_file(rule, project, scope), harness)
        updates.append(rule_update)
        if scope == "project":
            shareable.add(rule_update[0].path)
    changed = any(item.original != content for item, content in updates)
    skill_source = _skill_source(catalog)
    resolved: dict[str, SharedSkillSource | None] = {}

    def shared_source(client: str) -> SharedSkillSource | None:
        if client not in resolved:
            resolved[client] = _configured_skill_source(
                client, cwd, project, executable=exe, source=skill_source
            )
        return resolved[client]

    with install_skills(
        harness, scope, cwd, project, skill_source, _backup_root(), shared_source
    ) as (skills_changed, skill_notices):
        backups = apply_updates(updates, _backup_root(), shareable=shareable)
    changed = changed or skills_changed
    notices.extend(skill_notices)
    print(f"{'Installed' if changed else 'Already current'}: {harness} {scope} robomate in {path}")
    print(f"Bridge: {exe} ({_source_detail(catalog)}), {len(catalog.schemas)} tools")
    for notice in notices:
        print(f"  {notice}")
    for backup in backups:
        print(f"  backup: {backup}")
    return 0
