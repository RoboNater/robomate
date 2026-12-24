"""Local config discovery for the static installer and joined-launch preflight."""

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

from agent_hub_common.discovery import DiscoveryError, GitTimeoutError, resolve_checkout
from agent_hub_common.launch_env import harness_path

from .mcp_config_files import Settings, Snapshot, jsonc_object

OPENCODE_V1 = ("mcp", "robomate")
OPENCODE_V2 = ("mcp", "servers", "robomate")
MCP_SERVERS = ("mcpServers", "robomate")
CODEX_SERVERS = ("mcp_servers", "robomate")
CLINE_EXTENSION = "saoudrizwan.claude-dev"


@dataclass(frozen=True)
class Harness:
    command: str
    tier: str
    majors: tuple[int, ...]


HARNESSES = {
    "claude-code": Harness("claude", "core", (2,)),
    "codex": Harness("codex", "core", (0,)),
    "opencode": Harness("opencode", "certification target", (1, 2)),
    "antigravity": Harness("agy", "certification target", (1,)),
    "devin": Harness("devin", "provisional CLI / Local attempt", (3000,)),
    "cline": Harness("code", "IDE attempt", (3, 4)),
}


def home_dir(name: str, fallback: Path) -> Path:
    return Path(os.environ.get(name) or fallback).expanduser()


def _xdg_config_home() -> Path:
    base = home_dir("XDG_CONFIG_HOME", Path.home() / ".config")
    return base if base.is_absolute() else Path.home() / ".config"


def opencode_home() -> Path:
    return _xdg_config_home() / "opencode"


def devin_home() -> Path:
    home = Path.home()
    if sys.platform == "win32":
        # Native Windows Devin ignores XDG_CONFIG_HOME and uses %APPDATA%.
        return home_dir("APPDATA", home / "AppData/Roaming") / "devin"
    return _xdg_config_home() / "devin"


def cline_path() -> Path | None:
    # The IDE UI reveals the authoritative path, including remote or custom
    # extension hosts. Only the operator can disambiguate those installations.
    if configured := os.environ.get("CLINE_MCP_SETTINGS_PATH"):
        path = Path(configured).expanduser()
        if not path.is_absolute() or path.name != "cline_mcp_settings.json":
            raise ValueError("CLINE_MCP_SETTINGS_PATH must name the absolute IDE settings file")
        return path
    return None


def _vscode_user_dir() -> Path:
    settings = cline_path()
    if settings is not None and settings.parent.parent.parent.name == "globalStorage":
        # Cline 3.x keeps its settings inside the VS Code user directory.
        return settings.parents[3]
    home = Path.home()
    if os.name == "nt":
        base = home_dir("APPDATA", home / "AppData/Roaming")
    elif sys.platform == "darwin":
        base = home / "Library/Application Support"
    else:
        base = home_dir("XDG_CONFIG_HOME", home / ".config")
    return base / "Code/User"


def _cline_profile_versions() -> set[str]:
    """Cline's versions in the named VS Code profiles.

    `code --list-extensions` with a scratch user data directory lists the default
    profile alone, so read the named profiles' extension lists directly.
    """
    versions = set()
    for listing in sorted((_vscode_user_dir() / "profiles").glob("*/extensions.json")):
        for item in json.loads(listing.read_text(encoding="utf-8")):
            if item["identifier"]["id"].lower() == CLINE_EXTENSION:
                versions.add(item["version"])
    return versions


def _opencode_paths(directory: Path) -> list[Path]:
    return [directory / filename for filename in ("opencode.json", "opencode.jsonc")]


def user_paths(harness: str) -> list[Path]:
    home = Path.home()
    match harness:
        case "claude-code":
            return [home_dir("CLAUDE_CONFIG_DIR", home) / ".claude.json"]
        case "codex":
            return [home_dir("CODEX_HOME", home / ".codex") / "config.toml"]
        case "opencode":
            return _opencode_paths(opencode_home())
        case "antigravity":
            return [home / ".gemini/config/mcp_config.json"]
        case "devin":
            return [devin_home() / "mcp_config.json"]
        case "cline":
            path = cline_path()
            return [path] if path else []
        case _:
            return []


