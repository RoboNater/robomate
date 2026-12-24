"""Install and audit one portable robomate server in a supported MCP client."""

from __future__ import annotations

import copy
import math
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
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
    harness_program,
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
# A rules/robomate.md without this loads only on request in these harnesses.
_ALWAYS_ON = ("---", "trigger: always_on", "---")
_ALWAYS_ON_HARNESSES = frozenset({"antigravity", "devin"})
_CODEX_STARTUP_S = 120
_CLINE_TIMEOUT_S = 120
# From this version Cline ignores `autoApprove` and asks its global MCP switch.
_CLINE_GLOBAL_APPROVAL_MAJOR = 4
_CLINE_LAUNCH_FIELDS = frozenset(
    {"command", "args", "env", "cwd", "url", "headers", "type", "transportType"}
)


@dataclass(frozen=True)
class ConfigEntry:
    location: Location
    config: Settings
    entry: Any
    old_keys: tuple[str, ...] | None = None
    error: str | None = None


@dataclass(frozen=True)
class BridgeSource:
    """The robomate installation a harness PATH resolves, for one summary line."""

    executable: Path
    source: Path | None
    kind: str
    version: str
    revision: str
    tools: int


@dataclass
class AuditReport:
    """One harness audit as data, so list and check-all share the rendering."""

    harness: str
    version: tuple[int, int, int] | None = None
    verdict: str = "OK"
    cause: str = ""
    fix: str = ""
    details: list[str] = field(default_factory=list)
    cannot_probe: bool = False
    bridge: BridgeSource | None = None


def _short_path(path: Path | str) -> str:
    text = str(path)
    home = str(Path.home())
    if home and home not in {os.sep, "/"}:
        if text == home:
            return "~"
        prefix = home + os.sep
        if text.startswith(prefix):
            return "~" + os.sep + text[len(prefix) :]
    return text


def _shorten_text(text: str) -> str:
    home = str(Path.home())
    if not home or home in {os.sep, "/"}:
        return text
    return text.replace(home + os.sep, "~" + os.sep).replace(home, "~")


def _describe(location: Location) -> str:
    if location.path is None:
        return location.label
    return f"{location.label} ({_short_path(location.path)})"


def _install_fix(harness: str, location: Location) -> str:
    """One actionable fix for the scope that decides the effective entry."""
    if location.writable_scope in {"user", "project"}:
        suffix = "" if location.writable_scope == "user" else " --scope project"
        return f"robomate install {harness}{suffix}"
    target = _short_path(location.path) if location.path else location.label
    return f"edit or remove the robomate entry in {target}"


def _setting_layer(layers: list[ConfigEntry], *keys: str) -> Location | None:
    """Return the layer that defines a setting, highest precedence first."""
    for item in reversed(layers):
        node: Any = item.entry
        if not isinstance(node, dict):
            continue
        for key in keys:
            if not isinstance(node, dict) or key not in node:
                node = None
                break
            node = node[key]
        if node is not None:
            return item.location
    return None


def _layer_target(location: Location) -> str:
    return _short_path(location.path) if location.path else location.label


def _policy_review_fix(
    harness: str,
    entry: Settings,
    tools: dict[str, Any],
    problems: list[str],
    layers: list[ConfigEntry],
    effective: Location,
) -> str | None:
    """Name the layer and setting of a preserved policy an install cannot change."""
    approval_problem = any(problem.endswith("lack explicit approval") for problem in problems)
    if harness == "codex" and approval_problem:
        settings = _codex_tool_settings(entry)
        explicit = sorted(
            name
            for name in tools
            if isinstance(settings.get(name), dict)
            and "approval_mode" in settings[name]
            and settings[name]["approval_mode"] != "approve"
        )
        grouped: dict[str, list[str]] = {}
        for name in explicit:
            location = _setting_layer(layers, "tools", name, "approval_mode") or effective
            grouped.setdefault(_layer_target(location), []).append(name)
        parts = [
            f"approval_mode for {', '.join(names)} in {target}" for target, names in grouped.items()
        ]
        default = entry.get("default_tools_approval_mode", "approve")
        if default != "approve" and any(
            name not in settings or "approval_mode" not in settings[name] for name in tools
        ):
            location = _setting_layer(layers, "default_tools_approval_mode") or effective
            parts.append(f'default_tools_approval_mode = "{default}" in {_layer_target(location)}')
        if parts:
            return (
                f'review {" and ".join(parts)}; set "approve" for tools that should run unattended'
            )
    if "server disabled by client config" in problems:
        key = "disabled" if entry.get("disabled") is True else "enabled"
        location = _setting_layer(layers, key) or effective
        return f"review the disabled robomate entry in {_layer_target(location)}"
    if "configured tool exposure limits" in problems:
        targets = []
        for key in ("enabled_tools", "disabled_tools", "enabledTools", "disabledTools"):
            if key in entry:
                target = _layer_target(_setting_layer(layers, key) or effective)
                if target not in targets:
                    targets.append(target)
        return f"review enabled_tools/disabled_tools in {' and '.join(targets)}"
    if "configured autoApprove differs from the tool catalog" in problems:
        location = _setting_layer(layers, "autoApprove") or effective
        return f"review autoApprove in {_layer_target(location)}"
    return None


