"""The cross-platform tool install script (#762).

The script is one standalone file: uv runs it from a URL, so it may import
only the standard library and may locate nothing through ``__file__``. These
tests drive it as a subprocess with fake ``uv`` and ``git`` executables that
also run on Windows (see docs/development/testing-patterns.md). The fake uv
"installs" a real virtual environment with fabricated distribution metadata,
so the script's verification runs against a genuine interpreter.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from timing import LIVENESS_S, wait_until_sync

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install-tool.py"

# Read DEFAULT_REPOSITORY from the script so tests stay in sync when the fork URL changes.
_spec = importlib.util.spec_from_file_location("_install_tool_constants", SCRIPT)
assert _spec is not None and _spec.loader is not None
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
DEFAULT_REPOSITORY: str = _mod.DEFAULT_REPOSITORY  # type: ignore[attr-defined]
del _spec, _mod

NEW_SHA = "9ab35b3ee6b01e47b395689cea0a6ae0a9f4ef1f"
OLD_SHA = "6808405efae6f164a1e90da14784f260bfe29f32"
TAG_OBJECT = "a" * 40

DEFAULT_EXPORT = """\
a2a-sdk==0.3.26
anyio==4.15.0 ; python_full_version >= '3.9'
certifi==2026.10.23
mcp==1.20.0
"""

WORKSPACE = (
    "robomate",
    "agent-hub",
    "agent-hub-common",
    "robomate-cli",
    "worker-mcp",
    "robomate-win32-compat",
)

FAKE_UV = r"""
import json
import os
import re
import shutil
import sys
from pathlib import Path

state = Path(os.environ["FAKE_UV_STATE"])
argv = sys.argv[1:]
config = {}
if (state / "config.json").is_file():
    config = json.loads((state / "config.json").read_text(encoding="utf-8"))

watched = [
    "UV",
    "UV_CONSTRAINT",
    "UV_OVERRIDE",
    "UV_EXCLUDE",
    "UV_BUILD_CONSTRAINT",
    "UV_TOOL_DIR",
    "UV_TOOL_BIN_DIR",
    "UV_CACHE_DIR",
    "UV_INDEX_URL",
]
row = {
    "prog": "uv",
    "argv": argv,
    "cwd": os.getcwd(),
    "env": {name: os.environ.get(name) for name in watched},
}
if argv[:2] == ["tool", "install"]:
    row["files"] = {}
    for option in ("--excludes", "--constraints"):
        if option in argv:
            path = Path(argv[argv.index(option) + 1])
            row["files"][option] = {
                "path": str(path),
                "exists": path.is_file(),
                "text": path.read_text(encoding="utf-8") if path.is_file() else None,
            }
with (state / "calls.jsonl").open("a", encoding="utf-8") as log:
    log.write(json.dumps(row) + "\n")


def stop(message, code=1):
    print(message, file=sys.stderr)
    raise SystemExit(code)


def site_packages(environment):
    for pattern in ("lib/python*/site-packages", "Lib/site-packages"):
        matches = sorted(environment.glob(pattern))
        if matches:
            return matches[0]
    stop("fake uv: no site-packages in " + str(environment))


def write_distribution(site, name, version, direct_url=None):
    info = site / (name.replace("-", "_") + "-" + version + ".dist-info")
    info.mkdir(parents=True, exist_ok=True)
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: " + name + "\nVersion: " + version + "\n",
        encoding="utf-8",
    )
    if direct_url is not None:
        (info / "direct_url.json").write_text(json.dumps(direct_url), encoding="utf-8")


def pins():
    found = []
    for line in config.get("export", "").splitlines():
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)", line)
        if match:
            found.append((match.group(1), match.group(2)))
    return found


if argv[:1] == ["--version"]:
    print(config.get("version", "uv 0.13.1 (fake)"))
    raise SystemExit(0)

if argv[:2] == ["tool", "dir"]:
    if config.get("fail_tool_dir") == ("bin" if "--bin" in argv else "dir"):
        stop("error: fake tool dir failed", 2)
    if "--bin" in argv:
        value = os.environ.get("UV_TOOL_BIN_DIR") or config.get("default_bin")
    else:
        value = config.get("report_tool_dir") or (
            os.environ.get("UV_TOOL_DIR") or config.get("default_tools")
        )
    if not value:
        stop("fake uv: no tool directory configured", 2)
    print(value)
    raise SystemExit(0)

if argv[:2] == ["tool", "install"]:
    source = next((word for word in argv if word.startswith("git+")), None)
    if source is None:
        stop("fake uv: no git source", 2)
    repository, _, sha = source[len("git+") :].rpartition("@")
    if not repository or not sha:
        stop("fake uv: bad source " + source, 2)
    tool_dir = os.environ.get("UV_TOOL_DIR") or config.get("default_tools")
    bin_dir = os.environ.get("UV_TOOL_BIN_DIR") or config.get("default_bin")
    staged = "staged" in str(tool_dir)
    if (
        config.get("fail_install")
        or (config.get("fail_staged") and staged)
        or (config.get("fail_real") and not staged)
    ):
        stop(
            config.get("install_error", "error: fake install failed"),
            config.get("install_code", 1),
        )
    environment = Path(tool_dir) / "robomate"
    if environment.exists():
        shutil.rmtree(environment)
    shutil.copytree(os.environ["FAKE_UV_VENV_TEMPLATE"], environment, symlinks=True)
    site = site_packages(environment)
    commit = config.get("commit", sha)
    write_distribution(
        site,
        "robomate",
        config.get("robomate_version", "0.1.0"),
        {"url": repository, "vcs_info": {"vcs": "git", "commit_id": commit}},
    )
    versions = dict(pins())
    versions.update(config.get("replace", {}))
    for name, version in versions.items():
        if name not in config.get("drop", []):
            write_distribution(site, name, version)
    for extra in config.get("extra", []):
        write_distribution(site, extra["name"], extra["version"])
    if config.get("pywin32"):
        write_distribution(site, "pywin32", "310")
    for file_name in config.get("pywin32_files", []):
        target = site / file_name
        target.mkdir(parents=True, exist_ok=True)
        (target / "__init__.py").write_text("", encoding="utf-8")
    if os.environ.get("FAKE_UV_ISOLATED_LOG"):
        # A .pth line still runs under `python -I`, so it records sys.flags.isolated.
        (site / "fake_uv_probe.pth").write_text(
            r'import os, sys; open(os.environ["FAKE_UV_ISOLATED_LOG"], "a", encoding="utf-8")'
            r'.write(str(int(sys.flags.isolated)) + "\n")'
            + "\n",
            encoding="utf-8",
        )
    Path(bin_dir).mkdir(parents=True, exist_ok=True)
    exit_code = config.get("help_exit", 0)
    mcp_exit = config.get("mcp_help_exit", 0)
    if os.name == "nt":
        script = Path(bin_dir) / "robomate.cmd"
        script.write_text(
            '@if "%1"=="mcp" if "%2"=="--help" exit /b ' + str(mcp_exit) + "\r\n"
            "@exit /b " + str(exit_code) + "\r\n",
            encoding="utf-8",
        )
    else:
        script = Path(bin_dir) / "robomate"
        script.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "mcp" ] && [ "$2" = "--help" ]; then exit '
            + str(mcp_exit)
            + "; fi\n"
            "exit " + str(exit_code) + "\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
    if config.get("locked_directory"):
        locked = environment / "locked-probe"
        locked.mkdir()
        (locked / "object").write_text("locked\n", encoding="utf-8")
        locked.chmod(0o000)
    raise SystemExit(0)

