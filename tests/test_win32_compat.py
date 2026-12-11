"""pywin32 stays out; robomate-win32-compat does what mcp needs of it (#181).

pywin32 bundles adodbapi under LGPL-2.1. The root pyproject.toml excludes it,
and packages/win32_compat provides the calls mcp.os.win32.utilities makes to
keep each stdio server it spawns, with that server's descendants, in a
kill-on-close Job Object. The Windows tests drive mcp's own job code, so an mcp
release that needs a call the package lacks fails here instead of quietly
running without a job.
"""

from __future__ import annotations

import asyncio
import ctypes
import gc
import importlib.metadata
import os
import queue
import subprocess
import sys
import sysconfig
import threading
import tomllib
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any, cast

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent
from timing import LIVENESS_S, wait_until_sync

ROOT = Path(__file__).resolve().parents[1]

# What a pywin32 install leaves in site-packages.
PYWIN32_FILES = (
    "adodbapi",
    "pythonwin",
    "pywin32_system32",
    "pywin32.pth",
    "win32",
    "win32com",
    "win32comext",
)

SLEEP = f"import time; time.sleep({3 * LIVENESS_S})"
SLEEPER = [getattr(sys, "_base_executable", sys.executable), "-c", SLEEP]

# A stdio MCP server that spawns a grandchild and reports both PIDs: first to the
# file named by its argument, before any MCP traffic, so teardown can find them
# even if the handshake never completes; then through the pids tool.
SERVER = f"""
import os, subprocess, sys
from mcp.server.fastmcp import FastMCP

python = getattr(sys, "_base_executable", sys.executable)
grandchild = subprocess.Popen(
    [python, "-c", {SLEEP!r}],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
pids_text = f"{{os.getpid()}} {{grandchild.pid}}"
with open(sys.argv[1] + ".tmp", "w", encoding="utf-8") as pids_file:
    pids_file.write(pids_text)
os.replace(sys.argv[1] + ".tmp", sys.argv[1])
app = FastMCP("win32-compat")


@app.tool()
def pids() -> str:
    return pids_text


app.run()
"""

# Keep the normal client alive after collection so its exit cannot account for cleanup.
CLIENT = """
import asyncio, gc, os, sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main() -> None:
    mode, *args = sys.argv[1:]
    params = StdioServerParameters(command=sys.executable, args=["-I", *args])
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool("pids", {})
        print(result.content[0].text, flush=True)
        sys.stdin.readline()
        if mode == "abrupt":
            os._exit(0)


asyncio.run(main())
gc.collect()
print("closed", flush=True)
sys.stdin.readline()
"""

CHECK_INSTALL = f"""
import importlib
import importlib.metadata as metadata
import sys
import sysconfig
from pathlib import Path

assert Path(sys.prefix).resolve() == Path(sys.argv[1]).resolve()
site_dirs = {{Path(sysconfig.get_path(key)) for key in ("purelib", "platlib")}}
assert metadata.version("robomate")
assert not any(d.metadata["Name"].lower() == "pywin32" for d in metadata.distributions())
leftovers = [site / name for site in site_dirs for name in {PYWIN32_FILES!r}]
assert not [path for path in leftovers if path.exists()]


def check_origin(module_name, distribution_name):
    module = importlib.import_module(module_name)
    dist = metadata.distribution(distribution_name)
    path = Path(module.__file__).resolve()
    assert any(path.is_relative_to(site.resolve()) for site in site_dirs), (module_name, path)
    assert path in {{Path(f.locate()).resolve() for f in dist.files}}, (module_name, path)


for module, dist in (
    ("robomate", "robomate-cli"),
    ("agent_hub", "agent-hub"),
    ("agent_hub_common", "agent-hub-common"),
    ("mcp", "mcp"),
    ("worker_mcp", "worker-mcp"),
):
    check_origin(module, dist)
if sys.platform == "win32":
    for module in ("pywintypes", "win32api", "win32con", "win32job", "_robomate_win32"):
        check_origin(module, "robomate-win32-compat")
    import _robomate_win32, win32job
    assert win32job.CreateJobObject is _robomate_win32.CreateJobObject

from agent_hub_common.config import HubSettings

assets = Path(metadata.distribution("robomate").locate_file("robomate_assets"))
assert any(assets.is_relative_to(site) for site in site_dirs)
assert HubSettings.from_env({{}}).guides_dir == assets / "guides"
checkout = Path(sys.argv[2])
for folder in ("guides", "skills"):
    expected = {{
        path.relative_to(checkout / folder): path.read_text(encoding="utf-8")
        for path in (checkout / folder).rglob("*.md")
    }}
    actual = {{
        path.relative_to(assets / folder): path.read_text(encoding="utf-8")
        for path in (assets / folder).rglob("*.md")
    }}
    assert expected and actual == expected, folder
"""