def _flat_cline_entry(entry: Settings) -> Settings:
    """Cline 4.x nests the launch fields under `transport`, and reads both forms.

    An entry that has both forms, or another transport, keeps its `transport`, and
    `_config_conflict` refuses it: Cline launches the nested server and ignores the
    outer fields.
    """
    transport = entry.get("transport")
    if (
        not isinstance(transport, dict)
        or transport.get("type") != "stdio"
        or _CLINE_LAUNCH_FIELDS & entry.keys()
    ):
        return entry
    outer = {key: value for key, value in entry.items() if key != "transport"}
    return {key: value for key, value in transport.items() if key != "type"} | outer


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
        if harness == "cline" and isinstance(entry, dict):
            entry = _flat_cline_entry(entry)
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


def _catalog_problem(catalog: Catalog, asserted: Path | None, local: dict[str, Any]) -> str | None:
    """Compare input schemas when the asserted source differs from the running one."""
    if (
        asserted is not None
        and local.get("checkout") != str(asserted)
        and not _same_catalog(catalog)
    ):
        return "bridge tool catalog or input schemas differ from the running robomate"
    return None


def _probe_path(
    harness: str, cwd: Path, expected: Path | None, *, warn: bool = True
) -> tuple[Path, Catalog]:
    path, uncertainty = harness_path(os.environ)
    path = os.defpath if path is None else path
    executable = shutil.which("robomate", path=path)
    if executable is None:
        detail = f" ({uncertainty})" if uncertainty else ""
        raise ValueError(
            f"robomate is missing from the harness PATH{detail}; {bridge_path_remedy(expected)}"
        )
    if uncertainty and warn:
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


def _finite_timeout(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int | float) and math.isfinite(value)


def _positive_timeout(value: Any) -> bool:
    return _finite_timeout(value) and value > 0


def _config_conflict(harness: str, entry: Settings) -> str | None:
    if harness == "cline" and "transport" in entry:
        return "existing server has a transport that is not a plain stdio launch"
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


def _server(
    harness: str,
    major: int,
    before: Settings,
    tools: dict[str, Any],
    *,
    preserve: bool = False,
) -> Settings:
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
            if preserve:
                merged = {**dict.fromkeys(timeout.subfields, raw_budget), **timeouts}
                for name in timeout.subfields:
                    if not _positive_timeout(merged.get(name)):
                        merged[name] = raw_budget
                entry[timeout.field] = merged
            else:
                entry[timeout.field] = {
                    **timeouts,
                    **dict.fromkeys(timeout.subfields, raw_budget),
                }
        elif preserve:
            current = entry.get(timeout.field)
            valid = (
                _finite_timeout(current) if harness == "antigravity" else _positive_timeout(current)
            )
            if not valid:
                entry[timeout.field] = raw_budget
        else:
            entry[timeout.field] = raw_budget
        env = _object(entry, _env_key(harness))
        if preserve:
            env.setdefault(_BUDGET, str(CLIENT_TIMEOUT_S))
        else:
            env[_BUDGET] = str(CLIENT_TIMEOUT_S)
    elif not preserve and _BUDGET in entry.get("env", {}):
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
            if preserve:
                if not _positive_timeout(entry.get("startup_timeout_sec")):
                    entry["startup_timeout_sec"] = _CODEX_STARTUP_S
            else:
                entry["startup_timeout_sec"] = _CODEX_STARTUP_S
            existing = _object(entry, "tools")
            if not preserve:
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
            if not _positive_timeout(entry.get("timeout")):
                entry["timeout"] = _CLINE_TIMEOUT_S
            if major < _CLINE_GLOBAL_APPROVAL_MAJOR:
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


