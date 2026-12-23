"""Check the static user-level MCP entry used by joined agents."""

from __future__ import annotations

import os
import shutil
import sys

from agent_hub_common.launch_env import harness_path
from robomate.mcp_config_files import Snapshot
from robomate.mcp_discovery import (
    OPENCODE_V1,
    OPENCODE_V2,
    bridge_path_remedy,
    get_node,
    server_keys,
    user_paths,
)
from robomate.mcp_timeouts import timeout_problems

_CHECKED_HARNESSES = {"codex", "claude-code", "opencode", "antigravity", "devin"}


def check(harness: str, mode: str | None = None) -> None:
    """Check registration and, for a long-hold launch, timeout and bridge budget."""
    if harness not in _CHECKED_HARNESSES:
        print(
            f"warning: {harness}: cannot check the user-level robomate MCP entry", file=sys.stderr
        )
        return
    paths = user_paths(harness)
    dotted = ".".join(server_keys(harness))
    entry = f"[{dotted}]" if harness == "codex" else f'"{dotted}"'
    found = False
    uncertain = False
    portable = False
    failures = []
    candidates = (OPENCODE_V1, OPENCODE_V2) if harness == "opencode" else (server_keys(harness),)
    for path in paths:
        try:
            config = Snapshot.read(path).config()
        except (OSError, ValueError) as exc:
            uncertain = True
            print(f"warning: {harness}: cannot check user-level {entry}: {exc}", file=sys.stderr)
            continue
        entries = []
        invalid = []
        for keys in candidates:
            try:
                configured = get_node(config, keys)
            except ValueError as exc:
                invalid.append(str(exc))
                continue
            if configured is not None:
                entries.append(configured)
        if invalid and not entries:
            uncertain = True
            print(f"warning: {harness}: cannot check {path}: {', '.join(invalid)}", file=sys.stderr)
        for configured in entries:
            if not isinstance(configured, dict):
                continue
            if harness == "codex" and not ({"command", "url"} & configured.keys()):
                continue
            found = True
            command = configured.get("command")
            if isinstance(command, list):
                command = command[0] if command else None
            portable |= command == "robomate"
            if mode not in {None, "interactive"}:
                failures.extend(timeout_problems(harness, configured, mode))
    remedy = f"Run `robomate install {harness}`"
    if not found and not uncertain:
        raise ValueError(
            f"{harness}: missing {entry} in user-level config ({', '.join(map(str, paths))}). "
            f"{remedy}"
        )
    if failures and not uncertain:
        raise ValueError(
            f"{harness}: user-level {entry} for {mode}: {', '.join(failures)}. {remedy}"
        )
    if portable:
        path, uncertainty = harness_path(os.environ)
        if uncertainty:
            print(f"warning: {harness}: {uncertainty}", file=sys.stderr)
        path = os.defpath if path is None else path
        entries = path.split(os.pathsep)
        absolute = [part for part in entries if os.path.isabs(part)]
        # Use full paths so Windows executable lookup also skips the launcher's cwd.
        if not any(shutil.which(os.path.join(part, "robomate")) for part in absolute):
            where = "the harness PATH"
            if len(absolute) != len(entries):
                where = (
                    "absolute entries on the harness PATH "
                    "(relative entries resolve in the worktree)"
                )
            print(
                f"warning: {harness}: user-level {entry} uses robomate, which is missing from "
                f"{where}; {bridge_path_remedy()}",
                file=sys.stderr,
            )
