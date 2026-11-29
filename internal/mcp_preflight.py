"""Check the static user-level MCP entry used by joined agents."""

from __future__ import annotations

import sys

from robomate.mcp_config_files import Snapshot
from robomate.mcp_discovery import server_keys, user_entry_present, user_paths

_CHECKED_HARNESSES = {"codex", "claude-code", "opencode", "antigravity"}


def check(harness: str) -> None:
    """Refuse a missing entry; warn when its presence cannot be determined."""
    if harness not in _CHECKED_HARNESSES:
        print(
            f"warning: {harness}: cannot check the user-level robomate MCP entry; "
            "see docs/mcp-setup-prompt.md",
            file=sys.stderr,
        )
        return
    paths = user_paths(harness)
    dotted = ".".join(server_keys(harness))
    entry = f"[{dotted}]" if harness == "codex" else f'"{dotted}"'
    found = False
    uncertain = False
    for path in paths:
        try:
            snapshot = Snapshot.read(path)
            if snapshot.original is not None and user_entry_present(harness, snapshot.config()):
                found = True
        except (OSError, ValueError) as exc:
            uncertain = True
            print(f"warning: {harness}: cannot check user-level {entry}: {exc}", file=sys.stderr)
    if not found and not uncertain:
        raise ValueError(
            f"{harness}: missing {entry} in user-level config ({', '.join(map(str, paths))}); "
            f"run `robomate install {harness}` or see docs/mcp-setup-prompt.md"
        )