def _limits(harness: str, major: int, entry: Settings, tools: dict[str, Any]) -> list[str]:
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
    if harness == "cline":
        approved = _names(entry, "autoApprove")
        if major < _CLINE_GLOBAL_APPROVAL_MAJOR and approved != tools.keys():
            details.append("configured autoApprove differs from the tool catalog")
    return details


def _approval_check(harness: str, major: int) -> str | None:
    if harness == "cline" and major >= _CLINE_GLOBAL_APPROVAL_MAJOR:
        return "check in Cline: MCP approval follows its global auto-approve setting"
    return None


def _undetected(harness: str) -> tuple[str, str]:
    """Why no client version was found, and what to do about it."""
    if harness == "cline" and harness_program(harness)[0] is not None:
        return (
            "VS Code has no Cline extension",
            "install the Cline extension in the VS Code profile you use",
        )
    command = HARNESSES[harness].command
    return f"{command} is not on PATH", f"make {command} available on PATH"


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
    if harness == "devin" and scope == "user":
        # Devin reads one user rule file and ignores a rules directory beside it.
        return parent / "AGENTS.md"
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
    own_file = path.name == "robomate.md"
    frontmatter = nl.join((*_ALWAYS_ON, "")) if harness in _ALWAYS_ON_HARNESSES else ""
    if text.count(_RULE_START) != text.count(_RULE_END) or text.count(_RULE_START) > 1:
        raise ValueError(f"{path} has mismatched robomate rule markers")
    if _RULE_START in text:
        pattern = re.escape(_RULE_START) + r".*?" + re.escape(_RULE_END) + r"(?:\r?\n)?"
        text, replaced = re.subn(pattern, lambda _: paragraph, text, count=1, flags=re.DOTALL)
        if not replaced:
            raise ValueError(f"{path} has out-of-order robomate rule markers")
        if own_file and text.startswith(_RULE_START):
            text = frontmatter + text  # Written before Devin's rule had frontmatter.
    elif own_file:
        if text.strip():
            raise ValueError(f"{path} is an unmanaged rule; select a different scope or move it")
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
    return f"timeout {settings}; bridge timeout {ad}"


def _timeout_setting_problems(harness: str, entry: Settings) -> list[str]:
    """Validate timeout settings that do not bound a call or advertise the budget."""
    problems = []
    profile = harness_profile(harness)
    timeout = profile.timeout if profile else None
    if timeout is not None and timeout.subfields:
        raw = entry.get(timeout.field)
        if isinstance(raw, dict):
            for name in timeout.subfields:
                if name == timeout.call_field:
                    continue
                if name in raw and not _positive_timeout(raw[name]):
                    problems.append(f"{timeout.field}.{name} must be a positive number")
    if (
        harness == "codex"
        and "startup_timeout_sec" in entry
        and not _positive_timeout(entry["startup_timeout_sec"])
    ):
        problems.append("startup_timeout_sec must be a positive number")
    if harness == "cline" and "timeout" in entry and not _positive_timeout(entry["timeout"]):
        problems.append("timeout must be a positive number")
    return problems


def _bridge_source(catalog: Catalog, executable: Path) -> BridgeSource:
    source = catalog.source
    checkout = source.get("checkout")
    installation = source.get("installation")
    if isinstance(checkout, str):
        path, kind = Path(checkout), "checkout"
    elif isinstance(installation, str):
        path, kind = Path(installation), "tool install"
    else:
        path, kind = None, "Git tool install"
    return BridgeSource(
        executable=executable,
        source=path,
        kind=kind,
        version=str(source.get("version", "unknown")),
        revision=str(source.get("revision", "revision unavailable")),
        tools=len(catalog.schemas),
    )


