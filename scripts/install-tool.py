#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Install or upgrade robomate with the revision's locked runtime pins.

The same command works on POSIX and Windows:

    uv run --no-project https://raw.githubusercontent.com/RoboNater/robomate/main/scripts/install-tool.py

Options:

    --ref <sha|branch|tag>   Revision to install (default: main).
    --repository <url|path>  Git source (default: https://github.com/RoboNater/robomate).

A revision other than a full 40-character commit SHA is resolved as a branch,
then as a tag. The install is first staged in a temporary tool directory and
verified there, so a failure never touches the existing robomate tool. The real
install then upgrades in place: this script never passes --force.

Exit codes: 0 installed and verified; 1 a step or the temporary-directory
cleanup failed; 2 usage error.
"""

from __future__ import annotations

import argparse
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

PROG = "install-tool.py"
DEFAULT_REF = "main"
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
    """A numbered step failed, with the operator-facing cause and detail."""

    def __init__(self, step: int, cause: str, detail: str | None = None) -> None:
        super().__init__(cause)
        self.step = step
        self.cause = cause
        self.detail = detail


class CleanupFailure(Exception):
    """The temporary directory survived removal after a verified install."""

    def __init__(self, path: Path, cause: str) -> None:
        super().__init__(cause)
        self.path = path
        self.cause = cause


def fail(step: int, cause: str, detail: str | None = None) -> None:
    raise Failure(step, cause, detail)


def output_of(done: subprocess.CompletedProcess[str]) -> str:
    return (done.stderr or "").strip() or (done.stdout or "").strip()


def run(
    command: list[str],
    step: int,
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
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
        fail(step, f"could not run {command[0]}: {exc}")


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
    # The peeled line is returned only when its pattern is requested.
    tags = ls_remote(git, repository, "--tags", f"refs/tags/{ref}", f"refs/tags/{ref}^{{}}")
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
    done = run([uv, "tool", "dir"], 6, env=uv_environment())
    if done.returncode != 0:
        fail(6, f"uv tool dir exited {done.returncode}", output_of(done))
    tool_dir = Path(done.stdout.strip()).resolve()
    done = run([uv, "tool", "dir", "--bin"], 6, env=uv_environment())
    if done.returncode != 0:
        fail(6, f"uv tool dir --bin exited {done.returncode}", output_of(done))
    return tool_dir, Path(done.stdout.strip()).resolve()


def remove_scratch(scratch: Path) -> str | None:
    """Remove the temporary directory, clearing Windows' read-only Git objects."""

    def make_writable(function, path, exc):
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


def run_install(ref: str, repository: str) -> None:
    git = find_git()
    uv = find_uv()
    require_uv_version(uv)
    location = repository_location(repository)
    sha = resolve_ref(git, location, ref)
    print(f"Installing robomate {sha} from {location}", flush=True)

    scratch = Path(tempfile.mkdtemp(prefix=f"{PROG}-"))
    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, _terminate)
    try:
        source, constraints, excludes = export_pins(uv, git, location, sha, scratch)
        staged_tools = scratch / "staged-tools"
        staged_bin = scratch / "staged-bin"
        install(uv, 4, location, sha, constraints, excludes, staged_tools, staged_bin)
        verify(4, staged_tools, staged_bin, sha, constraints, source, scratch)

        install(uv, 5, location, sha, constraints, excludes)
        tool_dir, bin_dir = uv_tool_dirs(uv)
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
    if leftover:
        raise CleanupFailure(scratch, leftover)

    executable = tool_executable(6, bin_dir)
    print(f"robomate {info['version']}")
    print(f"Commit: {info['commit']}")
    print(f"Executable: {executable}")
    if not on_path(bin_dir):
        print(f"The uv tool bin directory {bin_dir} is not on PATH.")
        print("Run `uv tool update-shell` and open a new shell to use robomate.")


def report(failure: Failure) -> None:
    title = STEP_TITLES[failure.step]
    print(f"{PROG}: step {failure.step} ({title}) failed: {failure.cause}", file=sys.stderr)
    if failure.detail:
        print(file=sys.stderr)
        print(failure.detail, file=sys.stderr)
    print(file=sys.stderr)
    if failure.step < 5:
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
        default=DEFAULT_REF,
        help="revision to install: a full commit SHA, a branch, or a tag (default: main)",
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
    except CleanupFailure as failure:
        print(
            f"{PROG}: could not remove the temporary directory {failure.path}: {failure.cause}",
            file=sys.stderr,
        )
        print("The robomate install was verified; remove that directory yourself.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
