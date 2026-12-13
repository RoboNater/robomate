"""Compare each server entry's advertised budget with its client timeout."""

from __future__ import annotations

import math
from typing import Any

from agent_hub_common.waits import FALLBACK_WAIT_S, HTTP_MARGIN_S, harness_profile

BUDGET_KEY = "HUB_MCP_TIMEOUT_S"


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def timeout_problems(harness: str, entry: dict[str, Any], mode: str | None) -> list[str]:
    profile = harness_profile(harness, mode)
    if profile is None or profile.timeout is None or profile.max_hold_s <= FALLBACK_WAIT_S:
        return []
    timeout = profile.timeout
    call_field = timeout.call_field
    raw = entry.get(timeout.field, timeout.default)
    if call_field is not None and isinstance(raw, dict):
        raw = raw.get(call_field, timeout.default)
        label = timeout.label
    else:
        # A scalar entry (the deprecated 1.x form) has no subfield to name.
        label = timeout.field
    client = _number(raw) if isinstance(raw, int | float) else None
    if harness == "antigravity" and client == 0:
        client = timeout.default
    unlimited = harness == "antigravity" and client is not None and client < 0
    if client is not None:
        client /= timeout.units_per_second
    env = entry.get("environment" if harness == "opencode" else "env", {})
    advertised = _number(env.get(BUDGET_KEY)) if isinstance(env, dict) else None
    required = profile.max_hold_s + HTTP_MARGIN_S
    problems = []
    if not unlimited and (client is None or client < required):
        problems.append(f"{label} must allow at least {required:g} s")
    if advertised is None or advertised < required:
        problems.append(f"{BUDGET_KEY} must advertise at least {required:g} s")
    elif not unlimited and client is not None and advertised > client:
        problems.append(f"{BUDGET_KEY}={advertised:g} s exceeds {label} ({client:g} s)")
    return problems