def _bridge_line(bridge: BridgeSource, *, verbose: bool) -> str:
    detail = f"{bridge.kind} {_short_path(bridge.source)}" if bridge.source else bridge.kind
    revision = ""
    if verbose and bridge.revision != "revision unavailable":
        shown = bridge.revision if len(bridge.revision) <= 12 else bridge.revision[:12] + "..."
        revision = f", {shown}"
    return (
        f"Bridge: robomate on PATH {_short_path(bridge.executable)} "
        f"({detail}, version {bridge.version}{revision}), {bridge.tools} tools"
    )


def _problem(
    report: AuditReport,
    detail: str,
    *,
    cause: str | None = None,
    fix: str | None = None,
    verdict: str = "STALE",
    cannot_probe: bool = False,
) -> None:
    report.details.append(detail)
    if report.verdict == "OK":
        report.verdict = verdict
        report.cause = cause or detail
        report.fix = fix or report.fix
    if cannot_probe:
        report.cannot_probe = True


def _generic_failure(harness: str, exc: BaseException, *, cannot_probe: bool = True) -> AuditReport:
    report = AuditReport(harness)
    report.verdict = "STALE"
    report.cause = str(exc)
    report.fix = f"robomate install {harness}"
    report.details.append(str(exc))
    report.cannot_probe = cannot_probe
    return report


def _collect_audit(
    harness: str, cwd: Path, project: Path | None, asserted: Path | None, *, warn: bool = True
) -> AuditReport:
    try:
        return _audit_config(harness, cwd, project, asserted, warn=warn)
    except ProbeError as exc:
        return _generic_failure(harness, exc)
    except (OSError, ValueError) as exc:
        return _generic_failure(harness, exc)


