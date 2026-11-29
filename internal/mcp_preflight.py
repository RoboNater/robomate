"""Check the static user-level MCP entry used by joined agents."""

from __future__ import annotations

import math
import sys
from typing import Any

from agent_hub_common.waits import FALLBACK_WAIT_S, HTTP_MARGIN_S, harness_profile
from robomate.mcp_config_files import Settings, Snapshot
from robomate.mcp_discovery import (
    OPENCODE_V1,
    OPENCODE_V2,
    get_node,
    server_keys,
    user_entry_present,
    user_paths,
)

_BUDGET = "HUB_MCP_TIMEOUT_S"
_CHECKED_HARNESSES = {"codex", "claude-code", "opencode", "antigravity"}


def _required_budget(harness: str, mode: str | None) -> float | None:
    """The budget a headless long-hold profile needs; None for any other launch.

    An interactive launch is never refused for a short budget: the operator is
    present, and #771 scopes the refusal to headless launches.
    """
    if mode is None or mode == "interactive":
        return None
    profile = harness_profile(harness, mode)
    if profile is None or profile.max_hold_s <= FALLBACK_WAIT_S:
        return None
    return profile.max_hold_s + HTTP_MARGIN_S


def _advertised_budget(harness: str, config: Settings) -> float | None:
    """The largest usable bridge budget any matching entry names, if it is readable."""
    candidates = (OPENCODE_V1, OPENCODE_V2) if harness == "opencode" else (server_keys(harness),)
    budgets: list[float] = []
    for keys in candidates:
        try:
            entry = get_node(config, keys)
        except ValueError:
            # An unusable layout beside a usable one is not this entry's budget.
            continue
        if not isinstance(entry, dict):
            continue
        env: Any = entry.get("environment" if harness == "opencode" else "env")
        raw = env.get(_BUDGET) if isinstance(env, dict) else None
        if isinstance(raw, str):
            try:
                budgets.append(float(raw))
            except ValueError:
                continue
        elif isinstance(raw, int | float) and not isinstance(raw, bool):
            budgets.append(float(raw))
    usable = [budget for budget in budgets if math.isfinite(budget) and budget > 0]
    return max(usable) if usable else None


def check(harness: str, mode: str | None = None) -> None:
    """Refuse a missing entry or, for a long-hold launch, a missing budget (#771).

    ``mode`` is the launch's real harness mode. Without it only registration is
    checked, which keeps a presence-only caller and an interactive launch from
    requiring a long-hold budget.
    """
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
    budget: float | None = None
    for path in paths:
        try:
            snapshot = Snapshot.read(path)
            config = snapshot.config()
            present = snapshot.original is not None and user_entry_present(harness, config)
        except (OSError, ValueError) as exc:
            uncertain = True
            print(f"warning: {harness}: cannot check user-level {entry}: {exc}", file=sys.stderr)
            continue
        if present:
            found = True
            advertised = _advertised_budget(harness, config)
            if advertised is not None and (budget is None or advertised > budget):
                budget = advertised
    if not found and not uncertain:
        raise ValueError(
            f"{harness}: missing {entry} in user-level config ({', '.join(map(str, paths))}); "
            f"run `robomate install {harness}` or see docs/mcp-setup-prompt.md"
        )
    required = _required_budget(harness, mode)
    if required is not None and found and not uncertain and (budget is None or budget < required):
        state = f"advertises {budget:g} s" if budget is not None else f"has no {_BUDGET}"
        raise ValueError(
            f"{harness}: the user-level {entry} {state} for the {mode} profile, which needs "
            f"at least {required:g} s; a launch would silently fall back to a "
            f"{FALLBACK_WAIT_S:g} s hold. Run `robomate install {harness}` or see "
            "docs/mcp-setup-prompt.md"
        )
