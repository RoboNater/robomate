"""Inspect a local robomate MCP process using only initialize and tools/list."""

from __future__ import annotations

import os
import signal
import sys
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from anyio.streams.text import TextReceiveStream
from mcp import ClientSession
from mcp.os.win32.utilities import get_windows_executable_command
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage
from worker_mcp.install_probe import PROBE_CAPABILITY, PROBE_ENV

# The wrapper starts the requested process only after it belongs to the job.
# Read just the gate byte so the bridge inherits the rest of the MCP stream.
_WINDOWS_GATE = """
import os, subprocess, sys
if os.read(0, 1) == b'1':
    sys.exit(subprocess.call(sys.argv[1:], stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr))
"""


class ProbeError(ValueError):
    """The bridge could not be queried."""


@dataclass(frozen=True)
class Catalog:
    server: dict[str, Any]
    source: dict[str, Any]
    schemas: dict[str, dict[str, Any]]
    tools: list[dict[str, Any]]


@asynccontextmanager
async def _process(
    argv: list[str], cwd: Path, env: dict[str, str], stderr_fd: int
) -> AsyncIterator[anyio.abc.Process]:
    job = None
    windows = sys.platform == "win32"
    if windows:
        win32api = import_module("win32api")
        win32con = import_module("win32con")
        win32job = import_module("win32job")

        job = win32job.CreateJobObject(None, "")
        try:
            info = win32job.QueryInformationJobObject(
                job, win32job.JobObjectExtendedLimitInformation
            )
            info["BasicLimitInformation"]["LimitFlags"] |= (
                win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            )
            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        except BaseException:
            win32api.CloseHandle(job)
            raise
        argv = [
            getattr(sys, "_base_executable", sys.executable),
            "-I",
            "-S",
            "-c",
            _WINDOWS_GATE,
            get_windows_executable_command(argv[0]),
            *argv[1:],
        ]
    try:
        process = await anyio.open_process(
            argv, cwd=cwd, env=env, stderr=stderr_fd, start_new_session=job is None
        )
        try:
            if job is not None:
                handle = win32api.OpenProcess(
                    win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, process.pid
                )
                try:
                    win32job.AssignProcessToJobObject(job, handle)
                finally:
                    win32api.CloseHandle(handle)
                assert process.stdin is not None
                await process.stdin.send(b"1")
            yield process
        finally:
            # Run on both successful exchanges and cancellation. A descendant
            # may still hold stdout when the immediate child has already exited.
            with anyio.CancelScope(shield=True):
                try:
                    if sys.platform != "win32":
                        with suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                    elif job is not None:
                        win32job.TerminateJobObject(job, 1)
                finally:
                    if process.returncode is None:
                        with suppress(ProcessLookupError):
                            process.kill()
                    await process.aclose()
    finally:
        if job is not None:
            win32api.CloseHandle(job)


@asynccontextmanager
async def _transport(
    process: anyio.abc.Process,
) -> AsyncIterator[
    tuple[
        MemoryObjectReceiveStream[SessionMessage | Exception],
        MemoryObjectSendStream[SessionMessage],
    ]
]:
    receive_in, receive_out = anyio.create_memory_object_stream[SessionMessage | Exception]()
    send_in, send_out = anyio.create_memory_object_stream[SessionMessage]()
    stdout, stdin = process.stdout, process.stdin
    assert stdout is not None and stdin is not None

    async def receive() -> None:
        buffer = ""
        async with receive_in:
            async for chunk in TextReceiveStream(stdout, encoding="utf-8"):
                lines = (buffer + chunk).split("\n")
                buffer = lines.pop()
                for line in lines:
                    try:
                        message = SessionMessage(JSONRPCMessage.model_validate_json(line))
                    except ValueError as exc:
                        await receive_in.send(exc)
                    else:
                        await receive_in.send(message)

    async def send() -> None:
        async with send_out:
            async for message in send_out:
                raw = message.message.model_dump_json(by_alias=True, exclude_none=True)
                await stdin.send((raw + "\n").encode("utf-8"))

    async with receive_out, send_in, anyio.create_task_group() as tasks:
        tasks.start_soon(receive)
        tasks.start_soon(send)
        try:
            yield receive_out, send_in
        finally:
            tasks.cancel_scope.cancel()


@asynccontextmanager
async def bridge_session(
    argv: list[str], cwd: Path, env: dict[str, str]
) -> AsyncIterator[ClientSession]:
    """Open a real MCP bridge for a scripted worker and reap it on exit."""
    with tempfile.TemporaryFile() as stderr:
        async with (
            _process(argv, cwd, env, stderr.fileno()) as process,
            _transport(process) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            yield session


async def _exchange(process: anyio.abc.Process, timeout: float) -> Catalog:
    async with _transport(process) as (read, write):
        with anyio.fail_after(timeout):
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
                    raise ValueError("tools/list returned an empty catalog or duplicate names")
                return Catalog(
                    init.serverInfo.model_dump(exclude_none=True),
                    (init.capabilities.experimental or {}).get(PROBE_CAPABILITY, {}),
                    schemas,
                    [tool.model_dump(by_alias=True, exclude_none=True) for tool in tools],
                )


async def _probe(argv: list[str], cwd: Path, timeout: float, path: str | None) -> Catalog:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("HUB_", "ROBOMATE_"))
        and key.upper() not in {"AGENT_NAME", "OPENCODE_CONFIG_CONTENT"}
    }
    if path is not None:
        env.pop("VIRTUAL_ENV", None)
        env.pop("UV_RUN_RECURSION_DEPTH", None)
        env["PATH"] = path
    env[PROBE_ENV] = "1"
    # On Windows a terminated descendant can briefly retain its inherited
    # handle. Let the OS remove the capture file when the last handle closes.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as stderr:
        try:
            async with _process(argv, cwd, env, stderr.fileno()) as process:
                return await _exchange(process, timeout)
        except Exception as exc:
            stderr.seek(0)
            detail = stderr.read()[-2000:].strip()
            error = _first_error(exc)
            reason = (
                f"timed out after {timeout:g} s" if isinstance(error, TimeoutError) else str(error)
            )
            message = f"MCP stdio probe of {argv[0]} failed: {reason}"
            raise ProbeError(f"{message}\n{detail}" if detail else message) from exc


def _first_error(exc: BaseException) -> BaseException:
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return exc


def probe(argv: list[str], cwd: Path, *, timeout: float = 30, path: str | None = None) -> Catalog:
    return anyio.run(_probe, argv, cwd, timeout, path)