def audit_install(
    harness: str, cwd: Path, project: Path | None, asserted: Path | None = None
) -> bool | None:
    """Readiness of a configured harness, or None when it is absent/unconfigured."""
    report = _collect_audit(harness, cwd, project, asserted)
    print("\n".join(_render_reports([report], verbose=False)))
    if report.verdict == "NOT DETECTED":
        return None
    return report.verdict == "OK"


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
    harness: str,
    cwd: Path,
    project: Path | None,
    asserted: Path | None,
    *,
    warn: bool = True,
) -> AuditReport:
    report = AuditReport(harness)
    version = version_for(harness)
    report.version = version
    if version is None:
        report.verdict = "NOT DETECTED"
        report.cause, _ = _undetected(harness)
        return report
    scopes = supported_scopes(harness, version)
    if not scopes:
        report.verdict = "NOT DETECTED"
        report.cause = f"version {'.'.join(map(str, version))} does not support an MCP entry"
        return report
    entries = [_read(loc, harness) for loc in locations(harness, version, cwd, project)]
    report.details.append(f"{_tier_status(harness, version)}, scopes {', '.join(scopes)}")
    if not entries and harness == "cline":
        report.verdict = "NOT DETECTED"
        report.cause = "the Cline settings file is unknown"
        report.fix = "set CLINE_MCP_SETTINGS_PATH to the file the IDE opens"
        return report
    errors = [item for item in entries if item.error]
    for item in errors:
        report.details.append(f"cannot read {_describe(item.location)}: {item.error}")
    if errors:
        item = errors[0]
        location = _short_path(item.location.path) if item.location.path else item.location.label
        _problem(
            report,
            f"cannot read {_describe(item.location)}: {item.error}",
            cause=f"cannot read {location}",
            fix=f"repair {location} and rerun",
            cannot_probe=True,
        )
    active = [item for item in entries if item.entry is not None]
    if not active:
        if errors:
            return report
        paths = ", ".join(
            _describe(item.location) for item in entries if item.location.writable_scope
        )
        report.verdict = "MISSING"
        report.cause = "no robomate entry"
        report.fix = f"robomate install {harness}"
        report.details.append(f"searched: {paths}")
        return report
    selected = active[-1]
    managed = next((item for item in entries if item.location.label == "Claude managed MCP"), None)
    if (
        managed is not None
        and managed.entry is None
        and managed.location.snapshot().original is not None
    ):
        _problem(
            report,
            f"{_describe(managed.location)} controls MCP servers",
            cause="a managed configuration controls MCP servers",
            fix="contact your administrator",
        )
        return report
    effective = selected.location
    for item in active[:-1]:
        if harness in {"codex", "opencode"}:
            report.details.append(f"lower precedence layer: {_describe(item.location)}")
        else:
            report.details.append(f"{_describe(item.location)} shadowed by {_describe(effective)}")
    report.details.append(f"effective entry: {_describe(effective)}")
    entry = _effective_entry(harness, active)
    if not isinstance(entry, dict):
        _problem(
            report,
            "conflicting server settings in different config layers",
            cause="conflicting server settings in different config layers",
            fix=_install_fix(harness, effective),
        )
        return report
    if conflict := _config_conflict(harness, entry):
        location = _short_path(effective.path) if effective.path else effective.label
        _problem(
            report,
            conflict,
            cause=conflict,
            fix=f"fix the robomate entry in {location}",
        )
        return report
    report.details.append(_timeout_report(harness, entry))
    if check := _approval_check(harness, version[0]):
        report.details.append(check)
    if selected.old_keys:
        _problem(
            report,
            f"entry uses {'.'.join(selected.old_keys)}",
            cause="entry uses the older OpenCode 1.x location",
            fix=_install_fix(harness, effective),
        )
        return report
    command = _command(entry)
    if command is None:
        _problem(
            report,
            "the entry has no stdio transport",
            cause="the entry has no stdio transport",
            fix=_install_fix(harness, effective),
        )
        return report
    try:
        exe, catalog = _probe_path(harness, cwd, asserted, warn=warn)
    except ProbeError as exc:
        _problem(
            report,
            f"the bridge did not start: {exc}",
            cause="the robomate bridge did not start",
            fix="reinstall robomate with scripts/install-tool.py, then rerun",
            cannot_probe=True,
        )
        return report
    except ValueError as exc:
        _problem(
            report,
            str(exc),
            cause="robomate is missing from the harness PATH",
            fix="put the intended robomate first on the harness PATH",
            cannot_probe=True,
        )
        return report
    report.bridge = _bridge_source(catalog, exe)
    local = source_identity()
    legacy = _legacy_source(command, harness)
    pinned = _pinned_executable(command, harness)
    skills_ok = audit_skills(
        harness, cwd, project, _skill_source(catalog), emit=report.details.append
    )
    if legacy is not None:
        detail = f"entry pins legacy checkout {_short_path(legacy)}"
        if problem := _source_problem(catalog, asserted or legacy, local):
            detail += f"; {problem}"
        _problem(
            report,
            detail,
            cause="entry pins the checkout instead of the robomate on PATH",
            fix=_install_fix(harness, effective),
        )
        return report
    if reason := _source_problem(catalog, asserted, local):
        cause = (
            "bridge catalog or input schemas differ"
            if "tool catalog" in reason
            else "PATH serves a different robomate installation"
        )
        _problem(
            report,
            reason,
            cause=cause,
            fix="put the intended robomate first on the harness PATH",
        )
        return report
    if problem := _catalog_problem(catalog, asserted, local):
        _problem(
            report,
            problem,
            cause="bridge catalog or input schemas differ",
            fix="install the robomate build that matches the asserted checkout",
        )
        return report
    if pinned is not None:
        _problem(
            report,
            f"entry pins {_short_path(pinned)}",
            cause="entry pins an absolute robomate executable",
            fix=_install_fix(harness, effective),
        )
        return report
    problems = _limits(harness, version[0], entry, catalog.schemas)
    mode = "print" if harness == "claude-code" else "headless"
    problems.extend(timeout_problems(harness, entry, mode))
    problems.extend(_timeout_setting_problems(harness, entry))
    if command != _argv(harness) or entry != _server(
        harness, version[0], entry, catalog.schemas, preserve=True
    ):
        problems.append("portable command, timeout, or catalog approvals differ")
    trust_fix = None
    if (
        harness == "codex"
        and project is not None
        and any(item.location.label in {"project", "nested project"} for item in active)
        and not _codex_trusted(entries, project)
    ):
        problems.append("Codex only loads .codex/config.toml in a trusted project")
        trust_fix = "trust this project in Codex"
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
            report.details.append(f"approvals: {status}")
        if needs_trust and version >= (2, 1, 207) and not _claude_trusted(user, approval_root):
            problems.append("Claude workspace trust is pending; review it in Claude Code")
            trust_fix = "review workspace trust in Claude Code"
    if problems:
        for problem in problems:
            _problem(report, problem)
        report.cause = problems[0]
        policy_fix = _policy_review_fix(
            harness, entry, catalog.schemas, problems, active, effective
        )
        report.fix = trust_fix or policy_fix or _install_fix(harness, effective)
        return report
    if not skills_ok:
        _problem(
            report,
            "skills are missing or out of date",
            cause="skills are missing or out of date",
            fix=_install_fix(harness, effective),
        )
        return report
    if errors:
        return report
    profile = harness_profile(harness)
    assert profile is not None
    report.cause = f"current in {effective.writable_scope or 'user'} scope"
    report.details.append(f"current. Approvals: {profile.approval_controls}")
    return report


