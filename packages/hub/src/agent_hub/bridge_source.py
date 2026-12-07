"""Where an agent's MCP bridge code came from (#814).

The hub and its agents' bridges can run from different installs: the hub from
the checkout a scripted run was started in, the bridges from whatever
``robomate mcp`` is on the harness PATH. The hub records the identity each
bridge reports at join so a run manifest shows it beside the hub's own
revision, and warns when a reported commit differs from the hub's.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

# The identity `worker_mcp.install_probe.source_identity()` reports. Unknown
# keys are ignored rather than refused so a newer bridge can add fields, and
# the values are bounded because they end up in durable hub records.
BRIDGE_SOURCE_KEYS = ("version", "checkout", "revision", "dirty", "installation")
MAX_SOURCE_TEXT = 1024
_SHA_RE = re.compile(r"[0-9a-f]{40}")


def sanitize_bridge_source(raw: object) -> dict[str, Any] | None:
    """Validate one bridge's reported source identity, keeping known fields.

    Raises `ValueError` for a malformed value so a bridge bug is visible at
    join instead of writing an unusable record. An empty or absent report
    stays None: the bridge did not say where it came from.
    """

    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("bridge source must be an object")
    cleaned: dict[str, Any] = {}
    for key in BRIDGE_SOURCE_KEYS:
        value = raw.get(key)
        if value is None:
            continue
        if key == "dirty":
            if not isinstance(value, bool):
                raise ValueError("bridge source dirty must be a boolean")
            cleaned[key] = value
            continue
        if not isinstance(value, str) or len(value) > MAX_SOURCE_TEXT:
            raise ValueError(f"bridge source {key} must be a string of at most 1024 characters")
        cleaned[key] = value
    return cleaned or None


def bridge_revision_warning(source: Mapping[str, Any] | None, hub_revision: str) -> str | None:
    """Name a bridge commit that differs from the hub's own, if both are known."""

    revision = source.get("revision") if source is not None else None
    if not isinstance(revision, str):
        return None
    bridge = revision.strip().lower()
    hub = hub_revision.strip().lower()
    if _SHA_RE.fullmatch(bridge) and _SHA_RE.fullmatch(hub) and bridge != hub:
        return f"bridge revision mismatch (bridge {bridge}, hub {hub})"
    return None