CHECK_CATALOG = """
import asyncio
import os
import sys
import sysconfig
from pathlib import Path
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main():
    script = "robomate.exe" if sys.platform == "win32" else "robomate"
    command = Path(sysconfig.get_path("scripts")) / script
    params = StdioServerParameters(command=str(command), args=["mcp"], env=dict(os.environ))
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        names = {tool.name for tool in tools.tools}
        assert {"join", "await_assignment", "submit_result"} <= names, names


asyncio.run(main())
"""


@pytest.fixture
def installed_python() -> Path:
    value = os.environ.get("ROBOMATE_TEST_TOOL_PYTHON")
    if value is None:
        pytest.skip("set ROBOMATE_TEST_TOOL_PYTHON to check the uv tool environment")
    python = Path(value)
    assert python.is_absolute() and python.is_file(), python
    return python


def _run_installed_python(python: Path, script: str, *args: Path) -> None:
    result = subprocess.run(
        [str(python), "-I", "-c", script, *map(str, args)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=LIVENESS_S,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_tool_install_has_local_runtime_packages_and_assets(installed_python: Path) -> None:
    _run_installed_python(installed_python, CHECK_INSTALL, installed_python.parent.parent, ROOT)


def test_tool_install_serves_the_stdio_catalog(installed_python: Path) -> None:
    _run_installed_python(installed_python, CHECK_CATALOG)


def test_lockfile_excludes_pywin32() -> None:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert "pywin32" in lock["manifest"]["excludes"]
    packages = {package["name"]: package for package in lock["package"]}
    assert "pywin32" not in packages
    assert "robomate-win32-compat" in packages
    for name, package in packages.items():
        dependencies = {dependency["name"] for dependency in package.get("dependencies", [])}
        assert "pywin32" not in dependencies, name


def test_compat_package_carries_the_repository_license() -> None:
    # Compared as text, so a checkout's line endings don't matter.
    copy = (ROOT / "packages" / "win32_compat" / "LICENSE").read_text(encoding="utf-8")
    assert copy == (ROOT / "LICENSE").read_text(encoding="utf-8")


def test_environment_has_no_pywin32() -> None:
    with pytest.raises(importlib.metadata.PackageNotFoundError):
        importlib.metadata.distribution("pywin32")
    site_dirs = {Path(sysconfig.get_path(key)) for key in ("purelib", "platlib")}
    leftovers = [site / name for site in site_dirs for name in PYWIN32_FILES]
    assert [path for path in leftovers if path.exists()] == []


def test_win32_modules_are_the_compat_package() -> None:
    if sys.platform != "win32":  # in the body, so mypy skips the rest off Windows
        pytest.skip("mcp imports these modules on Windows only")
    import _robomate_win32
    import pywintypes
    import win32api
    import win32con
    import win32job

    importlib.metadata.distribution("robomate-win32-compat")
    home = Path(str(_robomate_win32.__file__)).parent
    for module in (pywintypes, win32api, win32con, win32job):
        assert Path(str(module.__file__)).parent == home, module.__name__
    assert win32job.CreateJobObject is _robomate_win32.CreateJobObject


def test_job_limit_structure_matches_the_win32_layout() -> None:
    if sys.platform != "win32":
        pytest.skip("kernel32 is Windows only")
    import _robomate_win32

    # sizeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION): 144 on 64-bit Windows, 112 on 32-bit.
    expected = 144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112
    assert ctypes.sizeof(_robomate_win32._ExtendedLimitInformation) == expected


def test_job_limits_round_trip() -> None:
    if sys.platform != "win32":
        pytest.skip("kernel32 is Windows only")
    import pywintypes
    import win32api
    import win32job

    job = win32job.CreateJobObject(None, "")
    try:
        info_class = win32job.JobObjectExtendedLimitInformation
        info = win32job.QueryInformationJobObject(job, info_class)
        kill_on_close = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        assert not info["BasicLimitInformation"]["LimitFlags"] & kill_on_close
        info["BasicLimitInformation"]["LimitFlags"] |= kill_on_close
        win32job.SetInformationJobObject(job, info_class, info)
        info = win32job.QueryInformationJobObject(job, info_class)
        assert info["BasicLimitInformation"]["LimitFlags"] & kill_on_close
        with pytest.raises(pywintypes.error) as raised:
            win32job.QueryInformationJobObject(job, 2)  # JobObjectBasicAccountingInformation
        assert raised.value.winerror == 87
    finally:
        win32api.CloseHandle(job)


def test_win32_errors_carry_code_function_and_message() -> None:
    if sys.platform != "win32":
        pytest.skip("kernel32 is Windows only")
    import pywintypes
    import win32api
    import win32con

    with pytest.raises(pywintypes.error) as raised:
        win32api.OpenProcess(win32con.PROCESS_TERMINATE, False, 0)  # the idle process
    assert raised.value.winerror == 87  # ERROR_INVALID_PARAMETER
    assert raised.value.funcname == "OpenProcess"
    assert raised.value.strerror


@pytest.fixture
def processes() -> Iterator[_Processes]:
    tracked = _Processes()
    try:
        yield tracked
    finally:
        tracked.cleanup()


def test_mcp_job_object_holds_and_terminates_a_child(processes: _Processes) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows Job Objects")
    import pywintypes
    import win32api
    import win32job
    from mcp.os.win32 import utilities

    child = processes.watch(processes.spawn(SLEEPER).pid)
    job = utilities._create_job_object()
    assert isinstance(job, pywintypes.PyHANDLE)
    stand_in = SimpleNamespace(pid=child.pid)
    utilities._maybe_assign_process_to_job(cast(Any, stand_in), job)
    assert stand_in._job_object is job
    assert child.in_job(job)

    win32job.TerminateJobObject(job, 1)
    assert child.exited_within(LIVENESS_S)
    win32api.CloseHandle(job)
    assert not job


@pytest.mark.parametrize("close", ["CloseHandle", "collection"])
def test_closing_the_job_handle_kills_its_processes(processes: _Processes, close: str) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows Job Objects")
    import win32api
    import win32con
    import win32job

    job = win32job.CreateJobObject(None, "")
    info_class = win32job.JobObjectExtendedLimitInformation
    info = win32job.QueryInformationJobObject(job, info_class)
    info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, info_class, info)
    child = processes.watch(processes.spawn(SLEEPER).pid)
    access = win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE
    process_handle = win32api.OpenProcess(access, False, child.pid)
    win32job.AssignProcessToJobObject(job, process_handle)
    win32api.CloseHandle(process_handle)
    assert not child.exited_within(0)

    if close == "CloseHandle":
        win32api.CloseHandle(job)
        assert not job
        win32api.CloseHandle(job)  # a second close is a no-op, never a reused value's close
    else:
        del job
        gc.collect()
    assert child.exited_within(LIVENESS_S)


def test_failed_assignment_closes_the_job() -> None:
    if sys.platform != "win32":
        pytest.skip("Windows Job Objects")
    from mcp.os.win32 import utilities

    job = utilities._create_job_object()
    assert job is not None
    stand_in = SimpleNamespace(pid=0)  # OpenProcess fails on the idle process
    utilities._maybe_assign_process_to_job(cast(Any, stand_in), job)
    assert not hasattr(stand_in, "_job_object")
    assert not job  # mcp closed it, and nothing is left for collection to close again


def test_abrupt_client_death_kills_server_and_grandchild(
    processes: _Processes, tmp_path: Path
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows Job Objects")
    _check_subprocess_client(Path(sys.executable), "abrupt", processes, tmp_path)


@pytest.mark.parametrize("mode", ["normal", "abrupt"])
def test_tool_install_cleans_up_the_stdio_process_tree(
    installed_python: Path, mode: str, processes: _Processes, tmp_path: Path
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows Job Objects")
    _check_subprocess_client(installed_python, mode, processes, tmp_path)


def _check_subprocess_client(
    python: Path, mode: str, processes: _Processes, tmp_path: Path
) -> None:
    server_script = tmp_path / "server.py"
    server_script.write_text(SERVER, encoding="utf-8")
    client_script = tmp_path / "client.py"
    client_script.write_text(CLIENT, encoding="utf-8")
    pids_path = tmp_path / "pids.txt"
    stderr_path = tmp_path / "client-stderr.txt"
    # A file, not a pipe: the server inherits the client's stderr and outlives it
    # if the job fails, and an orphan holding a pipe would block reading it.
    with stderr_path.open("w", encoding="utf-8") as stderr:
        client = processes.spawn(
            [str(python), "-I", str(client_script), mode, str(server_script), str(pids_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            encoding="utf-8",
        )
    assert client.stdin is not None and client.stdout is not None
    server, grandchild = processes.watch_pids_file(pids_path)

    line = _readline_within(client.stdout)
    diagnostics = stderr_path.read_text(encoding="utf-8", errors="replace")
    assert line == f"{server.pid} {grandchild.pid}\n", diagnostics
    assert not server.exited_within(0)
    assert not grandchild.exited_within(0)

    client.stdin.write("\n")
    client.stdin.flush()
    if mode == "abrupt":
        assert client.wait(LIVENESS_S) == 0
    else:
        line = _readline_within(client.stdout)
        assert line == "closed\n", stderr_path.read_text(encoding="utf-8", errors="replace")
    assert server.exited_within(LIVENESS_S)
    assert grandchild.exited_within(LIVENESS_S)
    if mode == "normal":
        assert client.poll() is None
        client.stdin.close()
        assert client.wait(LIVENESS_S) == 0


async def test_normal_shutdown_kills_the_grandchild_on_collection(
    processes: _Processes, tmp_path: Path
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows Job Objects")
    server_script = tmp_path / "server.py"
    server_script.write_text(SERVER, encoding="utf-8")
    pids_path = tmp_path / "pids.txt"
    params = StdioServerParameters(
        command=sys.executable, args=["-I", str(server_script), str(pids_path)]
    )
    async with asyncio.timeout(LIVENESS_S):
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            # Watched before the handshake, so teardown can stop them if it hangs.
            _, grandchild = await asyncio.to_thread(processes.watch_pids_file, pids_path)
            await session.initialize()
            result = await session.call_tool("pids", {})
            content = result.content[0]
            assert isinstance(content, TextContent)
            assert int(content.text.split()[1]) == grandchild.pid

    # mcp closes the job only when it has to terminate the server. After a clean
    # exit, collecting the process object closes the job, as pywin32's PyHANDLE does.
    gc.collect()
    assert grandchild.exited_within(LIVENESS_S)


def test_watch_pids_file_retries_a_read_denied_mid_write(
    processes: _Processes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A denial while reading pids.txt means "not there yet", not a failure (#902)."""
    path = tmp_path / "pids.txt"
    path.write_text("1234 5678", encoding="utf-8")
    recorded: list[int] = []

    # Windows process handles are not needed to check the read; record the PIDs.
    def record(pid: int) -> Any:
        recorded.append(pid)
        return pid

    monkeypatch.setattr(processes, "watch", record)
    real_read_text = Path.read_text
    denials = 0

    def deny_twice(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal denials
        if denials < 2:
            denials += 1
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny_twice)
    processes.watch_pids_file(path)
    assert recorded == [1234, 5678]
    assert denials == 2


def test_watch_pids_file_waits_out_a_writer_that_denies_share_access(
    processes: _Processes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer holding pids.txt open without sharing must not fail the watch (#902)."""
    if sys.platform != "win32":  # in the body, so mypy skips the rest off Windows
        pytest.skip("Windows share-mode semantics")
    first, second = processes.spawn(SLEEPER).pid, processes.spawn(SLEEPER).pid
    path = tmp_path / "pids.txt"
    path.write_text(f"{first} {second}", encoding="utf-8")
    kernel32, handle = _hold_without_sharing(path)
    real_read_text = Path.read_text
    denied = threading.Event()
    reads = 0

    def deny_while_held(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal reads
        reads += 1
        try:
            return real_read_text(self, *args, **kwargs)
        except PermissionError:
            denied.set()
            raise

    monkeypatch.setattr(Path, "read_text", deny_while_held)

    def release() -> None:
        # Deterministic opposite of a timing budget: the handle closes only
        # after the watcher has actually met the denied read.
        denied.wait(LIVENESS_S)
        kernel32.CloseHandle(handle)

    releaser = threading.Thread(target=release, daemon=True)
    releaser.start()
    try:
        server, grandchild = processes.watch_pids_file(path)
    finally:
        denied.set()  # release the handle even if the watch failed before a read
        releaser.join(LIVENESS_S)
    assert (server.pid, grandchild.pid) == (first, second)
    # A valid file is read on the first attempt, so two reads mean the watcher
    # waited out a real denial instead of never meeting one.
    assert reads >= 2


def _hold_without_sharing(path: Path) -> tuple[Any, Any]:
    """Hold `path` open for writing with no share mode, as a writer mid-write does.

    Every other open fails with a sharing violation (EACCES to Python) until
    `CloseHandle` is called on the returned handle.
    """
    if sys.platform != "win32":
        raise RuntimeError("Windows only")
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    generic_write, open_existing = 0x40000000, 3
    handle = kernel32.CreateFileW(str(path), generic_write, 0, None, open_existing, 0, None)
    assert handle != wintypes.HANDLE(-1).value, ctypes.get_last_error()
    return kernel32, handle


def _readline_within(stream: IO[str]) -> str:
    """Read a line with a liveness bound; teardown's kill ends the read."""
    lines: queue.Queue[str] = queue.Queue()
    threading.Thread(target=lambda: lines.put(stream.readline()), daemon=True).start()
    try:
        return lines.get(timeout=LIVENESS_S)
    except queue.Empty:
        raise TimeoutError(f"no line within {LIVENESS_S:g} s") from None


SYNCHRONIZE = 0x00100000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
WAIT_OBJECT_0 = 0


def _kernel32() -> Any:
    if sys.platform != "win32":
        raise RuntimeError("Windows only")
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.c_void_p]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    return k32


class _Watched:
    """An open handle on a test process, so its PID cannot be reused under the test."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        access = SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE
        self.handle = _kernel32().OpenProcess(access, False, pid)
        if not self.handle:
            raise OSError(f"cannot open process {pid}")

    def exited_within(self, seconds: float) -> bool:
        return bool(_kernel32().WaitForSingleObject(self.handle, int(seconds * 1000)) == 0)

    def in_job(self, job: object) -> bool:
        member = ctypes.c_int()
        if not _kernel32().IsProcessInJob(self.handle, int(cast(Any, job)), ctypes.byref(member)):
            raise OSError(f"IsProcessInJob failed for {self.pid}")
        return bool(member.value)

    def kill(self) -> None:
        if self.handle:
            if not self.exited_within(0):
                _kernel32().TerminateProcess(self.handle, 1)
            _kernel32().CloseHandle(self.handle)
            self.handle = None


class _Processes:
    """Every process a test starts or watches, killed at teardown even on failure."""

    def __init__(self) -> None:
        self.spawned: list[subprocess.Popen[Any]] = []
        self.watched: list[_Watched] = []

    def spawn(self, args: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
        process = subprocess.Popen(args, **kwargs)
        self.spawned.append(process)
        return process

    def watch(self, pid: int) -> _Watched:
        watched = _Watched(pid)
        self.watched.append(watched)
        return watched

    def watch_pids_file(self, path: Path) -> tuple[_Watched, _Watched]:
        """Watch the server and grandchild a SERVER script reports in its PID file.

        The writer creates the file under a temporary name and replaces it
        atomically, but on Windows the rename and scanners hold the name with
        DELETE access for a moment, and Python's open() does not pass
        FILE_SHARE_DELETE (#902), so a read can fail with PermissionError. A
        file that is not readable and complete yet is "not there yet": keep
        waiting until the deadline instead of failing.
        """

        def pids() -> tuple[int, int] | None:
            try:
                server_pid, grandchild_pid = map(int, path.read_text(encoding="utf-8").split())
            except (OSError, ValueError):
                return None
            return server_pid, grandchild_pid

        found = wait_until_sync(pids, f"{path} contains the MCP process IDs")
        assert found is not None
        server_pid, grandchild_pid = found
        return self.watch(server_pid), self.watch(grandchild_pid)

    def cleanup(self) -> None:
        for watched in self.watched:
            watched.kill()
        for process in self.spawned:
            if process.poll() is None:
                process.kill()
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
            process.wait(LIVENESS_S)