def server_keys(harness: str, major: int | None = None) -> tuple[str, ...]:
    if harness == "codex":
        return CODEX_SERVERS
    if harness == "opencode":
        return OPENCODE_V2 if major == 2 else OPENCODE_V1
    return MCP_SERVERS


def get_node(config: Settings, keys: tuple[str, ...]) -> Any:
    node: Any = config
    for key in keys:
        if not isinstance(node, dict):
            raise ValueError(f"{'.'.join(keys)} has a non-object parent")
        if key not in node:
            return None
        node = node[key]
    return node


def bridge_path_remedy(expected: Path | None = None) -> str:
    if expected is None:
        return "put the intended robomate tool installation first on the harness PATH"
    return (
        f"put {expected / ('.venv/Scripts' if os.name == 'nt' else '.venv/bin')} first on the "
        f"harness PATH after uv sync, or use a local PATH launcher forwarding "
        f'`uv run --locked --project "{expected}" robomate` with the original arguments and cwd'
    )


def harness_program(harness: str) -> tuple[str | None, str]:
    """The client's command on the harness PATH, and that PATH."""
    path, _ = harness_path(os.environ)
    path = os.defpath if path is None else path
    return shutil.which(HARNESSES[harness].command, path=path), path


def version_for(harness: str) -> tuple[int, int, int] | None:
    command = HARNESSES[harness].command
    program, path = harness_program(harness)
    if program is None:
        return None
    args = ["--list-extensions", "--show-versions"] if harness == "cline" else ["--version"]
    try:
        with tempfile.TemporaryDirectory(prefix="robomate-version-") as scratch:
            env = dict(os.environ, PATH=path)
            env.pop("VIRTUAL_ENV", None)
            env.pop("UV_RUN_RECURSION_DEPTH", None)
            if harness == "opencode":
                # Some releases open their log even for --version.
                for variable in ("CONFIG", "DATA", "STATE", "CACHE"):
                    env[f"XDG_{variable}_HOME"] = str(Path(scratch) / variable.lower())
            if harness == "cline":
                args = ["--user-data-dir", scratch, *args]
            result = subprocess.run(
                [program, *args],
                stdin=subprocess.DEVNULL,
                env=env,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                check=True,
                timeout=10,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"{command} {' '.join(args)} failed: {exc}") from exc
    output = result.stdout.strip() or result.stderr.strip()
    if harness == "cline":
        versions = {
            line.split("@", 1)[1].strip()
            for line in output.splitlines()
            if line.lower().startswith(f"{CLINE_EXTENSION}@")
        }
        try:
            versions |= _cline_profile_versions()
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"could not read Cline from the VS Code profiles: {exc}") from exc
        if not versions:
            return None
        if len(versions) > 1:
            raise ValueError(
                f"VS Code profiles have different Cline versions: {', '.join(sorted(versions))}; "
                "update Cline in every profile that has it"
            )
        output = versions.pop()
    match = re.search(r"(?<![\w.])(\d+)\.(\d+)(?:\.(\d+))?", output.lstrip("vV"))
    if match is None:
        # OpenCode 2.x prefixes its version with the command name and a v.
        match = re.search(r"\bv(\d+)\.(\d+)\.(\d+)", output, re.IGNORECASE)
    if match is None:
        raise ValueError(f"could not identify the version from {command} {' '.join(args)}")
    return int(match[1]), int(match[2]), int(match[3] or 0)


def supported_scopes(harness: str, version: tuple[int, int, int]) -> tuple[str, ...]:
    major, minor, _ = version
    if major not in HARNESSES[harness].majors or (harness == "devin" and minor < 3):
        return ()
    if harness == "cline" or (harness == "antigravity" and minor < 5):
        return ("user",)
    return ("user", "project")


def git_project(cwd: Path) -> Path | None:
    try:
        return resolve_checkout(cwd)[0]
    except GitTimeoutError:
        raise
    except DiscoveryError:
        return None


@dataclass(frozen=True)
class Location:
    path: Path | None
    label: str
    keys: tuple[str, ...]
    writable_scope: str | None = None

    @property
    def description(self) -> str:
        return f"{self.label} ({self.path})" if self.path else self.label

    def snapshot(self) -> Snapshot:
        assert self.path is not None
        if self.path.is_symlink() and not self.path.exists():
            raise ValueError(f"{self.path} is a broken symbolic link")
        return Snapshot.read(self.path.resolve())

    def config(self) -> Settings:
        if self.path is None:
            return jsonc_object(os.environ.get("OPENCODE_CONFIG_CONTENT") or "{}")
        return self.snapshot().config()