def _render_reports(reports: list[AuditReport], *, verbose: bool) -> list[str]:
    """Render one verdict line per harness, with detail behind --verbose."""
    lines: list[str] = []
    bridge = next((report.bridge for report in reports if report.bridge is not None), None)
    if bridge is not None:
        lines.append(_bridge_line(bridge, verbose=verbose))
    for index, report in enumerate(reports):
        if index and verbose:
            lines.append("")
        summary = f"{report.harness:<12} {report.verdict:<12} {report.cause}".rstrip()
        if report.fix:
            summary += f"; fix: {report.fix}"
        lines.append(summary)
        if verbose:
            lines.extend(f"    {detail}" for detail in report.details)
    return [_shorten_text(line) for line in lines]


def _audit_status(
    reports: list[AuditReport], *, explicit: bool, required: tuple[str, ...] = ()
) -> int:
    if any(report.cannot_probe for report in reports):
        return 2
    if any(report.verdict in {"STALE", "MISSING"} for report in reports):
        return 1
    if explicit and any(report.verdict != "OK" for report in reports):
        return 1
    if any(report.harness in required and report.verdict == "NOT DETECTED" for report in reports):
        return 1
    return 0


def _skill_source(catalog: Catalog) -> Path:
    source = catalog.source.get("skills")
    if not isinstance(source, str) or not Path(source).is_absolute():
        raise ValueError("bridge does not identify its skill source; reinstall robomate")
    return Path(source)