if argv[:1] == ["export"]:
    if config.get("fail_export"):
        stop(config["fail_export"], 1)
    sys.stdout.write(config.get("export", ""))
    sys.stdout.flush()
    if config.get("export_sleep"):
        import time

        time.sleep(config["export_sleep"])
    raise SystemExit(0)

stop("fake uv: unsupported call " + repr(argv), 2)
"""

FAKE_GIT = r"""
import json
import os
import sys
from pathlib import Path

state = Path(os.environ["FAKE_GIT_STATE"])
argv = sys.argv[1:]
config = json.loads((state / "config.json").read_text(encoding="utf-8"))
with (state / "calls.jsonl").open("a", encoding="utf-8") as log:
    log.write(json.dumps({"prog": "git", "argv": argv, "cwd": os.getcwd()}) + "\n")


def stop(message, code=128):
    print(message, file=sys.stderr)
    raise SystemExit(code)


words = list(argv)
repository = None
if words[:1] == ["-C"] and len(words) > 2:
    repository = Path(words[1])
    words = words[2:]

if argv[:1] == ["--version"]:
    print("git version 2.43.0")
    raise SystemExit(0)

if words[:1] == ["init"]:
    Path(words[-1]).mkdir(parents=True, exist_ok=True)
    raise SystemExit(0)

if words[:2] == ["remote", "add"]:
    raise SystemExit(0)

if words[:1] == ["fetch"]:
    if config.get("fetch_failure"):
        stop(config["fetch_failure"])
    sha = words[-1]
    for name in config.get("workspace", list(WORKSPACE_PLACEHOLDER)):
        package = repository if name == "robomate" else repository / "packages" / name
        package.mkdir(parents=True, exist_ok=True)
        (package / "pyproject.toml").write_text(
            '[project]\nname = "' + name + '"\n', encoding="utf-8"
        )
    (repository / "fetched.txt").write_text(sha, encoding="utf-8")
    # Git writes objects and packs read-only; Windows needs rmtree to clear that.
    pack = repository / ".git" / "objects" / "pack"
    pack.mkdir(parents=True, exist_ok=True)
    read_only = pack / "pack-test.pack"
    read_only.write_text("read only\n", encoding="utf-8")
    read_only.chmod(0o444)
    raise SystemExit(0)

if words[:1] == ["checkout"]:
    raise SystemExit(0)

if words[:1] == ["rev-parse"]:
    print((repository / "fetched.txt").read_text(encoding="utf-8").strip())
    raise SystemExit(0)

if words[:1] == ["ls-remote"]:
    if config.get("ls_remote_failure"):
        stop(config["ls_remote_failure"])
    kind = words[1] if len(words) > 1 else ""
    patterns = words[3:]
    if kind == "--heads":
        for name, sha in config.get("heads", {}).items():
            if not patterns or "refs/heads/" + name in patterns:
                print(sha + "\trefs/heads/" + name)
    elif kind == "--tags":
        for name, refs in config.get("tags", {}).items():
            object_pattern = "refs/tags/" + name
            peeled_pattern = object_pattern + "^{}"
            if not patterns or object_pattern in patterns:
                print(refs["object"] + "\t" + object_pattern)
            if refs.get("peeled") and (not patterns or peeled_pattern in patterns):
                print(refs["peeled"] + "\t" + peeled_pattern)
    raise SystemExit(0)

