"""Inspect a local robomate MCP process using only initialize and tools/list."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from worker_mcp.install_probe import PROBE_CAPABILITY, PROBE_ENV


@dataclass(frozen=True)
class Catalog:
    server: dict[str, Any]
    source: dict[str, Any]
    schemas: dict[str, dict[str, Any]]
    tools: list[dict[str, Any]]


async def _probe(argv: list[str], cwd: Path, timeout: float, path: str | None) -> Catalog:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("HUB_", "ROBOMATE_"))
        and key.upper() not in {"AGENT_NAME", "OPENCODE_CONFIG_CONTENT"}
    }
    if path is not None:
        if path != env.get("PATH"):
            env.pop("VIRTUAL_ENV", None)
        env["PATH"] = path
    env[PROBE_ENV] = "1"
    with (
        tempfile.TemporaryDirectory(prefix="robomate-probe-") as scratch,
        (Path(scratch) / "stderr.log").open("w+", encoding="utf-8", errors="replace") as stderr,
    ):
        try:
            params = StdioServerParameters(command=argv[0], args=argv[1:], env=env, cwd=cwd)
            with anyio.fail_after(timeout):
                async with stdio_client(params, errlog=stderr) as (read, write):
                    async with ClientSession(read, write) as session:
                        init = await session.initialize()
                        tools = []
                        cursor = None
                        seen_cursors = set()
                        while True:
                            page = await session.list_tools(cursor=cursor)
                            tools.extend(page.tools)
                            cursor = page.nextCursor
                            if cursor is None:
                                break
                            if cursor in seen_cursors:
                                raise ValueError("tools/list repeated a pagination cursor")
                            seen_cursors.add(cursor)
                        schemas = {tool.name: tool.inputSchema for tool in tools}
                        if not schemas or len(schemas) != len(tools):
                            raise ValueError(
                                "tools/list returned an empty catalog or duplicate names"
                            )
                        return Catalog(
                            init.serverInfo.model_dump(exclude_none=True),
                            (init.capabilities.experimental or {}).get(PROBE_CAPABILITY, {}),
                            schemas,
                            [tool.model_dump(by_alias=True, exclude_none=True) for tool in tools],
                        )
        except Exception as exc:
            stderr.seek(0)
            detail = stderr.read()[-2000:].strip()
            reason = "timed out" if isinstance(exc, TimeoutError) else str(_first_error(exc))
            message = f"MCP stdio probe of {argv[0]} failed: {reason}"
            raise ValueError(f"{message}\n{detail}" if detail else message) from exc


def _first_error(exc: BaseException) -> BaseException:
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return exc


def probe(argv: list[str], cwd: Path, *, timeout: float = 30, path: str | None = None) -> Catalog:
    return anyio.run(_probe, argv, cwd, timeout, path)
