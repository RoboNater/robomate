#!/usr/bin/env python3
"""Measure the robomate MCP tool catalog without a hub (M6 Step 1b).

Builds the combined bridge with ``create_worker_mcp(..., include_orchestrator=True)``
and calls its in-process ``list_tools()``. No hub, token, or network is used.

The compact array bytes are the UTF-8 encoding of ``json.dumps`` of the full
tool array with compact separators (the same serialization used for the M6
baseline in docs/development/implementation-plan-mvp-m6.md). Description bytes
are each tool's UTF-8 description text; inputSchema bytes are each tool's
compact JSON schema.

    uv run --locked python dev/measure-tool-catalog.py
    uv run --locked python dev/measure-tool-catalog.py --format json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from worker_mcp.tools import create_worker_mcp


def _compact_bytes(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":")).encode("utf-8"))


def measure_tools(tools: list[Any]) -> dict[str, Any]:
    """Return the catalog byte totals and per-tool breakdown for ``tools``."""

    array = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]
    per_tool = []
    for tool in sorted(tools, key=lambda item: item.name):
        description = tool.description or ""
        per_tool.append(
            {
                "name": tool.name,
                "compact_bytes": _compact_bytes(
                    tool.model_dump(mode="json", by_alias=True, exclude_none=True)
                ),
                "input_schema_bytes": _compact_bytes(tool.inputSchema),
                "description_bytes": len(description.encode("utf-8")),
            }
        )
    return {
        "tool_count": len(tools),
        "array_bytes": _compact_bytes(array),
        "input_schema_bytes": sum(item["input_schema_bytes"] for item in per_tool),
        "description_bytes": sum(item["description_bytes"] for item in per_tool),
        "per_tool": per_tool,
    }


async def probe() -> dict[str, Any]:
    """Inspect the combined bridge's tool list with no hub available."""

    async def unavailable() -> Any:
        raise RuntimeError("tool catalog measurement does not use a hub")

    server = create_worker_mcp(unavailable, server_name="robomate", include_orchestrator=True)
    tools = await server.list_tools()
    return measure_tools(tools)


def render_text(data: dict[str, Any]) -> str:
    lines = [
        "MCP tool catalog (create_worker_mcp(include_orchestrator=True))",
        "",
        f"tools:              {data['tool_count']}",
        f"compact array:      {data['array_bytes']} bytes",
        f"inputSchema total:  {data['input_schema_bytes']} bytes",
        f"description total:  {data['description_bytes']} bytes",
        "",
        "per tool:",
    ]
    width = max((len(item["name"]) for item in data["per_tool"]), default=4)
    lines.append(f"  {'tool'.ljust(width)}  {'compact':>8}  {'schema':>8}  {'desc':>6}")
    for item in data["per_tool"]:
        lines.append(
            f"  {item['name'].ljust(width)}  {item['compact_bytes']:>8}"
            f"  {item['input_schema_bytes']:>8}  {item['description_bytes']:>6}"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    data = asyncio.run(probe())
    if args.format == "json":
        sys.stdout.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(render_text(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
