#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Install or upgrade robomate with the revision's locked runtime pins.

The same command works on POSIX and Windows:

    uv run --no-project https://raw.githubusercontent.com/ghcaveman/robomate/main/scripts/install-tool.py

 Options:
     --ref <sha|branch|tag>   Revision to install (default: main).
     --repository <url|path>  Git source (default: https://github.com/RoboNater/robomate).

By default choose the highest final vX.Y.Z tag, falling back to main before
the first release. Refuse possible downgrades unless --ref is explicit.
A revision other than a full 40-character commit SHA is resolved as a branch,
then as a tag. The install is first staged in a temporary tool directory and
verified there, so a failure never touches the existing robomate tool. The real
install then upgrades in place: this script never passes --force.

Exit codes: 0 installed and verified; 1 a step failed; 2 usage error. A
temporary directory that cannot be removed is reported on stderr.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

PROG = "install-tool.py"
<<<<<<< HEAD
 DEFAULT_REPOSITORY = "https://github.com/RoboNater/robomate"
MINIMUM_UV = (0, 12, 18)

# uv reads these from the caller's environment; the flags this script passes
# must be the only ones in effect.
CLEARED_UV_VARIABLES = ("UV_CONSTRAINT", "UV_OVERRIDE", "UV_EXCLUDE", "UV_BUILD_CONSTRAINT")

# Keep equal to PYWIN32_FILES in tests/test_win32_compat.py.
PYWIN32_FILES = (
    "adodbapi",
    "pythonwin",
    "pywin32_system32",
    "pywin32.pth",
    "win32",
    "win32com",
    "win32comext",
)

STEP_TITLES = {
    1: "check tools",
    2: "resolve ref",
    3: "export pins",
    4: "staged install and verification",
    5: "install",
    6: "verify install",
}

UNCHANGED = (
    "Your existing robomate install was not changed. Fix the problem and run the command again."
)
STOP_FIRST = (
    "Stop any running hubs and agents, then run the command again. If uv says the robomate "
    "executable belongs to another program, move or remove that executable first."
)
UNINSTALL = (
    "The install does not match the requested revision. Run `uv tool uninstall robomate`, "
    "then run the command again."
)
# What an agent or service that started robomate needs once robomate is stopped.
RESTART_STARTER = (
    "An agent or service that started robomate may need restarting or reloading after the "
    "upgrade to use robomate again (for OpenCode, run `opencode reload`)."
)

# robomate's own launchers in the uv tool bin directory. That directory is shared
# with other tools, and often with uv itself, so nothing else in it is robomate.
ROBOMATE_LAUNCHERS = ("robomate.exe", "robomate.cmd", "robomate.bat")

# Run with the installed interpreter and `-I`, so only the tool environment's
# distributions are visible. The placeholder is replaced with PYWIN32_FILES.
CHECK_INSTALL = r"""
import importlib.metadata
import json
import pathlib
import re
import sys
import sysconfig
import tomllib

PYWIN32_FILES = __PYWIN32_FILES__


def fail(message):
    print(message, file=sys.stderr)
    raise SystemExit(1)


def canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()


sha, constraints_path, checkout = sys.argv[1], pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3])

try:
    robomate = importlib.metadata.distribution("robomate")
except importlib.metadata.PackageNotFoundError:
    fail("the robomate distribution is not installed")

try:
    direct_url = json.loads(robomate.read_text("direct_url.json") or "null")
except (OSError, ValueError):
    fail("robomate has no readable direct_url.json")
commit = ((direct_url or {}).get("vcs_info") or {}).get("commit_id")
if commit is None:
    fail("direct_url.json does not record a git commit")
if commit.lower() != sha.lower():
    fail(f"direct_url.json records commit {commit}, not {sha}")

workspace = set()
for pyproject in checkout.rglob("pyproject.toml"):
    try:
        project = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project", {})
    except (OSError, tomllib.TOMLDecodeError):
        continue
    name = project.get("name")
    if name:
        workspace.add(canonical(name))
if "robomate" not in workspace:
    fail(f"the fetched checkout {checkout} declares no robomate package")

pins = {}
for line in constraints_path.read_text(encoding="utf-8").splitlines():
    match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s;\\]+)", line)
    if match:
        pins[canonical(match.group(1))] = match.group(2)

names = [canonical(d.metadata.get("Name") or "") for d in importlib.metadata.distributions()]
if "pywin32" in names:
    fail("the pywin32 distribution is installed")

for site in {pathlib.Path(sysconfig.get_path(key)) for key in ("purelib", "platlib")}:
    for name in PYWIN32_FILES:
        if (site / name).exists():
            fail(f"the pywin32 file {site / name} is installed")

for distribution in importlib.metadata.distributions():
    name = distribution.metadata.get("Name")
    if not name:
        continue
    key = canonical(name)
    if key in workspace:
        continue
    version = distribution.version
    if key not in pins:
        fail(f"{name} {version} is installed but the fetched revision does not pin it")
    if pins[key] != version:
        fail(f"{name} {version} is installed, but the lock pins {pins[key]}")

print(json.dumps({"version": robomate.version, "commit": commit}))
"""


class Failure(Exception):
    """A numbered step failed, with the operator-facing cause and detail.

    ``not_started`` marks a step refused before it changed anything: it is
    reported as not started, with the unchanged-install guidance.
    """

    def __init__(
        self, step: int, cause: str, detail: str | None = None, *, not_started: bool = False
    ) -> None:
        super().__init__(cause)
        self.step = step
        self.cause = cause
        self.detail = detail
        self.not_started = not_started


def fail(step: int, cause: str, detail: str | None = None, *, not_started: bool = False) -> None:
    raise Failure(step, cause, detail, not_started=not_started)


def output_of(done: subprocess.CompletedProcess[str]) -> str:
    return (done.stderr or "").strip() or (done.stdout or "").strip()


def run(
    command: list[str],
    step: int,
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    not_started: bool = False,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        fail(step, f"could not run {command[0]}: {exc}", not_started=not_started)


def uv_environment(overrides: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for name in CLEARED_UV_VARIABLES:
        env.pop(name, None)
    if overrides:
        env.update(overrides)
    return env


def find_git() -> str:
    git = shutil.which("git")
    if git is None:
        fail(1, "git was not found on PATH")
    done = run([git, "--version"], 1)
    if done.returncode != 0:
        fail(1, f"git --version exited {done.returncode}", output_of(done))
    return git


def find_uv() -> str:
    uv = os.environ.get("UV") or shutil.which("uv")
    if not uv:
        fail(1, "uv was not found: the UV environment variable and PATH do not name it")
    return uv


def require_uv_version(uv: str) -> None:
    done = run([uv, "--version"], 1, env=uv_environment())
    if done.returncode != 0:
        fail(1, f"uv --version exited {done.returncode}", output_of(done))
    match = re.search(r"\buv (\d+)\.(\d+)\.(\d+)", done.stdout)
    if match is None:
        fail(1, "could not read the uv version", done.stdout.strip())
    version = tuple(int(part) for part in match.groups())
    if version < MINIMUM_UV:
        minimum = ".".join(str(part) for part in MINIMUM_UV)
        found = ".".join(str(part) for part in version)
        fail(1, f"uv {found} is too old; robomate needs uv {minimum} or later")


def ls_remote(git: str, repository: str, kind: str, *patterns: str) -> list[tuple[str, str]]:
    done = run([git, "ls-remote", kind, repository, *patterns], 2)
    if done.returncode != 0:
        fail(2, f"git ls-remote failed for {repository}", output_of(done))
    refs = []
    for line in done.stdout.splitlines():
        sha, _, name = line.partition("\t")
        if sha and name:
            refs.append((name, sha))
    return refs


def default_revision(git: str, repository: str) -> tuple[str, str]:
    tags = dict(ls_remote(git, repository, "--tags"))
    finals = {
        tuple(map(int, match.groups())): name
        for name in tags
        if (match := re.fullmatch(r"refs/tags/v([0-9]+)\.([0-9]+)\.([0-9]+)", name))
    }
    if not finals:
        print("No final release tags found. Installing main.")
        return "main", resolve_ref(git, repository, "main")
    name = finals[max(finals)]
    return name.removeprefix("refs/tags/"), tags.get(name + "^{}", tags[name])


def resolve_ref(git: str, repository: str, ref: str) -> str:
    if re.fullmatch(r"[0-9a-fA-F]{40}", ref):
        return ref
    branch = [
        sha
        for name, sha in ls_remote(git, repository, "--heads", f"refs/heads/{ref}")
        if name == f"refs/heads/{ref}"
    ]
    if branch:
        return branch[0]
    # No pattern: git includes each annotated tag's peeled commit line, which a
    # single tag pattern does not.
    tags = ls_remote(git, repository, "--tags")
    peeled = [sha for name, sha in tags if name == f"refs/tags/{ref}^{{}}"]
    if peeled:
        return peeled[0]
    direct = [sha for name, sha in tags if name == f"refs/tags/{ref}"]
    if direct:
        return direct[0]
    if re.fullmatch(r"[0-9a-fA-F]+", ref):
        fail(
            2,
            f"'{ref}' is an abbreviated commit SHA; pass the full 40-character SHA, "
            "or a branch or tag name",
        )
    fail(2, f"no branch or tag named '{ref}' at {repository}")


def export_pins(
    uv: str, git: str, repository: str, sha: str, scratch: Path
) -> tuple[Path, Path, Path]:
    source = scratch / "source"
    done = run([git, "init", "--quiet", str(source)], 3)
    if done.returncode != 0:
        fail(3, f"git init exited {done.returncode}", output_of(done))
    done = run([git, "-C", str(source), "remote", "add", "origin", repository], 3)
    if done.returncode != 0:
        fail(3, f"git remote add exited {done.returncode}", output_of(done))
    done = run([git, "-C", str(source), "fetch", "--quiet", "--depth", "1", "origin", sha], 3)
    if done.returncode != 0:
        fail(3, f"git fetch --depth 1 exited {done.returncode}", output_of(done))
    done = run([git, "-C", str(source), "checkout", "--quiet", "--detach", sha], 3)
    if done.returncode != 0:
        fail(3, f"git checkout exited {done.returncode}", output_of(done))
    done = run([git, "-C", str(source), "rev-parse", "HEAD"], 3)
    fetched = done.stdout.strip()
    if done.returncode != 0 or fetched.lower() != sha.lower():
        fail(3, f"git fetched {fetched or 'nothing'} instead of {sha}", output_of(done))

    constraints = scratch / "constraints.txt"
    done = run(
        [uv, "export", "--locked", "--no-dev", "--no-emit-workspace", "--no-hashes"],
        3,
        env=uv_environment(),
        cwd=source,
    )
    if done.returncode != 0:
        fail(3, f"uv export exited {done.returncode}", output_of(done))
    constraints.write_text(done.stdout, encoding="utf-8")

    excludes = scratch / "excludes.txt"
    excludes.write_text("pywin32\n", encoding="utf-8")
    return source, constraints, excludes


def repository_location(repository: str) -> str:
    """Resolve a local path against this process's directory; Git URLs pass through."""

    if "://" in repository:
        return repository
    if re.match(r"^[A-Za-z]:[\\/]", repository):
        return str(Path(repository).resolve())
    if re.match(r"^[^/\\:]+@[^/\\:]+:", repository) or re.match(r"^[^/\\:]+:[^/\\]", repository):
        return repository
    return str(Path(repository).resolve())


def source_url(location: str) -> str:
    """The `git+` source uv accepts: URLs pass through, local paths become file URLs."""

    if "://" in location:
        return location
    if re.match(r"^[^/\\:]+@[^/\\:]+:", location) or re.match(r"^[^/\\:]+:[^/\\]", location):
        return location
    return Path(location).as_uri()


def install_command(
    uv: str, repository: str, sha: str, constraints: Path, excludes: Path
) -> list[str]:
    return [
        uv,
        "tool",
        "install",
        "--excludes",
        str(excludes),
        "--constraints",
        str(constraints),
        f"git+{source_url(repository)}@{sha}",
    ]


def install(
    uv: str,
    step: int,
    repository: str,
    sha: str,
    constraints: Path,
    excludes: Path,
    tool_dir: Path | None = None,
    bin_dir: Path | None = None,
) -> None:
    overrides = None
    if tool_dir is not None and bin_dir is not None:
        overrides = {"UV_TOOL_DIR": str(tool_dir), "UV_TOOL_BIN_DIR": str(bin_dir)}
    done = run(
        install_command(uv, repository, sha, constraints, excludes),
        step,
        env=uv_environment(overrides),
    )
    if done.returncode != 0:
        fail(step, f"uv tool install exited {done.returncode}", output_of(done))


def tool_python(step: int, tool_dir: Path) -> Path:
    environment = tool_dir / "robomate"
    for candidate in (environment / "bin" / "python", environment / "Scripts" / "python.exe"):
        if candidate.is_file():
            return candidate
    fail(step, f"the robomate tool environment has no Python interpreter under {environment}")


def tool_executable(step: int, bin_dir: Path) -> Path:
    names = ("robomate.exe", "robomate.cmd", "robomate.bat", "robomate")
    if os.name != "nt":
        names = ("robomate",)
    for name in names:
        candidate = bin_dir / name
        if candidate.is_file():
            return candidate
    fail(step, f"uv installed no robomate executable in {bin_dir}")


def verify(
    step: int,
    tool_dir: Path,
    bin_dir: Path,
    sha: str,
    constraints: Path,
    source: Path,
    scratch: Path,
) -> dict[str, str]:
    python = tool_python(step, tool_dir)
    executable = tool_executable(step, bin_dir)
    check = CHECK_INSTALL.replace("__PYWIN32_FILES__", repr(PYWIN32_FILES))
    done = run(
        [str(python), "-I", "-c", check, sha, str(constraints), str(source)],
        step,
        cwd=scratch,
    )
    if done.returncode != 0:
        fail(step, "the installed packages do not match the requested revision", output_of(done))
    try:
        info = json.loads(done.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        fail(step, "the installed environment did not report its version", output_of(done))

    for args in ([str(executable), "--help"], [str(executable), "mcp", "--help"]):
        done = run(args, step, cwd=scratch)
        if done.returncode != 0:
            command = " ".join(("robomate", *args[1:]))
            fail(step, f"`{command}` exited {done.returncode}", output_of(done))
    return info


def uv_tool_dirs(uv: str) -> tuple[Path, Path]:
    """The real tool and bin directories, read just before step 5 changes anything."""

    dirs: list[Path] = []
    for command in ([uv, "tool", "dir"], [uv, "tool", "dir", "--bin"]):
        done = run(command, 5, env=uv_environment(), not_started=True)
        if done.returncode != 0:
            words = " ".join(command[1:])
            fail(5, f"uv {words} exited {done.returncode}", output_of(done), not_started=True)
        dirs.append(Path(done.stdout.strip()).resolve())
    return dirs[0], dirs[1]


def normalized(path: str | Path) -> str:
    """A path in the form two spellings of the same file compare equal in."""

    return os.path.normcase(os.path.realpath(path))


def is_in_tool_location(executable: str, locations: tuple[Path, ...]) -> bool:
    """Return whether an executable is the location itself or anywhere under it."""

    candidate = normalized(executable)
    for location in locations:
        root = normalized(location)
        try:
            if os.path.commonpath((candidate, root)) == root:
                return True
        except ValueError:
            # Different Windows drives cannot share a common path.
            continue
    return False


class RunningProcess(NamedTuple):
    """One process in the snapshot; ``image`` and ``created`` are None when unreadable."""

    pid: int
    parent: int
    image: str | None
    created: int | None = None
    """Creation time as a Windows FILETIME count, to validate the parent link."""


class Blocker(NamedTuple):
    """A robomate program that would make step 5 fail, and what started it."""

    pid: int
    image: str
    starter: RunningProcess | None
    """The nearest running ancestor that is not robomate itself, if any."""
    ancestor: bool
    """Whether this install command runs inside it, so it cannot be stopped first."""


def windows_processes() -> list[RunningProcess]:
    """Snapshot processes, their parents and readable image paths, without PowerShell or WMIC."""

    if os.name != "nt":
        return []

    from ctypes import wintypes

    process_query_limited_information = 0x1000
    th32cs_snapprocess = 0x00000002
    invalid_handle_value = ctypes.c_void_p(-1).value

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    filetime = ctypes.POINTER(wintypes.FILETIME)
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE, filetime, filetime, filetime, filetime]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snapshot = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
    if snapshot == invalid_handle_value:
        return []
    processes: list[RunningProcess] = []
    path = ctypes.create_unicode_buffer(32768)
    times = [wintypes.FILETIME() for _ in range(4)]
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        more = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            pid = int(entry.th32ProcessID)
            image = None
            created = None
            if pid:
                process = kernel32.OpenProcess(process_query_limited_information, False, pid)
                if process:
                    try:
                        size = wintypes.DWORD(len(path))
                        if kernel32.QueryFullProcessImageNameW(
                            process, 0, path, ctypes.byref(size)
                        ):
                            image = path.value
                        if kernel32.GetProcessTimes(process, *map(ctypes.byref, times)):
                            created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
                    finally:
                        kernel32.CloseHandle(process)
            parent = int(entry.th32ParentProcessID)
            processes.append(RunningProcess(pid, parent, image, created))
            more = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return processes


def running_tool_programs(tool_dir: Path, bin_dir: Path) -> list[Blocker]:
    """Return the Windows robomate programs running from the current tool install.

    Only the ``<tool_dir>/robomate`` environment and robomate's own launcher
    files count: the bin directory also holds uv and other tools. Each one
    names the nearest running ancestor that is not robomate, which an agent or
    service usually is. A robomate program among this command's own ancestors
    is marked, because stopping it would stop this command too.
    """

    processes = windows_processes()
    by_pid = {process.pid: process for process in processes}
    environment = (tool_dir / "robomate",)
    launchers = {normalized(bin_dir / name) for name in ROBOMATE_LAUNCHERS}

    def is_robomate(process: RunningProcess) -> bool:
        if process.image is None:
            return False
        # The environment is a tree; a launcher is one file, never a directory.
        return normalized(process.image) in launchers or is_in_tool_location(
            process.image, environment
        )

    def parent_of(process: RunningProcess) -> RunningProcess | None:
        # A recorded parent may have exited and its PID been reused by a later
        # process: a parent created after its child is not the real one.
        parent = by_pid.get(process.parent)
        if parent is None or not parent.pid:
            return None
        stale = (
            parent.created is not None
            and process.created is not None
            and parent.created > process.created
        )
        return None if stale else parent

    def ancestors(process: RunningProcess) -> list[RunningProcess]:
        # Unreadable creation times cannot rule out reuse, so also stop at the
        # first PID seen twice.
        chain: list[RunningProcess] = []
        seen = {process.pid}
        parent = parent_of(process)
        while parent is not None and parent.pid not in seen:
            chain.append(parent)
            seen.add(parent.pid)
            parent = parent_of(parent)
        return chain

    own = by_pid.get(os.getpid())
    own_ancestors = {process.pid for process in ancestors(own)} if own else set()
    return [
        Blocker(
            process.pid,
            str(process.image),
            next((up for up in ancestors(process) if not is_robomate(up)), None),
            process.pid in own_ancestors,
        )
        for process in processes
        if process.pid != os.getpid() and is_robomate(process)
    ]


def blocking_report(blockers: list[Blocker]) -> tuple[str, str]:
    """The cause and detail lines for robomate programs found before step 5."""

    lines = []
    for blocker in blockers:
        line = f"PID {blocker.pid}: {blocker.image}"
        starter = blocker.starter
        if starter is not None:
            line += f", started by PID {starter.pid}"
            line += f": {starter.image}" if starter.image else ""
        if blocker.ancestor:
            # Stopping it would stop this command: no kill command for it.
            lines.append(f"{line} (this install command runs inside it)")
        else:
            lines.append(f"{line} (stop with: taskkill -F -PID {blocker.pid})")
    if any(blocker.ancestor for blocker in blockers):
        cause = "this install command runs inside robomate"
        lines.append("Run the install command again from a shell that robomate did not start.")
    else:
        cause = "robomate is running from the existing tool environment or launcher"
    lines.append(RESTART_STARTER)
    return cause, "\n".join(lines)


def existing_install_status(bin_dir: Path) -> str:
    """Describe whether the current launcher can still run after a failed upgrade."""

    names = ("robomate.exe", "robomate.cmd", "robomate.bat", "robomate")
    if os.name != "nt":
        names = ("robomate",)
    executable = next((bin_dir / name for name in names if (bin_dir / name).is_file()), None)
    if executable is None:
        return "The existing robomate install is not usable: no robomate executable remains."
    try:
        done = subprocess.run(
            [str(executable), "--help"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"Could not determine whether the existing robomate install is usable: {exc}."
    if done.returncode == 0:
        return "The existing robomate install still appears usable: `robomate --help` exited 0."
    return (
        "The existing robomate install is not usable: "
        f"`robomate --help` exited {done.returncode}"
        + (f": {output_of(done)}" if output_of(done) else ".")
    )


def remove_scratch(scratch: Path) -> str | None:
    """Remove the temporary directory, clearing Windows' read-only Git objects."""

    def make_writable(function, path, exc):
        # rmtree can pass os.open for a directory it cannot read; retrying that
        # with one argument would hide the original error behind a TypeError.
        if function is not os.unlink and function is not os.rmdir:
            raise exc
        os.chmod(path, os.stat(path).st_mode | stat.S_IWRITE)
        function(path)

    try:
        # Git marks objects and packs read-only; Windows refuses to unlink them.
        shutil.rmtree(scratch, onexc=make_writable)
    except OSError as exc:
        return str(exc)
    return None


def _terminate(signum: int, frame: object) -> None:
    raise SystemExit(128 + signum)


def on_path(directory: Path) -> bool:
    target = os.path.normcase(os.path.realpath(directory))
    entries = os.environ.get("PATH", "").split(os.pathsep)
    return any(entry and os.path.normcase(os.path.realpath(entry)) == target for entry in entries)


def is_ancestor(git: str, source: Path, commit: str, sha: str) -> bool:
    # Pin export fetched only the target commit. Fetch its history for ancestry,
    # including installs from main with an identical version.
    for args in (
        ["fetch", "--unshallow", "--no-tags", "origin", sha],
        ["merge-base", "--is-ancestor", commit, sha],
    ):
        if run([git, *args], 5, cwd=source, not_started=True).returncode:
            return False
    return True


def guard_upgrade(git: str, source: Path, tool_dir: Path, ref: str, target: dict[str, str]) -> None:
    """Allow unattended replacement only when the installed build precedes the target."""
    if not (tool_dir / "robomate").exists():
        return

    # The existing tool may predate --version. Read its isolated metadata without
    # importing robomate or writing bytecode into the installation.
    probe = """
import importlib.metadata, json
tool = importlib.metadata.distribution("robomate")
commit = json.loads(tool.read_text("direct_url.json"))["vcs_info"]["commit_id"]
print(tool.version, commit)
"""
    try:
        python = tool_python(5, tool_dir)
        done = run([str(python), "-IB", "-c", probe], 5)
        installed = re.fullmatch(r"([0-9]+\.[0-9]+\.[0-9]+) ([0-9a-fA-F]{40})", done.stdout.strip())
    except Failure:
        installed = None
    reason = "could not verify the installed version and commit"
    if (
        installed
        and done.returncode == 0
        and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", target["version"])
    ):
        version, commit = installed.groups()
        sha = target["commit"]
        reason = f"installed robomate {version} ({commit}) may be newer than {ref} ({sha})"
        current = tuple(map(int, version.split(".")))
        requested = tuple(map(int, target["version"].split(".")))
        if current <= requested and (
            commit.lower() == sha.lower() or is_ancestor(git, source, commit, sha)
        ):
            return

    choice = "Use --ref main for newest code"
    if ref != "main":
        choice += f" or --ref {ref} to explicitly install {ref}"
    fail(5, reason, f"Refusing a possible downgrade. {choice}.", not_started=True)


def run_install(ref: str | None, repository: str) -> None:
    git = find_git()
    uv = find_uv()
    require_uv_version(uv)
    location = repository_location(repository)
    automatic = ref is None
    if ref is None:
        ref, sha = default_revision(git, location)
    else:
        sha = resolve_ref(git, location, ref)
    print(f"Ref: {ref}")
    print(f"Installing robomate {sha} from {location}", flush=True)

    scratch = Path(tempfile.mkdtemp(prefix=f"{PROG}-"))
    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, _terminate)
    try:
        source, constraints, excludes = export_pins(uv, git, location, sha, scratch)
        staged_tools = scratch / "staged-tools"
        staged_bin = scratch / "staged-bin"
        install(uv, 4, location, sha, constraints, excludes, staged_tools, staged_bin)
        target = verify(4, staged_tools, staged_bin, sha, constraints, source, scratch)

        tool_dir, bin_dir = uv_tool_dirs(uv)
        if automatic:
            guard_upgrade(git, source, tool_dir, ref, target)
        blockers = running_tool_programs(tool_dir, bin_dir)
        if blockers:
            cause, detail = blocking_report(blockers)
            fail(5, cause, detail, not_started=True)
        try:
            install(uv, 5, location, sha, constraints, excludes)
        except Failure as failure:
            status = existing_install_status(bin_dir)
            failure.detail = "\n".join(part for part in (failure.detail, status) if part)
            raise
        info = verify(6, tool_dir, bin_dir, sha, constraints, source, scratch)
    except BaseException:
        leftover = remove_scratch(scratch)
        if leftover:
            print(
                f"{PROG}: could not remove the temporary directory {scratch}: {leftover}",
                file=sys.stderr,
            )
        raise
    finally:
        signal.signal(signal.SIGTERM, previous)

    leftover = remove_scratch(scratch)
    executable = tool_executable(6, bin_dir)
    print(f"robomate {info['version']}")
    print(f"Commit: {info['commit']}")
    print(f"Executable: {executable}")
    if not on_path(bin_dir):
        print(f"The uv tool bin directory {bin_dir} is not on PATH.")
        print("Run `uv tool update-shell` and open a new shell to use robomate.")
    if leftover:
        print(
            f"{PROG}: could not remove the temporary directory {scratch}: {leftover}",
            file=sys.stderr,
        )
        print("Remove that directory yourself; the robomate install was verified.", file=sys.stderr)


def report(failure: Failure) -> None:
    title = STEP_TITLES[failure.step]
    outcome = "not started" if failure.not_started else "failed"
    print(f"{PROG}: step {failure.step} ({title}) {outcome}: {failure.cause}", file=sys.stderr)
    if failure.detail:
        print(file=sys.stderr)
        print(failure.detail, file=sys.stderr)
    print(file=sys.stderr)
    if failure.step < 5 or failure.not_started:
        print(UNCHANGED, file=sys.stderr)
    elif failure.step == 5:
        print(STOP_FIRST, file=sys.stderr)
    else:
        print(UNINSTALL, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Install or upgrade robomate with the revision's locked runtime pins.",
    )
    parser.add_argument(
        "--ref",
        help="explicit full commit SHA, branch or tag (allows downgrades). Default: highest "
        "final vX.Y.Z tag, ignoring candidates, or main if none. Use --ref main for newest code.",
    )
    parser.add_argument(
        "--repository",
        default=DEFAULT_REPOSITORY,
        help="Git source URL or local path (default: the robomate repository)",
    )
    args = parser.parse_args(argv)
    try:
        run_install(args.ref, args.repository)
    except Failure as failure:
        report(failure)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