def _shared_skill_source(
    client: str,
    entry: Settings,
    *,
    executable: Path,
    source: Path,
    cwd: Path,
    migrating_from: Path | None = None,
) -> SharedSkillSource:
    """Resolve the skill source another configured harness's entry would use."""
    command = _command(entry)
    if command is None:
        return SharedSkillSource(None, "its entry has no stdio command")
    if command == _argv(client):
        return SharedSkillSource(source)
    legacy = _legacy_source(command, client)
    if legacy is not None:
        if migrating_from is not None and legacy == migrating_from:
            # This harness pins the same checkout the selected entry is leaving;
            # the migration moves the shared link to the bridge on PATH with it.
            return SharedSkillSource(source)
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
    client: str,
    cwd: Path,
    project: Path | None,
    *,
    executable: Path,
    source: Path,
    migrating_from: Path | None = None,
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
    resolved = _shared_skill_source(
        client,
        entry,
        executable=executable,
        source=source,
        cwd=cwd,
        migrating_from=migrating_from,
    )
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
    if problem := _catalog_problem(catalog, asserted, local):
        print(f"stale: {problem}")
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
    check_all: bool = False,
    verbose: bool = False,
    quiet: bool = False,
    required: tuple[str, ...] = (),
) -> int:
    cwd = Path.cwd().resolve()
    if asserted is not None:
        asserted = asserted.expanduser().resolve()
        if (
            not (asserted / "uv.lock").is_file()
            or not (asserted / "packages/worker_mcp/src/worker_mcp/main.py").is_file()
        ):
            raise ValueError(f"{asserted} is not a robomate source checkout")
    if list_only or catalog_only or check_all:
        if problem := source_identity().get("problem"):
            print(f"stale: {problem}")
            return 1
        if catalog_only:
            return audit_catalog(harness or "codex", cwd, asserted)
        if check_all:
            try:
                _probe_path("codex", cwd, asserted, warn=not quiet)
            except (ProbeError, ValueError) as exc:
                print(_shorten_text(f"cannot probe the robomate bridge: {exc}"))
                return 2
        project = git_project(cwd)
        clients = [harness] if harness else list(HARNESSES)
        reports = [
            _collect_audit(client, cwd, project, asserted, warn=not (check_all and quiet))
            for client in clients
        ]
        if check_all:
            for report in reports:
                if report.harness in required and report.verdict in {"NOT DETECTED", "MISSING"}:
                    report.cause = f"{report.cause} (required)"
                    if report.verdict == "NOT DETECTED":
                        report.fix = report.fix or f"install {report.harness} and rerun"
        status = _audit_status(
            reports, explicit=harness is not None, required=required if check_all else ()
        )
        lines = _render_reports(reports, verbose=verbose)
        if check_all:
            if status == 0:
                lines.append("All detected harnesses are current.")
            elif status == 2:
                lines.append("Could not probe one or more harnesses.")
            else:
                lines.append("Some harnesses need attention.")
            if verbose:
                lines.append(
                    "Note: --check-all checks configuration, bridge source, catalog, timeouts "
                    "and skills. It does not run a harness-native connection check such as "
                    "`claude mcp get robomate` or `opencode mcp list`."
                )
        if not (quiet and check_all and status == 0):
            print("\n".join(lines))
        return status
    project = git_project(cwd)
    assert harness is not None
    version = version_for(harness)
    if version is None:
        cause, remedy = _undetected(harness)
        raise ValueError(f"{_tier_status(harness, version)}: {cause}; {remedy}")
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
        raise ValueError(
            f"{_short_path(path)}: {problem}; fix the robomate entry in that scope, or run "
            f"robomate uninstall {harness} --scope {scope} and retry"
        )
    local = source_identity()
    command = _command(before) or []
    legacy = _legacy_source(command, harness)
    pinned = _pinned_executable(command, harness)
    migrating = legacy is not None
    if legacy is not None:
        if asserted is not None and asserted != legacy:
            raise ValueError(
                f"{_short_path(path)} pins {_short_path(legacy)}, conflicting with --project "
                f"{_short_path(asserted)}; run robomate install {harness} without --project to "
                "move it to the robomate on PATH"
            )
        # A legacy pin migrates to the portable entry without --project: the
        # harness PATH must then serve the robomate running this command.
        expected = asserted
    else:
        expected = asserted or (Path(local["checkout"]) if "checkout" in local else None)
    exe, catalog = _probe_path(harness, cwd, expected)
    if pinned is not None and exe.resolve() != pinned:
        raise ValueError(
            f"{_short_path(path)} pins {_short_path(pinned)}, while PATH resolves to "
            f"{_short_path(exe)}. Put {_short_path(pinned.parent)} first on the harness PATH "
            "and retry"
        )
    if problem := _source_problem(catalog, expected, local):
        if migrating:
            hint = (
                "rerun without --project to use the robomate running this command"
                if asserted is not None
                else "make the robomate you want to install the first one on the harness PATH"
            )
            raise ValueError(
                f"{_short_path(exe)}: cannot migrate {_short_path(path)} away from the "
                f"legacy checkout pin; {problem}. {hint}"
            )
        raise ValueError(f"{_short_path(exe)}: {problem}")
    _check_shadowing(entries, selected, harness, catalog.schemas)
    desired = _server(harness, version[0], before, catalog.schemas, preserve=migrating)
    updates = [_config_update(selected, snapshot, desired)]
    shareable = {snapshot.path} if scope == "project" else set()
    notices = _limits(harness, version[0], desired, catalog.schemas)
    if check := _approval_check(harness, version[0]):
        notices.append(check)
    if legacy is not None:
        notices.insert(
            0,
            "migrated: replaced the legacy checkout pin "
            f"{_short_path(legacy)} with the robomate on PATH",
        )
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
                client,
                cwd,
                project,
                executable=exe,
                source=skill_source,
                migrating_from=legacy if migrating else None,
            )
        return resolved[client]

    with install_skills(
        harness, scope, cwd, project, skill_source, _backup_root(), shared_source
    ) as (skills_changed, skill_notices):
        backups = apply_updates(updates, _backup_root(), shareable=shareable)
    changed = changed or skills_changed
    notices.extend(skill_notices)
    heading = "Installed" if changed else "Already current"
    print(_shorten_text(f"{heading}: {harness} {scope} robomate in {path}"))
    print(_shorten_text(_bridge_line(_bridge_source(catalog, exe), verbose=True)))
    for notice in notices:
        print(_shorten_text(f"  {notice}"))
    for backup in backups:
        print(_shorten_text(f"  backup: {backup}"))
    return 0