stop("fake git: unsupported call " + repr(argv))
"""


def _script(program: str) -> str:
    return program.replace("WORKSPACE_PLACEHOLDER", repr(list(WORKSPACE)))


class FakeTools:
    """Fake ``uv`` and ``git`` first on PATH, with configurable behaviour."""

    def __init__(self, root: Path, template: Path) -> None:
        self.root = root
        self.template = template
        self.bin = root / "fake-bin"
        self.bin.mkdir()
        self.uv_state = root / "uv-state"
        self.uv_state.mkdir()
        self.git_state = root / "git-state"
        self.git_state.mkdir()
        self.temp = root / "temp"
        self.temp.mkdir()
        self.cache = root / "cache"
        self.tools = root / "tools"
        self.bin_dir = root / "bin"
        self.default_tools = root / "default-tools"
        self.default_bin = root / "default-bin"
        self.uv = self._shim("uv", _script(FAKE_UV))
        self.git = self._shim("git", _script(FAKE_GIT))
        self.uv_config: dict[str, Any] = {
            "version": "uv 0.13.1 (fake)",
            "export": DEFAULT_EXPORT,
            "default_tools": str(self.default_tools),
            "default_bin": str(self.default_bin),
        }
        self.git_config: dict[str, Any] = {
            "heads": {"main": NEW_SHA},
            "tags": {},
            "workspace": list(WORKSPACE),
        }
        self.write_config()

    @property
    def executable_name(self) -> str:
        return "robomate.cmd" if os.name == "nt" else "robomate"

    def _shim(self, name: str, body: str) -> Path:
        script = self.bin / f"fake_{name}.py"
        script.write_text(body, encoding="utf-8")
        if os.name == "nt":
            shim = self.bin / f"{name}.cmd"
            shim.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        else:
            shim = self.bin / name
            shim.write_text(
                "#!/bin/sh\nexec " + shlex.join([sys.executable, str(script)]) + ' "$@"\n',
                encoding="utf-8",
            )
            shim.chmod(0o755)
        return shim

    def set_uv(self, **values: Any) -> None:
        self.uv_config.update(values)
        self.write_config()

    def set_git(self, **values: Any) -> None:
        self.git_config.update(values)
        self.write_config()

    def write_config(self) -> None:
        (self.uv_state / "config.json").write_text(json.dumps(self.uv_config), encoding="utf-8")
        (self.git_state / "config.json").write_text(json.dumps(self.git_config), encoding="utf-8")

    def calls(self, program: str) -> list[dict[str, Any]]:
        state = self.uv_state if program == "uv" else self.git_state
        log = state / "calls.jsonl"
        if not log.is_file():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    def environment(self) -> dict[str, str]:
        env = dict(os.environ)
        env.pop("UV", None)
        env["PATH"] = str(self.bin) + os.pathsep + os.environ.get("PATH", "")
        env["FAKE_UV_STATE"] = str(self.uv_state)
        env["FAKE_GIT_STATE"] = str(self.git_state)
        env["FAKE_UV_VENV_TEMPLATE"] = str(self.template)
        env["UV_TOOL_DIR"] = str(self.tools)
        env["UV_TOOL_BIN_DIR"] = str(self.bin_dir)
        env["UV_CACHE_DIR"] = str(self.cache)
        env["UV_INDEX_URL"] = "https://index.example/simple"
        for name in ("TMPDIR", "TEMP", "TMP"):
            env[name] = str(self.temp)
        return env

    def path_with(self, *programs: str) -> str:
        """A PATH containing only these fake programs, for missing-tool cases."""

        directory = self.root / ("path-" + "-".join(programs))
        directory.mkdir(exist_ok=True)
        for program in programs:
            source = getattr(self, program)
            shutil.copy2(source, directory / source.name)
        return str(directory)

    def run(
        self,
        *args: str,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
        script: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script or SCRIPT), *args],
            cwd=str(cwd or self.root),
            env=env if env is not None else self.environment(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6 * LIVENESS_S,
            check=False,
        )


@pytest.fixture(scope="session")
def venv_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    environment = tmp_path_factory.mktemp("template") / "env"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(environment)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=6 * LIVENESS_S,
        check=True,
    )
    return environment


@pytest.fixture
def fakes(tmp_path: Path, venv_template: Path) -> FakeTools:
    return FakeTools(tmp_path, venv_template)


def install_calls(fakes: FakeTools) -> list[dict[str, Any]]:
    return [row for row in fakes.calls("uv") if row["argv"][:2] == ["tool", "install"]]


def install_source(fakes: FakeTools) -> str:
    source: str = install_calls(fakes)[0]["argv"][-1]
    return source


def assert_staged_verification_failure(
    fakes: FakeTools, result: subprocess.CompletedProcess[str], reason: str
) -> None:
    assert result.returncode == 1
    assert "step 4 (staged install and verification) failed" in result.stderr
    assert reason in result.stderr
    assert "existing robomate install was not changed" in result.stderr
    assert len(install_calls(fakes)) == 1


def test_script_is_one_stdlib_file_with_a_pep_723_header() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    lines = source.splitlines()
    assert lines[0] == "#!/usr/bin/env python3"
    assert lines[1] == "# /// script"
    assert '# requires-python = ">=3.12"' in lines
    assert "# dependencies = []" in lines
    assert lines[lines.index("# dependencies = []") + 1] == "# ///"
    assert "__file__" not in source

    allowed = {
        "__future__",
        "argparse",
        "ctypes",
        "json",
        "os",
        "pathlib",
        "re",
        "shutil",
        "signal",
        "stat",
        "subprocess",
        "sys",
        "tempfile",
        "typing",
    }
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module.split(".")[0])
    assert imported <= allowed, imported - allowed


def test_pywin32_files_match_the_win32_compat_test() -> None:
    def assignment(path: Path) -> tuple[str, ...]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "PYWIN32_FILES"
                for target in node.targets
            ):
                value: tuple[str, ...] = ast.literal_eval(node.value)
                return value
        raise AssertionError(f"PYWIN32_FILES not found in {path}")

    assert assignment(SCRIPT) == assignment(ROOT / "tests" / "test_win32_compat.py")


def test_help_needs_no_tools(fakes: FakeTools) -> None:
    env = fakes.environment()
    env["PATH"] = ""
    result = fakes.run("--help", env=env)
    assert result.returncode == 0
    assert result.stdout.startswith("usage: install-tool.py")


def test_usage_error_exits_2(fakes: FakeTools) -> None:
    result = fakes.run("--nonsense")
    assert result.returncode == 2
    assert result.stderr.startswith("usage: install-tool.py")


def test_success_prints_version_commit_and_executable(fakes: FakeTools) -> None:
    result = fakes.run("--ref", NEW_SHA)
    assert result.returncode == 0, result.stderr
    assert (
        f"Installing robomate {NEW_SHA} from {DEFAULT_REPOSITORY}" in result.stdout
    )
    assert "robomate 0.1.0" in result.stdout
    assert f"Commit: {NEW_SHA}" in result.stdout
    assert f"Executable: {fakes.bin_dir / fakes.executable_name}" in result.stdout
    assert "uv tool update-shell" in result.stdout


def test_success_omits_the_path_hint_when_the_bin_directory_is_on_path(fakes: FakeTools) -> None:
    env = fakes.environment()
    env["PATH"] = str(fakes.bin_dir) + os.pathsep + env["PATH"]
    result = fakes.run("--ref", NEW_SHA, env=env)
    assert result.returncode == 0, result.stderr
    assert "update-shell" not in result.stdout


def test_both_installs_never_pass_force_and_carry_excludes_and_pins(fakes: FakeTools) -> None:
    result = fakes.run("--ref", NEW_SHA)
    assert result.returncode == 0, result.stderr
    calls = install_calls(fakes)
    assert len(calls) == 2
    staged, real = calls
    assert "staged" in staged["env"]["UV_TOOL_DIR"]
    assert "staged" in staged["env"]["UV_TOOL_BIN_DIR"]
    assert real["env"]["UV_TOOL_DIR"] == str(fakes.tools)
    assert real["env"]["UV_TOOL_BIN_DIR"] == str(fakes.bin_dir)
    for call in calls:
        argv = call["argv"]
        assert "--force" not in argv
        assert call["files"]["--excludes"]["exists"]
        assert call["files"]["--excludes"]["text"] == "pywin32\n"
        assert call["files"]["--constraints"]["exists"]
        assert call["files"]["--constraints"]["text"] == DEFAULT_EXPORT
        assert argv == [
            "tool",
            "install",
            "--excludes",
            call["files"]["--excludes"]["path"],
            "--constraints",
            call["files"]["--constraints"]["path"],
            f"git+{DEFAULT_REPOSITORY}@{NEW_SHA}",
        ]


def test_staged_failure_never_runs_the_real_install(fakes: FakeTools) -> None:
    fakes.set_uv(fail_staged=True)
    result = fakes.run("--ref", NEW_SHA)
    assert result.returncode == 1
    calls = install_calls(fakes)
    assert len(calls) == 1
    assert "staged" in calls[0]["env"]["UV_TOOL_DIR"]
    assert "step 4 (staged install and verification) failed" in result.stderr
    assert "error: fake install failed" in result.stderr
    assert "existing robomate install was not changed" in result.stderr


def test_real_failure_reports_step_5_guidance(fakes: FakeTools) -> None:
    fakes.set_uv(fail_real=True)
    result = fakes.run("--ref", NEW_SHA)
    assert result.returncode == 1
    assert "step 5 (install) failed" in result.stderr
    assert "Stop any running hubs and agents" in result.stderr
    assert "existing robomate install is not usable" in result.stderr
    assert "existing robomate install was not changed" not in result.stderr
    assert len(install_calls(fakes)) == 2


def test_step_6_failure_reports_the_uninstall_message(fakes: FakeTools) -> None:
    fakes.set_uv(report_tool_dir=str(fakes.root / "missing-tools"))
    result = fakes.run("--ref", NEW_SHA)
    assert result.returncode == 1
    assert "step 6 (verify install) failed" in result.stderr
    assert "uv tool uninstall robomate" in result.stderr
    assert len(install_calls(fakes)) == 2


@pytest.mark.parametrize(("which", "words"), [("dir", "tool dir"), ("bin", "tool dir --bin")])
def test_a_tool_dir_failure_before_step_5_leaves_the_install_unchanged(
    fakes: FakeTools, which: str, words: str
) -> None:
    fakes.set_uv(fail_tool_dir=which)
    result = fakes.run("--ref", NEW_SHA)
    assert result.returncode == 1
    assert f"step 5 (install) not started: uv {words} exited 2" in result.stderr
    assert "error: fake tool dir failed" in result.stderr
    assert "existing robomate install was not changed" in result.stderr
    assert "uv tool uninstall robomate" not in result.stderr
    assert "Stop any running hubs and agents" not in result.stderr
    assert len(install_calls(fakes)) == 1  # only the staged install ran


@pytest.mark.parametrize("bin_query", [False, True], ids=["tool dir", "tool dir --bin"])
def test_a_tool_dir_query_that_cannot_start_leaves_the_install_unchanged(
    fakes: FakeTools,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bin_query: bool,
) -> None:
    assert fakes.run("--ref", OLD_SHA).returncode == 0
    module = _load_script()
    patch_environment(monkeypatch, fakes)
    real_run = module.subprocess.run

    def refuse_the_query(command: list[str], **kwargs: Any) -> Any:
        if command[1:3] == ["tool", "dir"] and ("--bin" in command) == bin_query:
            raise PermissionError("access denied")
        return real_run(command, **kwargs)

    monkeypatch.setattr(module.subprocess, "run", refuse_the_query)

    assert module.main(["--ref", NEW_SHA]) == 1
    _, err = capsys.readouterr()
    assert "step 5 (install) not started: could not run " in err
    assert "access denied" in err
    assert err.rstrip().endswith(module.UNCHANGED)
    assert "Stop any running hubs and agents" not in err
    assert len(install_calls(fakes)) == 3  # existing install, then only the new staged install


def test_temporary_directory_is_removed_after_success(fakes: FakeTools) -> None:
    result = fakes.run("--ref", NEW_SHA)
    assert result.returncode == 0, result.stderr
    assert list(fakes.temp.iterdir()) == []


def test_temporary_directory_is_removed_after_failure(fakes: FakeTools) -> None:
    fakes.set_uv(fail_staged=True)
    result = fakes.run("--ref", NEW_SHA)
    assert result.returncode == 1
    assert list(fakes.temp.iterdir()) == []


def test_read_only_git_files_are_removed(fakes: FakeTools) -> None:
    # The fake git writes a 0444 pack file, as git does; Windows refuses to
    # unlink it until rmtree's onexc handler clears the attribute.
    result = fakes.run("--ref", NEW_SHA)
    assert result.returncode == 0, result.stderr
    assert list(fakes.temp.iterdir()) == []


@pytest.mark.skipif(
    os.name == "nt", reason="Windows terminates a process instead of delivering SIGTERM"
)
def test_sigterm_removes_the_temporary_directory(fakes: FakeTools) -> None:
    fakes.set_uv(export_sleep=30)
    # getattr keeps mypy's Windows stubs happy; the test is skipped there.
    killpg = getattr(os, "killpg")  # noqa: B009 (mypy on Windows)
    sigkill = getattr(signal, "SIGKILL")  # noqa: B009 (mypy on Windows)
    process = subprocess.Popen(
        [sys.executable, str(SCRIPT), "--ref", NEW_SHA],
        cwd=str(fakes.root),
        env=fakes.environment(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        start_new_session=True,
    )
    try:
        wait_until_sync(
            lambda: any(row["argv"][:1] == ["export"] for row in fakes.calls("uv")),
            "the fake uv export starts",
        )
        killpg(process.pid, signal.SIGTERM)
        assert process.wait(LIVENESS_S) == 143
    finally:
        if process.poll() is None:
            killpg(process.pid, sigkill)
            process.wait(LIVENESS_S)
    assert list(fakes.temp.iterdir()) == []


def test_full_sha_is_used_as_given(fakes: FakeTools) -> None:
    result = fakes.run("--ref", NEW_SHA)
    assert result.returncode == 0, result.stderr
    assert [row for row in fakes.calls("git") if row["argv"][:1] == ["ls-remote"]] == []
    assert install_source(fakes).endswith(f"@{NEW_SHA}")


def test_branch_is_resolved_with_ls_remote_heads(fakes: FakeTools) -> None:
    result = fakes.run("--ref", "main")
    assert result.returncode == 0, result.stderr
    remote = [row for row in fakes.calls("git") if row["argv"][:1] == ["ls-remote"]]
    assert remote[0]["argv"] == [
        "ls-remote",
        "--heads",
        DEFAULT_REPOSITORY,
        "refs/heads/main",
    ]
    assert install_source(fakes).endswith(f"@{NEW_SHA}")


def test_annotated_tag_uses_the_peeled_commit(fakes: FakeTools) -> None:
    fakes.set_git(tags={"v1.0": {"object": TAG_OBJECT, "peeled": NEW_SHA}})
    result = fakes.run("--ref", "v1.0")
    assert result.returncode == 0, result.stderr
    remote = [row for row in fakes.calls("git") if row["argv"][:1] == ["ls-remote"]]
    assert [row["argv"][1] for row in remote] == ["--heads", "--tags"]
    # Real git includes each annotated tag's peeled commit when no pattern is
    # given; a pattern for the peeled ref would be mangled by a Windows .cmd shim.
    assert remote[1]["argv"] == [
        "ls-remote",
        "--tags",
        DEFAULT_REPOSITORY,
    ]
    assert install_source(fakes).endswith(f"@{NEW_SHA}")
    assert TAG_OBJECT not in install_source(fakes)


def test_hex_named_branch_is_installed(fakes: FakeTools) -> None:
    fakes.set_git(heads={"beef": NEW_SHA})
    result = fakes.run("--ref", "beef")
    assert result.returncode == 0, result.stderr
    assert install_source(fakes).endswith(f"@{NEW_SHA}")


def test_lightweight_tag_uses_the_tag_commit(fakes: FakeTools) -> None:
    fakes.set_git(tags={"v2.0": {"object": NEW_SHA}})
    result = fakes.run("--ref", "v2.0")
    assert result.returncode == 0, result.stderr
    assert install_source(fakes).endswith(f"@{NEW_SHA}")


def test_missing_ref_fails_step_2(fakes: FakeTools) -> None:
    result = fakes.run("--ref", "release/does-not-exist")
    assert result.returncode == 1
    assert "step 2 (resolve ref) failed" in result.stderr
    assert "no branch or tag named 'release/does-not-exist'" in result.stderr
    assert "existing robomate install was not changed" in result.stderr
    assert install_calls(fakes) == []


def test_abbreviated_sha_is_refused(fakes: FakeTools) -> None:
    result = fakes.run("--ref", NEW_SHA[:7])
    assert result.returncode == 1
    assert "step 2 (resolve ref) failed" in result.stderr
    assert "abbreviated commit SHA" in result.stderr
    assert "full 40-character SHA" in result.stderr
    # It is looked up as a branch and a tag before it is refused.
    assert len([row for row in fakes.calls("git") if row["argv"][:1] == ["ls-remote"]]) == 2
    assert install_calls(fakes) == []


def test_ls_remote_failure_shows_the_git_error(fakes: FakeTools) -> None:
    fakes.set_git(ls_remote_failure="fatal: repository 'https://example.invalid' not found")
    result = fakes.run("--ref", "main")
    assert result.returncode == 1
    assert "step 2 (resolve ref) failed" in result.stderr
    assert "fatal: repository 'https://example.invalid' not found" in result.stderr


def test_local_repository_becomes_a_file_url(fakes: FakeTools) -> None:
    local = fakes.root / "local repository"
    local.mkdir()
    result = fakes.run("--ref", NEW_SHA, "--repository", str(local))
    assert result.returncode == 0, result.stderr
    assert install_source(fakes) == f"git+{local.resolve().as_uri()}@{NEW_SHA}"
    assert f"from {local}" in result.stdout


def test_relative_repository_is_resolved_before_git_uses_it(fakes: FakeTools) -> None:
    local = fakes.root / "local repository"
    local.mkdir()
    result = fakes.run("--ref", "main", "--repository", "local repository")
    assert result.returncode == 0, result.stderr
    adds = [row["argv"] for row in fakes.calls("git") if row["argv"][2:4] == ["remote", "add"]]
    assert adds and adds[0][5] == str(local.resolve())
    lookups = [row["argv"] for row in fakes.calls("git") if row["argv"][:1] == ["ls-remote"]]
    assert lookups[0][2] == str(local.resolve())
    assert install_source(fakes) == f"git+{local.resolve().as_uri()}@{NEW_SHA}"
    assert f"from {local.resolve()}" in result.stdout


def test_uv_environment_is_cleared_but_tool_and_index_settings_are_kept(fakes: FakeTools) -> None:
    env = fakes.environment()
    env.update(
        {
            "UV_CONSTRAINT": "caller-constraints.txt",
            "UV_OVERRIDE": "caller-overrides.txt",
            "UV_EXCLUDE": "caller-excludes.txt",
            "UV_BUILD_CONSTRAINT": "caller-build.txt",
        }
    )
    result = fakes.run("--ref", NEW_SHA, env=env)
    assert result.returncode == 0, result.stderr
    rows = fakes.calls("uv")
    assert {row["argv"][0] for row in rows} == {"--version", "export", "tool"}
    for row in rows:
        for name in (
            "UV_CONSTRAINT",
            "UV_OVERRIDE",
            "UV_EXCLUDE",
            "UV_BUILD_CONSTRAINT",
        ):
            assert row["env"][name] is None
        assert row["env"]["UV_CACHE_DIR"] == str(fakes.cache)
        assert row["env"]["UV_INDEX_URL"] == "https://index.example/simple"
    export = next(row for row in rows if row["argv"][0] == "export")
    assert export["argv"] == [
        "export",
        "--locked",
        "--no-dev",
        "--no-emit-workspace",
        "--no-hashes",
    ]
    real = [call for call in install_calls(fakes) if "staged" not in call["env"]["UV_TOOL_DIR"]]
    assert real[0]["env"]["UV_TOOL_DIR"] == str(fakes.tools)
    assert real[0]["env"]["UV_TOOL_BIN_DIR"] == str(fakes.bin_dir)


def test_uv_tool_dirs_are_asked_for_when_the_environment_names_none(fakes: FakeTools) -> None:
    env = fakes.environment()
    env.pop("UV_TOOL_DIR")
    env.pop("UV_TOOL_BIN_DIR")
    result = fakes.run("--ref", NEW_SHA, env=env)
    assert result.returncode == 0, result.stderr
    dirs = [row["argv"] for row in fakes.calls("uv") if row["argv"][:2] == ["tool", "dir"]]
    assert dirs == [["tool", "dir"], ["tool", "dir", "--bin"]]
    assert str(fakes.default_bin / fakes.executable_name) in result.stdout


def test_relative_tool_directories_are_made_absolute(fakes: FakeTools) -> None:
    env = fakes.environment()
    env["UV_TOOL_DIR"] = "relative/tools"
    env["UV_TOOL_BIN_DIR"] = "relative/bin"
    result = fakes.run("--ref", NEW_SHA, env=env)
    assert result.returncode == 0, result.stderr
    assert f"Executable: {fakes.root / 'relative' / 'bin' / fakes.executable_name}" in result.stdout


def test_the_uv_variable_is_used_before_path(fakes: FakeTools) -> None:
    env = fakes.environment()
    env["UV"] = str(fakes.uv)
    env["PATH"] = fakes.path_with("git")
    result = fakes.run("--ref", NEW_SHA, env=env)
    assert result.returncode == 0, result.stderr
    assert fakes.calls("uv")


def test_missing_uv_fails_step_1(fakes: FakeTools) -> None:
    env = fakes.environment()
    env["PATH"] = fakes.path_with("git")
    result = fakes.run("--ref", NEW_SHA, env=env)
    assert result.returncode == 1
    assert "step 1 (check tools) failed" in result.stderr
    assert "uv was not found" in result.stderr


def test_missing_git_fails_step_1(fakes: FakeTools) -> None:
    env = fakes.environment()
    env["PATH"] = fakes.path_with("uv")
    result = fakes.run("--ref", NEW_SHA, env=env)
    assert result.returncode == 1
    assert "step 1 (check tools) failed" in result.stderr
    assert "git was not found on PATH" in result.stderr


def test_old_uv_fails_step_1(fakes: FakeTools) -> None:
    fakes.set_uv(version="uv 0.12.17 (fake)")
    result = fakes.run("--ref", NEW_SHA)
    assert result.returncode == 1
    assert "step 1 (check tools) failed" in result.stderr
    assert "uv 0.12.17 is too old" in result.stderr
    assert "0.12.18" in result.stderr
    assert install_calls(fakes) == []


def test_wrong_commit_fails_verification(fakes: FakeTools) -> None:
    fakes.set_uv(commit=OLD_SHA)
    result = fakes.run("--ref", NEW_SHA)
    assert_staged_verification_failure(fakes, result, "records commit")


def test_version_mismatch_fails_verification(fakes: FakeTools) -> None:
    fakes.set_uv(replace={"anyio": "0.0.1"})
    result = fakes.run("--ref", NEW_SHA)
    assert_staged_verification_failure(fakes, result, "lock pins 4.15.0")


def test_unpinned_extra_distribution_fails_verification(fakes: FakeTools) -> None:
    fakes.set_uv(extra=[{"name": "opentelemetry-api", "version": "1.2.3"}])
    result = fakes.run("--ref", NEW_SHA)
    assert_staged_verification_failure(fakes, result, "does not pin it")


def test_pywin32_distribution_fails_verification(fakes: FakeTools) -> None:
    fakes.set_uv(pywin32=True)
    result = fakes.run("--ref", NEW_SHA)
    assert_staged_verification_failure(fakes, result, "pywin32 distribution is installed")


def test_pywin32_file_fails_verification(fakes: FakeTools) -> None:
    fakes.set_uv(pywin32_files=["win32"])
    result = fakes.run("--ref", NEW_SHA)
    assert_staged_verification_failure(fakes, result, "pywin32 file")


def test_failing_help_fails_verification(fakes: FakeTools) -> None:
    fakes.set_uv(help_exit=3)
    result = fakes.run("--ref", NEW_SHA)
    assert_staged_verification_failure(fakes, result, "`robomate --help` exited 3")


def test_failing_mcp_help_fails_verification(fakes: FakeTools) -> None:
    fakes.set_uv(mcp_help_exit=4)
    result = fakes.run("--ref", NEW_SHA)
    assert_staged_verification_failure(fakes, result, "`robomate mcp --help` exited 4")


def test_verification_runs_the_installed_interpreter_isolated(fakes: FakeTools) -> None:
    log = fakes.root / "isolated.log"
    env = fakes.environment()
    env["FAKE_UV_ISOLATED_LOG"] = str(log)
    result = fakes.run("--ref", NEW_SHA, env=env)
    assert result.returncode == 0, result.stderr
    flags = log.read_text(encoding="utf-8").split()
    assert flags and set(flags) == {"1"}


def test_the_script_runs_from_a_copy_in_an_empty_directory(
    fakes: FakeTools, tmp_path: Path
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    copy = empty / "install-tool.py"
    copy.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    env = fakes.environment()
    env.pop("PYTHONPATH", None)
    result = fakes.run("--ref", NEW_SHA, env=env, cwd=elsewhere, script=copy)
    assert result.returncode == 0, result.stderr
    assert "robomate 0.1.0" in result.stdout


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("install_tool_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def patch_environment(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools) -> None:
    monkeypatch.delenv("UV", raising=False)
    for name, value in fakes.environment().items():
        monkeypatch.setenv(name, value)


def held_by_a_service(module: Any, fakes: FakeTools) -> list[Any]:
    """robomate held by a service, as `opencode serve --service` holds its bridge (#1008).

    The bin directory also runs uv (this command's parent) and Claude Code,
    neither of which is robomate.
    """

    process = module.RunningProcess
    service = fakes.root / "opencode" / "opencode-service.exe"
    return [
        process(300, 4, str(service)),
        process(301, 300, str(fakes.bin_dir / "robomate.exe")),
        process(302, 301, str(fakes.tools / "robomate" / "Scripts" / "python.exe")),
        process(303, 302, str(fakes.root / "python" / "python.exe")),
        process(400, 4, str(fakes.bin_dir / "uv.exe")),
        process(os.getpid(), 400, sys.executable),
        process(401, 4, str(fakes.bin_dir / "claude.exe")),
    ]


def test_running_tool_programs_match_only_robomate_and_name_its_starter(
    fakes: FakeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    processes = held_by_a_service(module, fakes)
    monkeypatch.setattr(module, "windows_processes", lambda: processes)

    blockers = module.running_tool_programs(fakes.tools, fakes.bin_dir)

    service = processes[0]
    assert blockers == [
        module.Blocker(301, str(fakes.bin_dir / "robomate.exe"), service, False),
        module.Blocker(
            302, str(fakes.tools / "robomate" / "Scripts" / "python.exe"), service, False
        ),
    ]


@pytest.mark.parametrize("name", ["robomate.exe", "robomate.cmd", "robomate.bat"])
def test_each_robomate_launcher_in_the_bin_directory_matches(
    fakes: FakeTools, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    module = _load_script()
    process = module.RunningProcess
    launcher = str(fakes.bin_dir / name)
    monkeypatch.setattr(module, "windows_processes", lambda: [process(301, 4, launcher)])

    blockers = module.running_tool_programs(fakes.tools, fakes.bin_dir)

    assert [(blocker.pid, blocker.image) for blocker in blockers] == [(301, launcher)]


def test_a_starter_is_omitted_or_unnamed_when_it_cannot_be_read(
    fakes: FakeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    process = module.RunningProcess
    launcher = str(fakes.bin_dir / "robomate.exe")
    processes = [
        process(301, 999, launcher),  # its parent has exited
        process(500, 4, None),  # another user's process: no image
        process(501, 500, launcher),
        process(601, 602, launcher),  # reused PIDs make a cycle of robomate parents
        process(602, 601, launcher),
    ]
    monkeypatch.setattr(module, "windows_processes", lambda: processes)

    blockers = module.running_tool_programs(fakes.tools, fakes.bin_dir)

    assert [(blocker.pid, blocker.starter) for blocker in blockers] == [
        (301, None),
        (501, processes[1]),
        (601, None),
        (602, None),
    ]
    _, detail = module.blocking_report(blockers)
    assert f"PID 501: {launcher}, started by PID 500 (stop with: taskkill -F -PID 501)" in detail


def test_this_command_is_never_listed_even_from_the_tool_interpreter(
    fakes: FakeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    process = module.RunningProcess
    tool_python = str(fakes.tools / "robomate" / "Scripts" / "python.exe")
    monkeypatch.setattr(module, "windows_processes", lambda: [process(os.getpid(), 4, tool_python)])

    assert module.running_tool_programs(fakes.tools, fakes.bin_dir) == []


def test_launcher_names_match_only_the_files_not_paths_under_them(
    fakes: FakeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    process = module.RunningProcess
    under_launchers = [
        str(fakes.bin_dir / name / "uv.exe")
        for name in ("robomate.exe", "robomate.cmd", "robomate.bat")
    ]
    deep_tool_program = str(fakes.tools / "robomate" / "Lib" / "site-packages" / "x" / "y.exe")
    monkeypatch.setattr(
        module,
        "windows_processes",
        lambda: [
            *(process(301 + i, 4, path) for i, path in enumerate(under_launchers)),
            process(400, 4, deep_tool_program),
        ],
    )

    blockers = module.running_tool_programs(fakes.tools, fakes.bin_dir)

    assert [(blocker.pid, blocker.image) for blocker in blockers] == [(400, deep_tool_program)]


def test_a_reused_parent_pid_is_not_named_as_the_starter(
    fakes: FakeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    process = module.RunningProcess
    launcher = str(fakes.bin_dir / "robomate.exe")
    service = process(10, 4, str(fakes.root / "service.exe"), created=100)
    unrelated = process(11, 4, str(fakes.root / "unrelated.exe"), created=300)
    monkeypatch.setattr(
        module,
        "windows_processes",
        lambda: [
            service,
            process(20, 10, launcher, created=200),  # its real parent, still running
            unrelated,
            process(21, 11, launcher, created=200),  # PID 11 was reused after its parent exited
        ],
    )

    blockers = module.running_tool_programs(fakes.tools, fakes.bin_dir)

    assert [(blocker.pid, blocker.starter) for blocker in blockers] == [(20, service), (21, None)]
    _, detail = module.blocking_report(blockers)
    assert "unrelated.exe" not in detail


@pytest.mark.parametrize(
    ("parent_created", "child_created"),
    [(None, 200), (300, None)],
    ids=["parent-time-unknown", "child-time-unknown"],
)
def test_a_parent_is_still_named_when_one_creation_time_is_unknown(
    fakes: FakeTools,
    monkeypatch: pytest.MonkeyPatch,
    parent_created: int | None,
    child_created: int | None,
) -> None:
    # Only two known times can show a reused PID, so one unknown time keeps the link.
    module = _load_script()
    process = module.RunningProcess
    service = process(10, 4, str(fakes.root / "service.exe"), created=parent_created)
    launcher = str(fakes.bin_dir / "robomate.exe")
    monkeypatch.setattr(
        module,
        "windows_processes",
        lambda: [service, process(20, 10, launcher, created=child_created)],
    )

    blockers = module.running_tool_programs(fakes.tools, fakes.bin_dir)

    assert blockers == [module.Blocker(20, launcher, service, False)]


def test_a_reused_parent_pid_does_not_make_robomate_an_ancestor_of_this_command(
    fakes: FakeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    process = module.RunningProcess
    launcher = str(fakes.bin_dir / "robomate.exe")
    monkeypatch.setattr(
        module,
        "windows_processes",
        lambda: [
            # This command's real parent exited and robomate later took its PID.
            process(301, 4, launcher, created=600),
            process(os.getpid(), 301, sys.executable, created=500),
        ],
    )

    blockers = module.running_tool_programs(fakes.tools, fakes.bin_dir)
    cause, detail = module.blocking_report(blockers)

    assert blockers == [module.Blocker(301, launcher, None, False)]
    assert cause == "robomate is running from the existing tool environment or launcher"
    assert "taskkill -F -PID 301" in detail


def test_a_robomate_ancestor_of_this_command_is_not_offered_to_stop(
    fakes: FakeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script()
    process = module.RunningProcess
    launcher = str(fakes.bin_dir / "robomate.exe")
    service = process(300, 4, str(fakes.root / "service.exe"))
    monkeypatch.setattr(
        module,
        "windows_processes",
        lambda: [service, process(301, 300, launcher), process(os.getpid(), 301, sys.executable)],
    )

    blockers = module.running_tool_programs(fakes.tools, fakes.bin_dir)
    cause, detail = module.blocking_report(blockers)

    assert blockers == [module.Blocker(301, launcher, service, True)]
    assert cause == "this install command runs inside robomate"
    assert (
        f"PID 301: {launcher}, started by PID 300: {service.image} "
        "(this install command runs inside it)"
    ) in detail
    assert "from a shell that robomate did not start" in detail
    assert module.RESTART_STARTER in detail
    assert "taskkill" not in detail


def test_running_tool_preflight_preserves_the_existing_install(
    fakes: FakeTools,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert fakes.run("--ref", OLD_SHA).returncode == 0
    module = _load_script()
    patch_environment(monkeypatch, fakes)
    processes = held_by_a_service(module, fakes)
    monkeypatch.setattr(module, "windows_processes", lambda: processes)

    assert module.main(["--ref", NEW_SHA]) == 1
    _, err = capsys.readouterr()
    service = str(fakes.root / "opencode" / "opencode-service.exe")
    tool_python = str(fakes.tools / "robomate" / "Scripts" / "python.exe")
    assert (
        "step 5 (install) not started: "
        "robomate is running from the existing tool environment or launcher"
    ) in err
    assert (
        f"PID 301: {fakes.bin_dir / 'robomate.exe'}, started by PID 300: {service} "
        "(stop with: taskkill -F -PID 301)"
    ) in err
    assert (
        f"PID 302: {tool_python}, started by PID 300: {service} (stop with: taskkill -F -PID 302)"
    ) in err
    assert "may need restarting or reloading" in err and "`opencode reload`" in err
    assert err.rstrip().endswith(module.UNCHANGED)
    for absent in ("uv.exe", "claude.exe", "PID 303", "Stop-Process", "Stop any running hubs"):
        assert absent not in err
    assert len(install_calls(fakes)) == 3  # existing install, then only the new staged install
    help_result = subprocess.run(
        [str(fakes.bin_dir / fakes.executable_name), "--help"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert help_result.returncode == 0


@pytest.mark.parametrize(
    "raised",
    [OSError("access denied"), subprocess.TimeoutExpired(["robomate", "--help"], 10)],
)
def test_existing_install_status_does_not_mask_a_failed_usability_probe(
    fakes: FakeTools, monkeypatch: pytest.MonkeyPatch, raised: BaseException
) -> None:
    module = _load_script()
    executable = fakes.bin_dir / fakes.executable_name
    executable.parent.mkdir(parents=True)
    executable.write_text("placeholder", encoding="utf-8")

    def fail_help(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise raised

    monkeypatch.setattr(module.subprocess, "run", fail_help)
    status = module.existing_install_status(fakes.bin_dir)

    assert "Could not determine whether the existing robomate install is usable" in status


def test_a_cleanup_failure_after_a_verified_install_prints_the_result(
    fakes: FakeTools,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_script()
    monkeypatch.setattr(module, "remove_scratch", lambda scratch: "permission denied")
    patch_environment(monkeypatch, fakes)
    assert module.main(["--ref", NEW_SHA]) == 0
    out, err = capsys.readouterr()
    assert "robomate 0.1.0" in out
    assert f"Commit: {NEW_SHA}" in out
    assert "Executable:" in out
    assert "could not remove the temporary directory" in err
    assert "permission denied" in err
    assert "verified" in err


def test_a_cleanup_failure_during_a_failed_install_keeps_the_step_report(
    fakes: FakeTools,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_script()
    fakes.set_uv(fail_staged=True)
    monkeypatch.setattr(module, "remove_scratch", lambda scratch: "permission denied")
    patch_environment(monkeypatch, fakes)
    assert module.main(["--ref", NEW_SHA]) == 1
    out, err = capsys.readouterr()
    assert "step 4 (staged install and verification) failed" in err
    assert "could not remove the temporary directory" in err


@pytest.mark.skipif(os.name == "nt", reason="a 0000 directory is still removable on Windows")
def test_an_unreadable_temporary_directory_is_reported_not_a_traceback(
    fakes: FakeTools,
) -> None:
    fakes.set_uv(locked_directory=True)
    try:
        result = fakes.run("--ref", NEW_SHA)
        assert result.returncode == 0, result.stderr
        assert "robomate 0.1.0" in result.stdout
        assert f"Commit: {NEW_SHA}" in result.stdout
        assert "Executable:" in result.stdout
        assert "could not remove the temporary directory" in result.stderr
        assert "Traceback" not in result.stderr
    finally:
        for parent in (fakes.tools, fakes.temp):
            locked = list(parent.glob("robomate/locked-probe"))
            locked += list(parent.glob("install-tool.py-*/staged-tools/robomate/locked-probe"))
            for path in locked:
                path.chmod(0o700)


def test_local_release_selection_and_downgrade_guard(fakes: FakeTools) -> None:
    """Use real Git history and the fake uv's on-disk tool on both CI platforms."""
    repo = fakes.root / "repo"
    repo.mkdir()
    env = fakes.environment()
    env["PATH"] = os.environ["PATH"]
    env["UV"] = str(fakes.uv)
    fakes.set_uv(robomate_version="0.10.0")

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=repo,
            encoding="utf-8",
            timeout=LIVENESS_S,
        ).strip()

    def install_at(sha: str, *args: str) -> str:
        result = fakes.run("--repository", str(repo), *args, env=env)
        assert result.returncode == 0, result.stderr
        assert f"Commit: {sha}" in result.stdout
        return result.stdout

    git("init", "-b", "main")
    (repo / "pyproject.toml").write_text('[project]\nname = "robomate"\n', encoding="utf-8")
    git("add", "pyproject.toml")
    git("commit", "-m", "first")
    first = git("rev-parse", "HEAD")
    assert "No final release tags" in install_at(first)
    git("tag", "v0.9.0-rc.1")
    assert "No final release tags" in install_at(first)
    git("tag", "v0.9.0")
    assert "v0.9.0" in install_at(first)

    git("commit", "--allow-empty", "-m", "release")
    release = git("rev-parse", "HEAD")
    git("tag", "-a", "v0.10.0", "-m", "final")
    git("commit", "--allow-empty", "-m", "newer main with unchanged version")
    newest = git("rev-parse", "HEAD")
    git("tag", "v1.0.0-rc.1")
    assert "v0.10.0" in install_at(release)
    assert "robomate 0.10.0" in install_at(newest, "--ref", "main")
    (metadata,) = fakes.tools.rglob("direct_url.json")
    before = metadata.read_bytes()
    assert json.loads(before)["vcs_info"]["commit_id"] == newest
    calls = len(install_calls(fakes))
    refused = fakes.run("--repository", str(repo), env=env)
    assert refused.returncode == 1
    assert "newer" in refused.stderr and "--ref main" in refused.stderr
    assert "--ref v0.10.0" in refused.stderr and "not changed" in refused.stderr
    assert metadata.read_bytes() == before
    assert len(install_calls(fakes)) == calls + 1  # staged only
    install_at(release, "--ref", "v0.10.0")
    install_at(first, "--ref", first)


def test_default_refuses_higher_package_version_or_missing_provenance(fakes: FakeTools) -> None:
    fakes.set_uv(robomate_version="0.10.0")
    assert fakes.run("--ref", NEW_SHA).returncode == 0
    fakes.set_git(tags={"v0.9.0": {"object": NEW_SHA}})
    fakes.set_uv(robomate_version="0.9.0")
    refused = fakes.run()
    assert refused.returncode == 1 and "newer" in refused.stderr
    (metadata,) = fakes.tools.rglob("direct_url.json")
    metadata.unlink()
    refused = fakes.run()
    assert refused.returncode == 1 and "could not verify" in refused.stderr
    assert "--ref v0.9.0" in refused.stderr and not metadata.exists()