def _claude_managed_file() -> Path:
    if os.name == "nt":
        return home_dir("ProgramFiles", Path("C:/Program Files")) / "ClaudeCode/managed-mcp.json"
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode/managed-mcp.json")
    return Path("/etc/claude-code/managed-mcp.json")


def _opencode_system() -> Path:
    if os.name == "nt":
        return home_dir("ProgramData", Path("C:/ProgramData")) / "opencode"
    if sys.platform == "darwin":
        return Path("/Library/Application Support/opencode")
    return Path("/etc/opencode")


def locations(
    harness: str, version: tuple[int, int, int], cwd: Path, project: Path | None
) -> list[Location]:
    """Return discoverable files in increasing precedence, including read-only overlays."""
    keys = server_keys(harness, version[0])
    user = [Location(path, "user", keys, "user") for path in user_paths(harness)]
    within_project = (
        [p for p in reversed((cwd, *cwd.parents)) if p.is_relative_to(project)]
        if project is not None
        else []
    )

    if harness == "claude-code":
        for directory in reversed((cwd, *cwd.parents)):
            if directory == project:
                user.append(Location(directory / ".mcp.json", "project", keys, "project"))
            else:
                label = (
                    "Claude nested project" if directory in within_project else "Claude ancestor"
                )
                user.append(Location(directory / ".mcp.json", label, keys))
        for directory in within_project:
            user.append(
                Location(
                    user[0].path, "Claude local scope", ("projects", directory.as_posix(), *keys)
                )
            )
        user.append(Location(_claude_managed_file(), "Claude managed MCP", keys))
    elif harness == "codex":
        if os.name != "nt":
            user.insert(0, Location(Path("/etc/codex/config.toml"), "Codex system", keys))
        for directory in within_project:
            scope = "project" if directory == project else None
            user.append(
                Location(directory / ".codex/config.toml", scope or "nested project", keys, scope)
            )
    elif harness == "opencode":
        if selected := os.environ.get("OPENCODE_CONFIG"):
            custom = Location(
                (cwd / Path(selected).expanduser()).resolve(), "OPENCODE_CONFIG", keys
            )
            user.append(custom)
        if os.environ.get("OPENCODE_DISABLE_PROJECT_CONFIG", "").lower() not in {"1", "true"}:
            roots = list(reversed((cwd, *cwd.parents))) if version[0] == 2 else within_project
            for directory in roots:
                scope = "project" if directory == project else None
                user.extend(
                    Location(path, scope or "OpenCode ancestor or nested project", keys, scope)
                    for path in _opencode_paths(directory)
                )
            for directory in roots:
                user.extend(
                    Location(path, "OpenCode .opencode override", keys)
                    for path in _opencode_paths(directory / ".opencode")
                )
        if config_dir := os.environ.get("OPENCODE_CONFIG_DIR"):
            user.extend(
                Location(path, "OPENCODE_CONFIG_DIR", keys)
                for path in _opencode_paths(cwd / Path(config_dir).expanduser())
            )
        if os.environ.get("OPENCODE_CONFIG_CONTENT"):
            user.append(Location(None, "OPENCODE_CONFIG_CONTENT", keys))
        if version[0] == 2:
            user.extend(
                Location(path, "OpenCode system policy", keys)
                for path in _opencode_paths(_opencode_system())
            )
    elif harness in {"antigravity", "devin"} and project:
        if harness == "devin":
            user.extend(
                [
                    Location(project / ".devin/mcp_config.json", "project", keys, "project"),
                    Location(project / ".devin/mcp_config.local.json", "Devin local scope", keys),
                ]
            )
        elif "project" in supported_scopes(harness, version):
            for directory in within_project:
                scope = "project" if directory == project else None
                user.append(
                    Location(
                        directory / ".agents/mcp_config.json",
                        scope or "AntiGravity nested project",
                        keys,
                        scope,
                    )
                )
    return user
