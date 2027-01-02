"""End-to-end operator CLI tests in a disposable Git checkout."""

import argparse
import asyncio
import errno
import io
import json
import os
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from typing import Any, cast

import anyio
import conftest
import httpx
import pytest
import robomate.cli as cli
from agent_hub.database import database, initialize_database
from agent_hub.store import HubStore
from agent_hub_common import (
    SCHEMA_VERSION,
    AgentProfile,
    MetaKeys,
    TaskState,
    WorkflowStatus,
    to_iso,
)
from agent_hub_common.discovery import (
    BINDING_FILENAME,
    Binding,
    GitTimeoutError,
    HubEndpoint,
    HubPlacement,
    checkout_git_dir,
    legacy_state_dir,
    local_hub,
    read_binding,
    read_hub_json,
    resolve_repository,
    write_binding,
    write_hub_json,
)
from agent_hub_common.logging_setup import clear_hub_logging
from agent_hub_common.registry import (
    HEALTHZ_LIVE_PID_TIMEOUT_S,
    HealthCheck,
    process_alive,
    register,
    registry_path,
)
from agent_hub_common.startup import PREFIX as STAGE_PREFIX
from conftest import reserve_port_block
from delivery_support import HEAD, PR, finish_run, seed_delivery
from robomate.cli import _bind
from timing import LIVENESS_S, FrozenClock, wait_until_sync

CLI = str(Path(sys.executable).with_name("robomate.exe" if sys.platform == "win32" else "robomate"))


# #270: allow two 5 s registry locks, a 15 s live-PID health probe, and
# two 15 s RPCs (answer --option), plus LIVENESS_S for the process's own
# startup on a loaded host, as await_hub (#372): 10 + 15 + 30 + 60 = 115 s.
# A hang bound, not a budget.
CLI_COMMAND_TIMEOUT_S = 10 + HEALTHZ_LIVE_PID_TIMEOUT_S + 2 * cli._RPC_TIMEOUT_S + LIVENESS_S
# After down/terminate, allow scheduling and the launcher to reap its child.
PROCESS_EXIT_TIMEOUT_S = 30.0


def _run_cli(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Capture UTF-8 on both ends; report partial output and elapsed time on a hang."""
    kwargs["env"] = {**kwargs.get("env", os.environ), "PYTHONIOENCODING": "utf-8"}
    kwargs["encoding"] = "utf-8"
    kwargs.setdefault("timeout", CLI_COMMAND_TIMEOUT_S)
    started = time.monotonic()
    try:
        return subprocess.run(argv, **kwargs)
    except subprocess.TimeoutExpired as exc:

        def decoded(output: str | bytes | None) -> str:
            return (
                output.decode("utf-8", errors="replace")
                if isinstance(output, bytes)
                else output or ""
            )

        raise AssertionError(
            f"{argv!r} timed out after {time.monotonic() - started:.1f}s "
            f"(budget {kwargs['timeout']:g}s)\n"
            f"--- child stdout (partial) ---\n{decoded(exc.stdout)}\n"
            f"--- child stderr (partial) ---\n{decoded(exc.stderr)}"
        ) from exc


def _inproc_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cwd: Path,
    env: dict[str, str],
    *args: str,
) -> subprocess.CompletedProcess[str]:
    """Run the CLI in-process via cli.main(), returning a CompletedProcess-like.

    #265: read-only status/inbox/ls/answer/snapshot against a running hub cost
    ~2-4 s per subprocess on native Windows (Python import). In-process
    exercises the same cli.main() arg parsing plus _status/_inbox/_answer/_ls/
    _snapshot and find_hub/_rpc paths against the live hub, without the process
    boundary.     Lifecycle (up/down/forget/port reuse/stop-restart/hubs.json)
    stays subprocess per #145. Each call sets cwd/env via monkeypatch (per-test,
    xdist-safe: no hub is shared between workers).
    """

    # A prior call may have set an override (e.g. ROBOMATE_OPERATOR_TOKEN_FILE
    # for one answer call) that this call's env does not carry: a subprocess
    # would not see it, so remove any ROBOMATE_* not in this env first.
    for key in [k for k in os.environ if k.startswith("ROBOMATE_") and k not in env]:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(sys, "argv", ["robomate", *args])
    capsys.readouterr()
    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        if exc.code is None:
            code = 0
        elif isinstance(exc.code, int):
            code = exc.code
        else:
            code = 1
    out, err = capsys.readouterr()
    return subprocess.CompletedProcess(["robomate", *args], code, out, err)


def read_hub(checkout: Path) -> dict[str, Any] | None:
    """The hub.json of the hub a checkout owns, wherever its state is, or None."""

    hub = local_hub(checkout)
    return None if hub is None else hub.info


def _legacy_placement(checkout: Path) -> HubPlacement:
    """Where a hub that left its state in the checkout before Step 6 runs, in place."""

    state = legacy_state_dir(checkout)
    return HubPlacement(state, state / "token", False)


def hub_token(checkout: Path) -> Path:
    """The token file of the hub a checkout owns."""

    hub = local_hub(checkout)
    assert hub is not None, f"no hub is recorded for {checkout}"
    return hub.token_file


def hub_state(checkout: Path) -> Path:
    """The state directory of the hub a checkout owns."""

    hub = local_hub(checkout)
    assert hub is not None, f"no hub is recorded for {checkout}"
    return hub.state_dir


def init_checkout(root: Path) -> None:
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:example/repo.git"],
        cwd=root,
        check=True,
    )
    subprocess.run(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        cwd=root,
        check=True,
    )
    # A commit and an origin/<default> ref, so a hub's worktree creation at
    # join (`git worktree add --detach <path> origin/main`, M2 Step 7a #244)
    # has something to check out in live-hub tests.
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", "commit"]
        + ["--allow-empty", "-m", "start"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repository(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "repo"
    init_checkout(root)
    env = {
        **os.environ,
        "XDG_STATE_HOME": str(tmp_path / "xdg"),
        # registry_path() uses %LOCALAPPDATA% on Windows, so isolate it too;
        # otherwise the tests read and prune the operator's real hub registry.
        "LOCALAPPDATA": str(tmp_path / "localappdata"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"),
        "APPDATA": str(tmp_path / "appdata"),
        # The first-free scan runs in this test's own block, not from 8420,
        # so hubs and test suites elsewhere on the host can't move it (#204).
        "ROBOMATE_BASE_PORT": str(reserve_port_block()),
        "PYTHONIOENCODING": "utf-8",
    }
    return root, env


def start(root: Path, env: dict[str, str], *args: str) -> subprocess.Popen[str]:
    """Start `robomate up` with hub output sent to files, not pipes.

    Nothing reads the hub's output while it runs, so pipes both leak handles
    (#121) and risk blocking the hub once the pipe buffer fills. Files remove
    both risks; use _hub_stdout/_hub_stderr to read them after exit.
    """
    return _start_logged(root, env, [CLI, "up", *args])


def _start_logged(root: Path, env: dict[str, str], argv: list[str]) -> subprocess.Popen[str]:
    xdg = env.get("XDG_STATE_HOME")
    parent = Path(xdg).parent if xdg else Path(tempfile.gettempdir())
    log_dir = Path(tempfile.mkdtemp(prefix="hub-logs-", dir=parent if parent.is_dir() else None))
    stdout_path = log_dir / "stdout.log"
    stderr_path = log_dir / "stderr.log"
    with open(stdout_path, "w") as out, open(stderr_path, "w") as err:
        process = subprocess.Popen(
            argv,
            cwd=root,
            env=env,
            text=True,
            stdout=out,
            stderr=err,
        )
    process._stdout_log = stdout_path  # type: ignore[attr-defined]
    process._stderr_log = stderr_path  # type: ignore[attr-defined]
    # Read beside the first stage marker's wall time (#372).
    process._launched_at = datetime.now(UTC)  # type: ignore[attr-defined]
    return process


def _hub_stdout(process: subprocess.Popen[str]) -> str:
    path = getattr(process, "_stdout_log", None)
    if path is not None:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    assert process.stdout is not None
    return process.stdout.read()


def _hub_stderr(process: subprocess.Popen[str]) -> str:
    path = getattr(process, "_stderr_log", None)
    if path is not None:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    assert process.stderr is not None
    return process.stderr.read()


def _read_log_file(path: Path) -> str:
    """A hub's persistent log (#652), or "" while it does not exist yet."""

    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _startup_diagnostics(root: Path, process: subprocess.Popen[str], elapsed: float) -> str:
    """What a startup failure needs: process state, hub.json, stages reached, the hub's output.

    `robomate up` marks each startup stage on stderr with its wall time (#372).
    Against the launch time, the first marker shows how long the interpreter
    and imports took; no marker at all means the process never got that far.
    """

    returncode = process.poll()
    state = "still running" if returncode is None else f"exited with {returncode}"
    launched = getattr(process, "_launched_at", None)
    # hub.json before the output: the stages read after it are at least as far along.
    hub = read_hub(root)
    stdout = _hub_stdout(process)
    stderr = _hub_stderr(process)
    stages = [line for line in stderr.splitlines() if line.startswith(STAGE_PREFIX)]
    listed = "".join(f"{line}\n" for line in stages)
    return (
        f"after {elapsed:.1f}s the `robomate up` process (pid {process.pid}) is {state}\n"
        f"launched at {launched.isoformat(timespec='milliseconds') if launched else '?'}\n"
        f"last startup stage: {stages[-1] if stages else 'none'}\n"
        f"hub.json: {hub!r}\n"
        f"--- startup stages ---\n{listed}"
        f"--- hub stdout ---\n{stdout}\n"
        f"--- hub stderr ---\n{stderr}"
    )


def await_hub(
    root: Path, process: subprocess.Popen[str], timeout_s: float = LIVENESS_S
) -> dict[str, object]:
    """Wait for the hub's pid in hub.json and its completed live registration.

    `started()` marks "registered live" on stderr after writing hubs.json.
    Wait for that marker as well as hub.json so every caller sees a live
    registry entry (#420).

    `timeout_s` is a hang bound, not a budget (#372, timing policy): a passing
    start never comes near it, so it costs time only when startup is already
    failing. A start takes about 4 s on an idle Windows desktop and up to 33 s
    on one starved to two cores under a full suite, mostly interpreter start
    and imports, which is how the earlier 30 s budget failed on CI. The
    diagnostics, not the bound, explain a failure, through the stage markers;
    that is why this loop is its own, not `wait_until_sync`.
    """

    started = time.monotonic()
    while (elapsed := time.monotonic() - started) < timeout_s:
        data = read_hub(root)
        pid = int((data or {}).get("pid") or 0)
        registered = any(
            line.startswith(f"{STAGE_PREFIX}registered live at ")
            for line in _hub_stderr(process).splitlines()
        )
        if data and pid and registered:
            if pid == process.pid:
                return data
            if sys.platform == "win32" and process.poll() is None and process_alive(pid):
                # On Windows the console-script launcher spawns the hub in a
                # child python process, so hub.json records the server PID
                # rather than the launcher PID tracked by Popen.
                return data
        if process.poll() is not None:
            raise AssertionError(
                f"hub exited early\n{_startup_diagnostics(root, process, elapsed)}"
            )
        time.sleep(0.05)
    raise AssertionError(f"hub did not start\n{_startup_diagnostics(root, process, elapsed)}")


def await_registry(
    env: dict[str, str],
    matches: Callable[[list[dict[str, Any]]], bool],
    timeout_s: float = LIVENESS_S,
) -> list[dict[str, Any]]:
    """Poll hubs.json until its entries satisfy `matches`, and return them (#180).

    `await_hub` already waits for live registration; this helper checks the
    expected entries and their fields. A read that meets `robomate`'s os.replace of
    hubs.json fails on Windows with a sharing violation (EACCES) that clears
    within milliseconds; retry it like any other not-yet state.
    """

    path = registry_path(env)
    deadline = time.monotonic() + timeout_s
    while True:
        entries: list[dict[str, Any]] | None
        try:
            entries = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            entries = []
        except PermissionError:
            if sys.platform != "win32":
                raise
            entries = None
        if entries is not None and matches(entries):
            return entries
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"{path} did not reach the expected entries; last read {entries!r}"
            )
        time.sleep(0.05)


def await_hub_stdout(
    process: subprocess.Popen[str], needle: str, timeout_s: float = LIVENESS_S
) -> str:
    """Poll a hub's stdout log until `needle` appears (#327 signature 3).

    `await_hub` already waits for live registration, but `started()` prints
    the "running" text afterwards. Wait for the requested text before
    checking the printed URL, paths or port-reuse message.
    """

    deadline = time.monotonic() + timeout_s
    while True:
        printed = _hub_stdout(process)
        if needle in printed:
            return printed
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"hub stdout did not contain {needle!r}\n"
                f"--- stdout ---\n{printed}\n--- stderr ---\n{_hub_stderr(process)}"
            )
        time.sleep(0.05)


@contextmanager
def _cleanup_step(pending: BaseException | None, what: str) -> Iterator[None]:
    """Raise a cleanup failure, or note it on the failure already propagating."""

    try:
        yield
    except Exception as failure:
        if pending is None:
            raise
        pending.add_note(f"cleanup {what} also failed: {failure!r}")


def stop(root: Path, env: dict[str, str], process: subprocess.Popen[str]) -> None:
    """Stop the hub with `robomate down`, asserting it shuts down cleanly.

    Called from a `finally` while a test failure propagates, it still stops
    the hub but must not replace that failure: a failed `down` (as after a
    hub that never started, #197) or a failed fallback termination becomes a
    note on the original exception.
    """

    pending = sys.exception()
    try:
        with _cleanup_step(pending, f"`robomate down` in {root}"):
            result = _run_cli(
                [CLI, "down"],
                cwd=root,
                env=env,
                text=True,
                capture_output=True,
                timeout=CLI_COMMAND_TIMEOUT_S,
            )
            assert result.returncode == 0, result.stderr
            assert process.wait(timeout=PROCESS_EXIT_TIMEOUT_S) == 0
    finally:
        with _cleanup_step(pending, f"terminating pid {process.pid}"):
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_cli_import_leaves_pydantic_and_the_hub_unloaded() -> None:
    """#647: `status`, `down`, `ls`, `inbox` and `answer` pay no pydantic cost."""

    script = (
        "import sys, robomate.cli\n"
        "print(sorted(m for m in ('pydantic', 'pydantic_core', 'agent_hub', 'fastapi')"
        " if m in sys.modules))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=CLI_COMMAND_TIMEOUT_S,
    )
    assert result.stdout.strip() == "[]"


# Stands in for a hub that is alive but never records itself in hub.json.
_SILENT_HUB = (
    "import sys, time; print('hub stdout so far', flush=True); "
    f"print({STAGE_PREFIX!r} + 'registered at 2026-01-01T00:00:00.000+00:00 (+0.100 s)', "
    "file=sys.stderr); "
    "print('hub stderr so far', file=sys.stderr, flush=True); time.sleep(60)"
)


def test_await_hub_timeout_reports_the_hub_output(
    repository: tuple[Path, dict[str, str]],
) -> None:
    root, env = repository
    process = _start_logged(root, env, [sys.executable, "-c", _SILENT_HUB])
    try:
        wait_until_sync(lambda: "so far" in _hub_stderr(process), "the stand-in hub has printed")
        with pytest.raises(AssertionError, match="hub did not start") as caught:
            await_hub(root, process, timeout_s=0.2)
        message = str(caught.value)
        assert f"(pid {process.pid}) is still running" in message
        assert "hub.json: None" in message
        assert "hub stdout so far" in message and "hub stderr so far" in message
        assert re.search(r"^launched at \d{4}-\d\d-\d\dT", message, re.MULTILINE)
        assert f"last startup stage: {STAGE_PREFIX}registered at " in message
    finally:
        process.terminate()
        process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_startup_stages_reach_the_diagnostics_of_a_failed_up(
    repository: tuple[Path, dict[str, str]],
) -> None:
    """#372: a startup that fails names on stderr every stage it reached, in order.

    Holding the machine registry's lock makes `robomate up` fail at the
    register step, once its lock wait gives up, after it wrote the identity.
    The test asserts which stages appear and in what order, never how long
    one took (timing policy, rule 5).
    """

    root, env = repository
    lock = registry_path(env).with_name("registry.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch()
    process = start(root, env)
    try:
        with pytest.raises(AssertionError, match="hub exited early") as caught:
            await_hub(root, process)
    finally:
        lock.unlink()
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)
    message = str(caught.value)
    listed = message.split("--- startup stages ---\n", 1)[1].split("--- hub stdout ---", 1)[0]
    stages = [re.sub(r" at \S+ \(\+[\d.]+ s\)$", "", line) for line in listed.splitlines()]
    expected = [
        f"{STAGE_PREFIX}{name}"
        for name in (
            "command started",
            "repository resolved",
            "checkout lock held",
            "previous hub checked",
            "identity written",
        )
    ]
    if (
        stages != expected
        or f"last startup stage: {STAGE_PREFIX}identity written at " not in message
    ):
        pytest.fail(
            f"Unexpected startup stages: {stages!r}\nFull diagnostics:\n{message}", pytrace=False
        )
    if "timed out waiting for registry lock" not in message:
        pytest.fail(f"Missing registry lock timeout in full diagnostics:\n{message}", pytrace=False)


def test_startup_watchdog_can_interrupt_blocking_database_initialization(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """A blocked lifespan must fail startup rather than disable the watchdog (#575)."""
    root, env = repository
    shim = tmp_path / "shim"
    shim.mkdir()
    # Allow the hub to reach the injected stall on a loaded host; this is a
    # hang bound, not a claim about how quickly the startup thread runs.
    watchdog_s = LIVENESS_S / 4
    (shim / "sitecustomize.py").write_text(
        "import time\n"
        "import agent_hub.app as app\n"
        "import agent_hub.main as main\n"
        f"main._START_TIMEOUT_S = {watchdog_s!r}\n"
        "original = app.initialize_database\n"
        "def delayed(*args, **kwargs):\n"
        f"    time.sleep({LIVENESS_S + 15})\n"
        "    return original(*args, **kwargs)\n"
        "app.initialize_database = delayed\n",
        encoding="utf-8",
    )
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(shim), env.get("PYTHONPATH", ""))))
    process = start(root, env)
    try:
        with pytest.raises(AssertionError, match="hub exited early") as caught:
            await_hub(root, process)
        assert f"hub did not start serving within {watchdog_s:g} s" in str(caught.value)
        assert "database initialization started" in str(caught.value)
    finally:
        if process.poll() is None:
            stop(root, env, process)


@pytest.mark.parametrize("failure", ["hub_unlink", "hub_restore", "binding_unlink"])
def test_up_preserves_registry_error_when_rollback_fails(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    from agent_hub_common.registry import RegistryError

    root, env = repository
    original_unlink = Path.unlink
    original_write_hub_json = write_hub_json
    if failure == "hub_restore":
        write_hub_json(legacy_state_dir(root), {"hub_id": "old", "name": "repo"})

    def fail_register(entry: dict[str, Any]) -> None:
        raise RegistryError("timed out waiting for registry lock")

    def fail_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if (failure == "hub_unlink" and path.name == "hub.json") or (
            failure == "binding_unlink" and path.name == BINDING_FILENAME
        ):
            raise PermissionError("rollback denied")
        original_unlink(path, *args, **kwargs)

    def fail_restore(path: Path, value: Any) -> None:
        if failure == "hub_restore" and value == {"hub_id": "old", "name": "repo"}:
            raise PermissionError("rollback denied")
        original_write_hub_json(path, value)

    monkeypatch.setattr(cli, "register", fail_register)
    monkeypatch.setattr(Path, "unlink", fail_unlink)
    monkeypatch.setattr(cli, "write_hub_json", fail_restore)
    result = _inproc_cli(monkeypatch, capsys, root, env, "up")
    assert result.returncode == 1
    assert "timed out waiting for registry lock" in result.stderr
    assert "rollback denied" in result.stderr
    assert (read_binding(checkout_git_dir(root)) is not None) == (failure == "binding_unlink")


def _failed_down(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """`robomate down` for a hub that never recorded itself, without the CLI's import time."""

    return subprocess.CompletedProcess(argv, 1, "", "robomate: no hub is recorded for checkout")


class _UnstoppableHub:
    """A hub process that survives terminate(): every wait times out."""

    pid = 0

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        raise subprocess.TimeoutExpired("robomate up", timeout or 0)


def test_stop_during_a_failure_keeps_that_failure(
    repository: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, env = repository
    monkeypatch.setattr(subprocess, "run", _failed_down)
    process = _start_logged(root, env, [sys.executable, "-c", _SILENT_HUB])
    with pytest.raises(AssertionError) as caught:
        try:
            raise AssertionError("hub did not start")
        finally:
            stop(root, env, process)
    assert caught.value.args == ("hub did not start",)
    assert process.poll() is not None
    notes = getattr(caught.value, "__notes__", [])
    assert len(notes) == 1 and "no hub is recorded" in notes[0]
    # Without a failure in flight, the same failed `down` is the test's failure.
    process = _start_logged(root, env, [sys.executable, "-c", _SILENT_HUB])
    with pytest.raises(AssertionError, match="no hub is recorded"):
        stop(root, env, process)
    assert process.poll() is not None


def test_stop_during_a_failure_keeps_it_when_termination_fails(
    repository: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, env = repository
    monkeypatch.setattr(subprocess, "run", _failed_down)
    process = cast(subprocess.Popen[str], _UnstoppableHub())
    with pytest.raises(AssertionError) as caught:
        try:
            raise AssertionError("hub did not start")
        finally:
            stop(root, env, process)
    assert caught.value.args == ("hub did not start",)
    down, termination = caught.value.__notes__
    assert "`robomate down`" in down and "no hub is recorded" in down
    assert "terminating pid 0" in termination and "TimeoutExpired" in termination
    # Without a failure in flight, the failed termination is not hidden.
    with pytest.raises(subprocess.TimeoutExpired):
        stop(root, env, process)


def test_up_down_reuse_and_duplicate(repository: tuple[Path, dict[str, str]]) -> None:
    root, env = repository
    first = start(root, env)
    try:
        info = await_hub(root, first)
        assert info["hub_id"]
        assert info["robomate_version"] == version("robomate-cli")
        # A new hub keeps its state beside its agent worktrees, not in the checkout
        # (spec §4), and its token alone in a directory of its own (spec §12).
        namespace = root.parent / "repo.robomate" / "repo"
        state = hub_state(root)
        assert state == namespace / "state"
        assert not (root / ".robomate").exists()
        assert not (state / "token").exists()
        if sys.platform != "win32":
            assert state.stat().st_mode & 0o777 == 0o700
            assert (namespace / "token").stat().st_mode & 0o777 == 0o700
            assert (namespace / "token" / "token").stat().st_mode & 0o777 == 0o600
        assert not (root / ".git/info/exclude").exists() or "/.robomate/" not in (
            root / ".git/info/exclude"
        ).read_text(encoding="utf-8")
        with urllib.request.urlopen(f"{info['url']}/healthz") as response:
            assert json.load(response)["hub_id"] == info["hub_id"]
        second = _run_cli(
            [CLI, "up"],
            cwd=root,
            env=env,
            text=True,
            capture_output=True,
            timeout=CLI_COMMAND_TIMEOUT_S,
        )
        assert second.returncode == 1
        assert "already running" in second.stderr
        stop(root, env, first)
        stopped = read_hub(root)
        assert stopped is not None and stopped["port"] == info["port"]
        assert stopped["pid"] is None and stopped["started_at"] is None
        restarted = start(root, env)
        try:
            again = await_hub(root, restarted)
            assert (again["port"], again["hub_id"]) == (info["port"], info["hub_id"])
        finally:
            stop(root, env, restarted)
    finally:
        if first.poll() is None:
            first.terminate()
            first.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_up_redirected_output_escapes_unencodable_checkout(
    repository: tuple[Path, dict[str, str]],
) -> None:
    root, env = repository
    root = root.parent / "drivér → ā"
    init_checkout(root)
    # Force the redirected Windows code page on every platform so CI also
    # exercises this regression when its Python defaults to UTF-8.
    env = {**env, "PYTHONIOENCODING": "cp1252:strict"}
    port = reserve_port_block(1)
    process = start(root, env, "--port", str(port))
    try:
        info = await_hub(root, process)
        # Startup metadata is written before the path output; wait for the last
        # flushed line to establish that startup printing has finished.
        await_hub_stdout(process, "ROBOMATE_TOKEN_FILE=")
        output = Path(process._stdout_log).read_bytes().decode("cp1252")  # type: ignore[attr-defined]
        expected = str(root).encode("cp1252", errors="backslashreplace").decode("cp1252")
        assert f"Hub checkout: {expected}" in output
        assert "\\u2192" in output and "\\u0101" in output
        # #377: the hub's startup logging on stderr is escaped the same way,
        # rather than becoming a logging error on the state path's characters.
        stderr = Path(process._stderr_log).read_bytes().decode("cp1252")  # type: ignore[attr-defined]
        escaped_database = (
            str(hub_state(root) / "hub.db")
            .encode("cp1252", errors="backslashreplace")
            .decode("cp1252")
        )
        assert (
            f"INFO:agent_hub.app:SQLite database ready at {escaped_database}" in stderr.splitlines()
        )
        assert "Logging error" not in stderr
        # #652: the persistent file is UTF-8 whatever the console code page:
        # the unencodable path is stored, not escaped or dropped.
        log_file = hub_state(root) / "logs" / "hub.log"
        wait_until_sync(
            lambda: str(hub_state(root) / "hub.db") in _read_log_file(log_file),
            "the UTF-8 log file holds the state path",
        )
        file_content = _read_log_file(log_file)
        assert "→" in file_content and "ā" in file_content
        assert "\\u2192" not in file_content
        with urllib.request.urlopen(f"{info['url']}/healthz", timeout=LIVENESS_S) as response:
            assert json.load(response)["status"] == "ok"
    finally:
        stop(root, env, process)


def test_up_shows_the_hub_startup_logging_on_stderr(
    repository: tuple[Path, dict[str, str]],
) -> None:
    """#377: `up` serves the hub in-process, so it configures logging itself."""

    root, env = repository
    process = start(root, env)
    try:
        await_hub(root, process)
        database = hub_state(root) / "hub.db"
        wait_until_sync(
            lambda: f"SQLite database ready at {database}" in _hub_stderr(process),
            "`robomate up` logs the hub's database path to stderr",
        )
        lines = _hub_stderr(process).splitlines()
        visible = [
            f"SQLite database ready at {database}",
            "Operator credential loaded",
            "Serving role guides from ",
            "Call accounting on: ",
            f"Bearer token ready at {hub_token(root)}",
            "check_merge_gate reads GitHub repository ",
        ]
        missing = [
            text
            for text in visible
            if not any(line.startswith(f"INFO:agent_hub.app:{text}") for line in lines)
        ]
        assert not missing, f"`robomate up` dropped INFO startup lines: {missing}"
        # #652: the default level's records also reach the persistent file,
        # with a timestamp, in the same `INFO:agent_hub.app:` format.
        log_file = hub_state(root) / "logs" / "hub.log"
        wait_until_sync(
            lambda: f"SQLite database ready at {database}" in _read_log_file(log_file),
            "`robomate up` writes the hub's database path to its log file",
        )
        file_lines = _read_log_file(log_file).splitlines()
        missing_from_file = [
            text
            for text in visible
            if not any(f"INFO:agent_hub.app:{text}" in line for line in file_lines)
        ]
        assert not missing_from_file, (
            f"`robomate up` dropped INFO startup lines from its log file: {missing_from_file}"
        )
        assert re.search(
            rf"^\d{{4}}-\d\d-\d\d \d\d:\d\d:\d\d,\d{{3}} "
            rf"INFO:agent_hub\.app:SQLite database ready at {re.escape(str(database))}",
            _read_log_file(log_file),
            re.MULTILINE,
        )
        if sys.platform != "win32":
            assert log_file.stat().st_mode & 0o777 == 0o600
            assert log_file.parent.stat().st_mode & 0o777 == 0o700
    finally:
        stop(root, env, process)


def test_up_output_never_contains_a_token_value(
    repository: tuple[Path, dict[str, str]],
) -> None:
    """#377: the newly visible logging still prints the token's path, never its value."""

    root, env = repository
    process = start(root, env)
    try:
        await_hub(root, process)
        await_hub_stdout(process, "ROBOMATE_TOKEN_FILE=")
        credentials = {
            "bearer token": hub_token(root).read_text(encoding="utf-8").strip(),
            "operator token": registry_path(env)
            .with_name("operator-token")
            .read_text(encoding="utf-8")
            .strip(),
        }
        stop(root, env, process)
        # #652: the persistent file is part of the output the token must
        # never reach, alongside stdout and stderr.
        log_file = hub_state(root) / "logs" / "hub.log"
        assert log_file.is_file(), "`robomate up` did not write its log file"
        printed = _hub_stdout(process) + _hub_stderr(process) + _read_log_file(log_file)
        leaked = [name for name, value in credentials.items() if value in printed]
        assert not leaked, f"`robomate up` printed a {leaked} value"
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_up_log_level_debug_shows_the_sweeper_line(
    repository: tuple[Path, dict[str, str]],
) -> None:
    """#652: HUB_LOG_LEVEL=DEBUG reaches the sweeper's per-event line on stderr."""

    root, env = repository
    env = {
        **env,
        "HUB_LOG_LEVEL": "DEBUG",
        "HUB_SWEEP_INTERVAL_S": "0.1",
        "HUB_LOST_AFTER_S": "1",
    }
    process = start(root, env)
    try:
        info = await_hub(root, process)
        # Join an agent with no heartbeat behind it: within HUB_LOST_AFTER_S
        # the sweeper declares it lost and logs the queued event at DEBUG.
        token = hub_token(root).read_text(encoding="utf-8").strip()
        body = {
            "message": {
                "messageId": "m-1",
                "role": "user",
                "parts": [{"kind": "text", "text": "READY"}],
                "metadata": {
                    MetaKeys.STANDING_ROLE: "worker",
                    MetaKeys.AGENT: "bob",
                    MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
                    MetaKeys.OPERATION_ID: "op-1",
                    MetaKeys.WORKER_INSTANCE_ID: "bob-1",
                },
            }
        }
        request = urllib.request.Request(
            f"{info['url']}/a2a",
            data=json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": "message/send", "params": body}
            ).encode(),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=LIVENESS_S) as response:
            assert "result" in json.load(response)
        wait_until_sync(
            lambda: "Sweeper queued" in _hub_stderr(process),
            "`HUB_LOG_LEVEL=DEBUG` shows the sweeper's per-event line on stderr",
        )
    finally:
        stop(root, env, process)


def test_up_log_level_warning_hides_the_info_startup_lines(
    repository: tuple[Path, dict[str, str]],
) -> None:
    """#652: HUB_LOG_LEVEL=WARNING drops the INFO lines `up` would otherwise show."""

    root, env = repository
    env = {**env, "HUB_LOG_LEVEL": "WARNING"}
    process = start(root, env)
    try:
        await_hub(root, process)
        # The last flushed stdout line comes after the lifespan startup that
        # logs the INFO records, so by now they would exist if allowed.
        await_hub_stdout(process, "ROBOMATE_TOKEN_FILE=")
        stderr = _hub_stderr(process)
        assert "INFO:agent_hub.app:" not in stderr
        assert "SQLite database ready" not in stderr
        # The file is still created, but holds no INFO records either.
        log_file = hub_state(root) / "logs" / "hub.log"
        assert log_file.is_file()
        assert not any(
            "INFO:agent_hub.app:" in line for line in _read_log_file(log_file).splitlines()
        )
    finally:
        stop(root, env, process)


def test_mcp_does_not_reconfigure_protocol_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    with io.BytesIO() as buffer, io.TextIOWrapper(buffer, encoding="cp1252") as stdout:
        monkeypatch.setattr(sys, "stdout", stdout)
        monkeypatch.setattr(sys, "argv", ["robomate", "mcp"])

        def run(function: object, args: object, protocol_stdout: object) -> None:
            assert protocol_stdout is stdout
            assert stdout.encoding == "cp1252" and stdout.errors == "strict"

        monkeypatch.setattr(anyio, "run", run)
        cli.main()
        assert stdout.errors == "strict"
        assert buffer.getvalue() == b""


def test_mcp_allow_hub_selection_help_scopes_the_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#752: the flag belongs to one operator launch, not a user-level entry."""
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(sys, "argv", ["robomate", "mcp", "--help"])
    with pytest.raises(SystemExit) as exited:
        cli.main()
    assert exited.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "scope it to a single operator launch" in help_text
    assert "never the shared robomate entry or any other user-level entry" in help_text
    assert "worktree binding" in help_text
    assert "ROBOMATE_HUB_URL/ROBOMATE_TOKEN_FILE" in help_text
    assert "makes it unnecessary" in help_text
    assert "operator's MCP entry" not in help_text


def test_clean_help_names_recorded_temp_areas(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#914: wiping a hub's clean also removes the temp areas its runs recorded."""
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(sys, "argv", ["robomate", "clean", "--help"])
    with pytest.raises(SystemExit) as exited:
        cli.main()
    assert exited.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "per-agent temp areas" in help_text
    assert "recorded temp areas are still removed" in help_text


def _commit_and_add_worktrees(root: Path, *paths: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", "commit"]
        + ["--allow-empty", "-m", "start"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    for path in paths:
        subprocess.run(
            ["git", "worktree", "add", "-b", path.name, str(path)],
            cwd=root,
            check=True,
            capture_output=True,
        )


def _cli(cwd: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return _run_cli(
        [CLI, *args],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        timeout=CLI_COMMAND_TIMEOUT_S,
    )


def test_two_hubs_in_one_repository(
    repository: tuple[Path, dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#147 Tests 1, 2, 3 and 5: worktree hubs side by side, selected, never attached."""

    root, env = repository
    worktree_root = tmp_path / "repo.robomate"
    wt_a, wt_b = tmp_path / "wt-a", tmp_path / "wt-b"
    _commit_and_add_worktrees(root, wt_a, wt_b)
    hub_a, hub_b = start(wt_a, env), start(wt_b, env)
    try:
        a, b = await_hub(wt_a, hub_a), await_hub(wt_b, hub_b)
        assert (a["name"], b["name"]) == ("wt-a", "wt-b")
        assert a["port"] != b["port"] and a["hub_id"] != b["hub_id"]
        for checkout, info in ((wt_a, a), (wt_b, b)):
            assert (info["checkout"], info["repo_root"]) == (str(checkout), str(checkout))
            assert info["git_common_dir"] == str(root / ".git")
            assert (worktree_root / str(info["name"]) / "token" / "token").is_file()
            assert not (checkout / ".robomate").exists()
        assert not (root / ".robomate").exists()
        # #327 signature 3, #420: await_hub ensures live registration; also
        # check both prints and the registry URLs before `ls` probes /healthz.
        printed_a = await_hub_stdout(hub_a, "ROBOMATE_TOKEN_FILE=")
        printed_b = await_hub_stdout(hub_b, "ROBOMATE_TOKEN_FILE=")
        assert f"Hub wt-a running at {a['url']}" in printed_a
        assert f"Hub wt-b running at {b['url']}" in printed_b
        assert f"Hub state: {worktree_root / 'wt-a' / 'state'}" in printed_a
        # State outside the checkout survives `git worktree remove`: no warning.
        assert "`git worktree remove` deletes it" not in printed_a

        # #265: read-only ls/status run in-process against the live hubs;
        # up/down lifecycle and the rename refusal stay subprocess per #145.
        # #327 signature 3: under `-n auto` load a just-started hub can miss
        # one /healthz probe and read as stopped. Poll until both read live,
        # capturing the registry entry and health at the moment of listing.
        deadline = time.monotonic() + LIVENESS_S
        listing = None
        last_diagnostics = ""
        while True:
            listing = _inproc_cli(monkeypatch, capsys, root, env, "ls")
            assert listing.returncode == 0, listing.stderr
            lines = {
                name: next(
                    (x for x in listing.stdout.splitlines() if x.startswith(f"{name} ")),
                    None,
                )
                for name in ("wt-a", "wt-b")
            }
            if all(
                line is not None
                and "live" in line
                and str(info["url"]) in line
                and f"checkout {checkout}" in line
                for line, (checkout, info) in zip(
                    (lines["wt-a"], lines["wt-b"]), ((wt_a, a), (wt_b, b)), strict=True
                )
            ) and all(
                f"repository {root}" in line
                for line in (lines["wt-a"], lines["wt-b"])
                if line is not None
            ):
                break
            # Diagnostics for the #327 report: registry entry, pid liveness,
            # and the /healthz answer `ls` saw.
            from agent_hub_common.registry import check_healthz, process_alive

            try:
                entries = {
                    e.get("name"): e
                    for e in json.loads(
                        _inproc_cli(monkeypatch, capsys, root, env, "ls", "--json").stdout
                    )
                }
            except Exception as exc:  # noqa: BLE001 - diagnostics only
                entries = {"error": repr(exc)}
            health = {}
            for name, info in (("wt-a", a), ("wt-b", b)):
                entry = entries.get(name) if isinstance(entries, dict) else None
                url = str((entry or {}).get("url") or info.get("url") or "")
                pid_raw = (entry or {}).get("pid") or info.get("pid") or 0
                pid = int(str(pid_raw))
                health[name] = {
                    "registry_url": (entry or {}).get("url"),
                    "registry_pid": (entry or {}).get("pid"),
                    "pid_alive": process_alive(pid),
                    "health": check_healthz(url).hub_id if url else None,
                }
            last_diagnostics = f"entries={entries!r} health={health!r}"
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"ls did not show both hubs live\nlast listing:\n{listing.stdout}\n"
                    f"diagnostics: {last_diagnostics}"
                )
            time.sleep(0.2)

        # The main checkout owns no hub: both commands refuse and list both.
        for command in (["down"], ["status"]):
            refused = _inproc_cli(monkeypatch, capsys, root, env, *command)
            assert refused.returncode == 1
            assert "wt-a" in refused.stderr and "wt-b" in refused.stderr
        assert hub_a.poll() is None and hub_b.poll() is None
        selected = _inproc_cli(monkeypatch, capsys, root, env, "status", "--hub", "wt-b")
        assert selected.returncode == 0, selected.stderr
        assert f"Checkout: {wt_b}" in selected.stdout

        stop(wt_a, env, hub_a)
        running = _inproc_cli(monkeypatch, capsys, wt_b, env, "status")
        assert running.returncode == 0 and f"Hub: wt-b  {b['url']}" in running.stdout
        listing = _inproc_cli(monkeypatch, capsys, root, env, "ls", "--json")
        rows = {row["name"]: row for row in json.loads(listing.stdout)}
        assert (rows["wt-a"]["live"], rows["wt-b"]["live"]) == (False, True)
        assert rows["wt-a"]["state_dir"] == str(worktree_root / "wt-a" / "state")

        renamed = _cli(wt_a, env, "up", "--name", "other")
        assert renamed.returncode == 1 and "fixed once recorded" in renamed.stderr
        hub_a = start(wt_a, env)
        again = await_hub(wt_a, hub_a)
        assert (again["hub_id"], again["name"], again["port"]) == (a["hub_id"], "wt-a", a["port"])
    finally:
        for checkout, process in ((wt_a, hub_a), (wt_b, hub_b)):
            if process.poll() is None:
                stop(checkout, env, process)


def test_hub_names_are_validated_and_unique_per_repository(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    root, env = repository
    first, second = tmp_path / "a" / "feature", tmp_path / "b" / "feature"
    _commit_and_add_worktrees(root, first)
    subprocess.run(
        ["git", "worktree", "add", "-b", "feature-b", str(second)],
        cwd=root,
        check=True,
        capture_output=True,
    )
    invalid = _cli(second, env, "up", "--name", "Feature.B")
    assert invalid.returncode == 1 and "invalid hub name" in invalid.stderr
    process = start(first, env)
    try:
        await_hub(first, process)
        taken = _cli(second, env, "up")
        assert taken.returncode == 1
        assert "'feature' is taken" in taken.stderr and "--name" in taken.stderr
        assert read_hub(second) is None
    finally:
        stop(first, env, process)
    # Stopped, the hub keeps its name.
    assert _cli(second, env, "up").returncode == 1
    named = start(second, env, "--name", "feature-b")
    try:
        assert await_hub(second, named)["name"] == "feature-b"
    finally:
        stop(second, env, named)


def test_bare_repository_hub_runs_in_a_linked_worktree(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """#147 Test 4, on an unmodified `git clone --bare`: it has no origin/HEAD."""

    root, env = repository
    _commit_and_add_worktrees(root)
    bare = tmp_path / "r" / ".bare"
    subprocess.run(
        ["git", "clone", "--bare", str(root), str(bare)], check=True, capture_output=True
    )
    main, feature = tmp_path / "r" / "main", tmp_path / "r" / "feature"
    for args in (
        ["worktree", "add", str(main), "main"],
        ["worktree", "add", "-b", "feature", str(feature)],
    ):
        subprocess.run(["git", *args], cwd=bare, check=True, capture_output=True)
    refused = _cli(bare, env, "up", "--forge", "github")
    assert refused.returncode == 1 and "bare repository" in refused.stderr
    # The worktree on another branch still records the repository's default branch.
    processes = {
        main: start(main, env, "--forge", "github"),
        feature: start(feature, env, "--forge", "github"),
    }
    try:
        for checkout, process in processes.items():
            info = await_hub(checkout, process)
            assert (info["name"], info["git_common_dir"]) == (checkout.name, str(bare))
            assert info["default_branch"] == "main"
        # #327, #420: await_hub ensures live registration; also wait for both
        # "running" prints. Concurrent first `up`s share one worktree root
        # whose record is published atomically.
        for _checkout, process in processes.items():
            await_hub_stdout(process, "ROBOMATE_TOKEN_FILE=")
        # New hubs keep their state outside every checkout: nothing to exclude.
        assert not (bare / "info" / "exclude").exists() or "/.robomate/" not in (
            bare / "info" / "exclude"
        ).read_text(encoding="utf-8")
    finally:
        for checkout, process in processes.items():
            if process.poll() is None:
                stop(checkout, env, process)


def test_legacy_hub_keeps_its_state_and_gets_a_name(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#147 Test 6: hub.json and a registry entry as written before checkout scope."""

    root, env = repository
    port = reserve_port_block(1)
    legacy = {
        "repo_root": str(root),
        "origin": "git@github.com:example/repo.git",
        "forge": "github",
        "default_branch": "main",
        "url": f"http://127.0.0.1:{port}",
        "port": port,
        "pid": None,
        "started_at": None,
        "robomate_version": "0.1.0",
        "hub_id": "legacy-id",
    }
    write_hub_json(legacy_state_dir(root), legacy)
    (root / ".robomate" / "token").write_text("legacy-token\n")
    (root / ".robomate" / "token").chmod(0o600)
    register({k: legacy[k] for k in ("repo_root", "url", "hub_id")} | {"pid": 999999}, env)
    # #265: stopped-hub status is read-only; run it in-process.
    status = _inproc_cli(monkeypatch, capsys, root, env, "status", "--json")
    assert status.returncode == 1 and json.loads(status.stdout)["repo_root"] == str(root)
    process = start(root, env)
    try:
        info = await_hub(root, process)
        assert (info["hub_id"], info["port"], info["name"]) == ("legacy-id", port, "repo")
        assert (root / ".robomate" / "token").read_text() == "legacy-token\n"
        expected = [("legacy-id", "repo")]
        entries = await_registry(
            env, lambda found: [(e["hub_id"], e.get("name")) for e in found] == expected
        )
        assert [(e["hub_id"], e["name"]) for e in entries] == expected
    finally:
        stop(root, env, process)


def _shutdown_with_bearer_only(url: str, token: str) -> dict[str, Any]:
    request = urllib.request.Request(
        f"{url}/rpc",
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "hub.shutdown"}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=LIVENESS_S) as response:
        body: dict[str, Any] = json.load(response)
    return body


def test_up_creates_the_operator_token_beside_the_registry(
    repository: tuple[Path, dict[str, str]],
) -> None:
    """#128: agents hold the bearer token; only the operator holds this one."""

    root, env = repository
    operator_file = registry_path(env).with_name("operator-token")
    process = start(root, env)
    try:
        info = await_hub(root, process)
        operator_token = operator_file.read_text(encoding="utf-8").strip()
        assert len(operator_token) >= 32
        if sys.platform != "win32":
            assert operator_file.stat().st_mode & 0o777 == 0o600
        bearer = hub_token(root).read_text(encoding="utf-8").strip()
        refused = _shutdown_with_bearer_only(str(info["url"]), bearer)
        assert refused["error"]["code"] == -32005
        assert process.poll() is None
        stop(root, env, process)
        # Once stopped: on Windows a running hub holds up.lock unreadable.
        for place in (root, hub_state(root).parent.parent):
            for path in place.rglob("*"):
                if path.is_file() and ".git" not in path.parts:
                    assert operator_token not in path.read_text(errors="replace"), path
        assert process.poll() is not None
        printed = _hub_stdout(process) + _hub_stderr(process)
        assert operator_token not in printed and str(operator_file) not in printed
        assert "operator-token" not in printed
        # A restart reuses the credential rather than minting a new one.
        restarted = start(root, env)
        try:
            await_hub(root, restarted)
            assert operator_file.read_text(encoding="utf-8").strip() == operator_token
        finally:
            stop(root, env, restarted)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_operator_token_file_override_is_honoured_but_never_in_the_repository(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    root, env = repository
    elsewhere = tmp_path / "elsewhere" / "operator-token"
    moved = {**env, "ROBOMATE_OPERATOR_TOKEN_FILE": str(elsewhere)}
    process = start(root, moved)
    try:
        await_hub(root, process)
        assert elsewhere.exists()
        assert not registry_path(env).with_name("operator-token").exists()
        stop(root, moved, process)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)

    for inside in (
        hub_state(root) / "operator-token",
        hub_token(root).parent / "operator-token",
        hub_state(root).parent / "operator-token",
        root / "operator-token",
    ):
        result = _run_cli(
            [CLI, "up"],
            cwd=root,
            env={**env, "ROBOMATE_OPERATOR_TOKEN_FILE": str(inside)},
            text=True,
            capture_output=True,
            timeout=CLI_COMMAND_TIMEOUT_S,
        )
        assert result.returncode == 1
        assert "must not be inside the repository" in result.stderr
        assert not inside.exists()


def test_isolated_smoke_hub_leaves_the_machine_state_untouched(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """A worker's smoke run under the guide's limits writes nothing outside them (#145)."""

    _, machine = repository
    # The worker's MCP environment names the run's hub.
    machine = {
        **machine,
        "ROBOMATE_HUB_URL": "http://127.0.0.1:9",
        "ROBOMATE_TOKEN": "run-hub-token",
        "ROBOMATE_TOKEN_FILE": str(tmp_path / "run-hub-token"),
    }
    smoke = tmp_path / "smoke"
    root = smoke / "repo"
    init_checkout(root)
    env = {
        key: value
        for key, value in machine.items()
        if key not in {"ROBOMATE_HUB_URL", "ROBOMATE_TOKEN", "ROBOMATE_TOKEN_FILE"}
    }
    env.update(
        {
            "HUB_STATE_DIR": str(smoke),
            "ROBOMATE_OPERATOR_TOKEN_FILE": str(smoke / "operator-token"),
            "XDG_STATE_HOME": str(smoke / "state"),
            "LOCALAPPDATA": str(smoke / "state"),
        }
    )
    process = start(root, env)
    try:
        info = await_hub(root, process)
        registry = registry_path(env)
        assert registry.is_relative_to(smoke)
        expected = [info["hub_id"]]
        entries = await_registry(env, lambda found: [e["hub_id"] for e in found] == expected)
        assert [entry["hub_id"] for entry in entries] == expected
        assert (smoke / "operator-token").exists()
        stop(root, env, process)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)

    assert not registry_path(machine).parent.exists()
    assert not (tmp_path / "run-hub-token").exists()
    # Only the fixture's unused checkout lies outside the smoke directory.
    assert {path.name for path in tmp_path.iterdir()} == {"repo", "smoke"}


def test_recorded_busy_port_is_refused(repository: tuple[Path, dict[str, str]]) -> None:
    root, env = repository
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        write_hub_json(legacy_state_dir(root), {"port": port, "hub_id": "old"})
        result = _run_cli(
            [CLI, "up"],
            cwd=root,
            env=env,
            text=True,
            capture_output=True,
            timeout=CLI_COMMAND_TIMEOUT_S,
        )
    assert result.returncode == 1
    assert str(port) in result.stderr and "--port" in result.stderr


def test_recorded_busy_port_with_unsafe_operator_token_file_prefers_token_diagnostic(
    repository: tuple[Path, dict[str, str]],
) -> None:
    """#192: an unsafe token path wins over an occupied saved or requested port."""

    root, env = repository
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        write_hub_json(legacy_state_dir(root), {"port": port, "hub_id": "old"})
        # A valid token location still reports the occupied port.
        busy_saved = _run_cli(
            [CLI, "up"],
            cwd=root,
            env=env,
            text=True,
            capture_output=True,
            timeout=CLI_COMMAND_TIMEOUT_S,
        )
        assert busy_saved.returncode == 1
        assert str(port) in busy_saved.stderr and "--port" in busy_saved.stderr
        busy_explicit = _run_cli(
            [CLI, "up", "--port", str(port)],
            cwd=root,
            env=env,
            text=True,
            capture_output=True,
            timeout=CLI_COMMAND_TIMEOUT_S,
        )
        assert busy_explicit.returncode == 1
        assert str(port) in busy_explicit.stderr and "--port" in busy_explicit.stderr
        # An unsafe path inside the repository or its hub state is refused with
        # the token-path diagnostic even though the saved port is occupied, and
        # no operator credential is created there.
        for inside in (root / "operator-token", legacy_state_dir(root) / "operator-token"):
            result = _run_cli(
                [CLI, "up"],
                cwd=root,
                env={**env, "ROBOMATE_OPERATOR_TOKEN_FILE": str(inside)},
                text=True,
                capture_output=True,
                timeout=CLI_COMMAND_TIMEOUT_S,
            )
            assert result.returncode == 1
            assert "must not be inside the repository" in result.stderr
            assert not inside.exists()
            assert str(inside) not in result.stdout + result.stderr
        # The same holds for an explicitly requested occupied port.
        explicit_unsafe = _run_cli(
            [CLI, "up", "--port", str(port)],
            cwd=root,
            env={**env, "ROBOMATE_OPERATOR_TOKEN_FILE": str(root / "operator-token")},
            text=True,
            capture_output=True,
            timeout=CLI_COMMAND_TIMEOUT_S,
        )
        assert explicit_unsafe.returncode == 1
        assert "must not be inside the repository" in explicit_unsafe.stderr
        assert not (root / "operator-token").exists()
        assert str(root / "operator-token") not in explicit_unsafe.stdout + explicit_unsafe.stderr


def test_stale_hub_metadata_is_reused(repository: tuple[Path, dict[str, str]]) -> None:
    root, env = repository
    port = reserve_port_block(1)
    write_hub_json(legacy_state_dir(root), {"port": port, "hub_id": "persistent-id", "pid": 999999})
    process = start(root, env)
    try:
        info = await_hub(root, process)
        assert (info["port"], info["hub_id"]) == (port, "persistent-id")
    finally:
        stop(root, env, process)


def test_first_free_port_is_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    attempted = []

    class FakeSocket:
        def setsockopt(self, *_args: object) -> None:
            pass

        def bind(self, address: tuple[str, int]) -> None:
            attempted.append(address[1])
            if address[1] == 8420:
                raise OSError(errno.EADDRINUSE, "occupied")

        def listen(self) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr("robomate.cli.socket.socket", lambda *_args: FakeSocket())
    monkeypatch.delenv("ROBOMATE_BASE_PORT", raising=False)
    _, port = _bind("127.0.0.1", None)
    assert (attempted, port) == ([8420, 8421], 8421)


def test_first_free_base_port_env_sets_scan_base(monkeypatch: pytest.MonkeyPatch) -> None:
    """#198: ROBOMATE_BASE_PORT moves the first-free scan; default stays 8420."""

    monkeypatch.delenv("ROBOMATE_BASE_PORT", raising=False)
    assert cli._first_free_base() == 8420
    monkeypatch.setenv("ROBOMATE_BASE_PORT", "35000")
    assert cli._first_free_base() == 35000
    monkeypatch.setenv("ROBOMATE_BASE_PORT", "not-a-port")
    with pytest.raises(RuntimeError, match="ROBOMATE_BASE_PORT must be an integer"):
        cli._first_free_base()
    monkeypatch.setenv("ROBOMATE_BASE_PORT", "0")
    with pytest.raises(RuntimeError, match="ROBOMATE_BASE_PORT must be between"):
        cli._first_free_base()


def test_first_free_port_scan_starts_at_base(monkeypatch: pytest.MonkeyPatch) -> None:
    attempted: list[int] = []

    class FakeSocket:
        def setsockopt(self, *_args: object) -> None:
            pass

        def bind(self, address: tuple[str, int]) -> None:
            attempted.append(address[1])

        def listen(self) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr("robomate.cli.socket.socket", lambda *_args: FakeSocket())
    monkeypatch.setenv("ROBOMATE_BASE_PORT", "35000")
    _, port = _bind("127.0.0.1", None)
    assert (attempted, port) == ([35000], 35000)


class _ScriptedSocket:
    """A socket whose bind outcome per port comes from `fail`, recording each port."""

    def __init__(
        self, attempted: list[int], fail: Callable[[int], OSError | None] = lambda _: None
    ) -> None:
        self.attempted, self.fail = attempted, fail

    def setsockopt(self, *_args: object) -> None:
        pass

    def bind(self, address: tuple[str, int]) -> None:
        self.attempted.append(address[1])
        if (error := self.fail(address[1])) is not None:
            raise error

    def listen(self) -> None:
        pass

    def close(self) -> None:
        pass


def _forbidden() -> OSError:
    """What Windows raises for WinError 10013; POSIX ignores the winerror slot."""

    return PermissionError(errno.EACCES, "forbidden", None, 10013)


def test_bind_first_free_scan_skips_forbidden_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    """#229: the unpinned scan moves past 10013/EACCES as it does past a port in use."""

    attempted: list[int] = []
    errors = {35000: _forbidden(), 35001: OSError(errno.EADDRINUSE, "occupied")}
    monkeypatch.setattr(
        "robomate.cli.socket.socket", lambda *_args: _ScriptedSocket(attempted, errors.get)
    )
    monkeypatch.setenv("ROBOMATE_BASE_PORT", "35000")
    _, port = _bind("127.0.0.1", None)
    assert (attempted, port) == ([35000, 35001, 35002], 35002)


def test_bind_pinned_or_saved_port_still_fails_on_forbidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#229: a pinned or saved port is never moved, so 10013 fails as before."""

    attempted: list[int] = []
    monkeypatch.setattr(
        "robomate.cli.socket.socket",
        lambda *_args: _ScriptedSocket(attempted, lambda _: _forbidden()),
    )
    with pytest.raises(RuntimeError, match=r"^port 35000 is unavailable; choose --port: "):
        _bind("127.0.0.1", 35000)
    assert attempted == [35000]


def test_bind_first_free_scan_stops_on_other_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    attempted: list[int] = []
    monkeypatch.setattr(
        "robomate.cli.socket.socket",
        lambda *_args: _ScriptedSocket(
            attempted, lambda _: OSError(errno.EADDRNOTAVAIL, "no such address")
        ),
    )
    monkeypatch.setenv("ROBOMATE_BASE_PORT", "35000")
    with pytest.raises(RuntimeError, match="port 35000 is unavailable; choose --port"):
        _bind("127.0.0.1", None)
    assert attempted == [35000]


NETSH_DYNAMIC_PORTS = {
    "en": "\nProtocol tcp Dynamic Port Range\n---------------------------------\n"
    "Start Port      : {start}\nNumber of Ports : {count}\n\n",
    "de": "\nProtokoll tcp Dynamischer Portbereich\n---------------------------------\n"
    "Startport       : {start}\nAnzahl Ports    : {count}\n\n",
}


@pytest.mark.parametrize("language", sorted(NETSH_DYNAMIC_PORTS))
@pytest.mark.parametrize(
    ("start", "count", "expected"),
    [(49152, 16384, (49152, 65535)), (1024, 64511, (1024, 65534)), (1024, 64512, (1024, 65535))],
)
def test_base_port_block_parses_windows_dynamic_range(
    monkeypatch: pytest.MonkeyPatch,
    language: str,
    start: int,
    count: int,
    expected: tuple[int, int],
) -> None:
    output = NETSH_DYNAMIC_PORTS[language].format(start=start, count=count)
    monkeypatch.setattr(
        "subprocess.run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 0, stdout=output),
    )
    assert conftest.ephemeral_port_range("win32") == expected


def _unreadable() -> tuple[int, int] | None:
    raise OSError("unreadable")


@pytest.mark.parametrize(
    ("platform", "reader", "ephemeral", "outside"),
    [
        ("linux", lambda: (32768, 60999), (32768, 60999), True),
        ("linux", _unreadable, (32768, 60999), True),
        ("linux", lambda: None, (32768, 60999), True),
        ("win32", lambda: (49152, 65535), (49152, 65535), True),
        ("win32", lambda: (1024, 65535), (1024, 65535), False),
        ("win32", lambda: (1024, 65534), (1024, 65534), False),
        ("win32", _unreadable, (49152, 65535), True),
        ("win32", lambda: (70000, 80000), (49152, 65535), True),
        ("darwin", lambda: (49152, 65535), (49152, 65535), True),
        ("darwin", _unreadable, (49152, 65535), True),
    ],
)
def test_base_port_block_avoids_host_ephemeral_range(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    reader: Callable[[], tuple[int, int] | None],
    ephemeral: tuple[int, int],
    outside: bool,
) -> None:
    """#217/#229: blocks clear the host's range when any fit, and never reach 842x."""

    monkeypatch.setitem(conftest.EPHEMERAL_RANGE_READERS, platform, reader)
    assert conftest.ephemeral_port_range(platform) == ephemeral
    low, high = ephemeral
    bases = conftest.port_block_bases(16, ephemeral)
    assert bases and min(bases) >= conftest.LOWEST_TEST_PORT > 8499
    assert max(bases) + 15 <= 65535
    assert all(base + 15 < low or base > high for base in bases) is outside

    attempted: list[int] = []
    monkeypatch.setattr("socket.socket", lambda *_args: _ScriptedSocket(attempted))
    base = conftest.reserve_port_block(16, platform=platform)
    assert base in bases and attempted == list(range(base, base + 16))


@pytest.mark.parametrize("count", [1, 8, 16])
def test_base_port_block_falls_back_when_little_lies_outside(count: int) -> None:
    """A range ending at 65534 leaves base 65535 outside; one base is no room to draw from.

    Two concurrent suites each pinning one port both drew 65535 there.
    """

    bases = conftest.port_block_bases(count, (1024, 65534))
    assert bases == list(range(conftest.LOWEST_TEST_PORT, 65536 - count + 1))


def test_base_port_block_never_relies_on_bind_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """#217: a host whose bind(0) only answers low ports still gets a block."""

    class LowEphemeralSocket(_ScriptedSocket):
        def getsockname(self) -> tuple[str, int]:
            return ("127.0.0.1", 8446)

    monkeypatch.setitem(conftest.EPHEMERAL_RANGE_READERS, "win32", lambda: (1024, 65534))
    attempted: list[int] = []
    monkeypatch.setattr("socket.socket", lambda *_args: LowEphemeralSocket(attempted))
    base = conftest.reserve_port_block(8, platform="win32")
    assert base >= conftest.LOWEST_TEST_PORT
    assert attempted == list(range(base, base + 8))


class _Draws:
    """Stands in for random.SystemRandom: hands out the given bases in order."""

    def __init__(self, bases: list[int]) -> None:
        self.bases = iter(bases)

    def choice(self, options: list[int]) -> int:
        base = next(self.bases)
        assert base in options
        return base


def test_base_port_block_retries_in_use_and_forbidden_ports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(conftest.EPHEMERAL_RANGE_READERS, "linux", lambda: (32768, 60999))
    monkeypatch.setattr("random.SystemRandom", lambda: _Draws([20000, 21000, 22000]))
    errors = {20003: OSError(errno.EADDRINUSE, "occupied"), 21005: _forbidden()}
    attempted: list[int] = []
    monkeypatch.setattr("socket.socket", lambda *_args: _ScriptedSocket(attempted, errors.get))
    assert conftest.reserve_port_block(8, platform="linux") == 22000
    assert attempted == [*range(20000, 20004), *range(21000, 21006), *range(22000, 22008)]


def test_base_port_block_fails_clearly_only_after_its_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(conftest.EPHEMERAL_RANGE_READERS, "linux", lambda: (32768, 60999))
    attempted: list[int] = []
    monkeypatch.setattr(
        "socket.socket",
        lambda *_args: _ScriptedSocket(attempted, lambda _: _forbidden()),
    )
    with pytest.raises(
        RuntimeError, match=r"^no 8 consecutive free loopback ports after 5 random blocks in "
    ):
        conftest.reserve_port_block(8, platform="linux", attempts=5)
    assert len(attempted) == 5


def test_concurrent_up_only_starts_one_hub(repository: tuple[Path, dict[str, str]]) -> None:
    root, env = repository
    processes = [start(root, env), start(root, env)]
    try:
        started = time.monotonic()
        while (elapsed := time.monotonic() - started) < LIVENESS_S:
            states = [process.poll() is None for process in processes]
            if sum(states) == 1 and read_hub(root):
                break
            time.sleep(0.05)
        else:
            diagnostics = "\n".join(
                _startup_diagnostics(root, process, elapsed) for process in processes
            )
            raise AssertionError(f"expected exactly one live hub\n{diagnostics}")
        winner = next(process for process in processes if process.poll() is None)
        loser = next(process for process in processes if process.poll() is not None)
        winner_info = await_hub(root, winner)
        if sys.platform != "win32":
            assert winner_info["pid"] == winner.pid
        else:
            winner_pid = winner_info.get("pid")
            assert isinstance(winner_pid, int) and process_alive(winner_pid)
        assert "already" in _hub_stderr(loser)
        stop(root, env, winner)
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_down_reports_auth_failure(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, env = repository
    process = start(root, env)
    try:
        info = await_hub(root, process)
        wrong = {**env, "ROBOMATE_HUB_URL": str(info["url"]), "ROBOMATE_TOKEN": "wrong"}
        # #265: auth-failure reporting is read-only; run it in-process.
        response = _inproc_cli(monkeypatch, capsys, root, wrong, "down")
        assert response.returncode == 1
        assert "HTTP 401" in response.stderr
        assert "unreachable" not in response.stderr
        stop(root, env, process)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_down_refuses_the_pinned_hub_when_the_checkout_is_bound_to_another(
    repository: tuple[Path, dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#541: a smoke `down` must stop the smoke checkout's hub, never the pin's."""

    root, env = repository
    wt_a, wt_b = tmp_path / "wt-a", tmp_path / "wt-b"
    _commit_and_add_worktrees(root, wt_a, wt_b)
    hub_a, hub_b = start(wt_a, env), start(wt_b, env)
    try:
        a, b = await_hub(wt_a, hub_a), await_hub(wt_b, hub_b)
        pinned = {**env, "ROBOMATE_HUB_ID": str(a["hub_id"])}
        refused = _inproc_cli(monkeypatch, capsys, wt_b, pinned, "down")
        assert refused.returncode == 1
        assert f"hub wt-a ({a['hub_id']})" in refused.stderr
        assert f"hub wt-b ({b['hub_id']})" in refused.stderr
        assert "--hub <name | hub_id | checkout path>" in refused.stderr
        assert hub_a.poll() is None and hub_b.poll() is None
        # Naming the checkout's hub explicitly is the way out, and it works.
        stopped = _inproc_cli(monkeypatch, capsys, wt_b, pinned, "down", "--hub", "wt-b")
        assert stopped.returncode == 0, stopped.stderr
        assert hub_b.wait(timeout=PROCESS_EXIT_TIMEOUT_S) == 0
        assert hub_a.poll() is None
    finally:
        for checkout, process in ((wt_a, hub_a), (wt_b, hub_b)):
            if process.poll() is None:
                stop(checkout, env, process)


def test_down_tells_a_slow_hub_from_an_unreachable_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#207: a shutdown RPC that times out is not reported as an unreachable hub."""

    monkeypatch.setattr(cli, "read_token_file", lambda _path, _label: "operator-token")
    with socket.create_server(("127.0.0.1", 0)) as silent:
        url = f"http://127.0.0.1:{silent.getsockname()[1]}"
    monkeypatch.setattr(cli, "_connect", lambda _selector: (HubEndpoint(url, "t"), None))
    # Nothing listens there now. Windows takes about 2 s to report a refused
    # connection, so this runs with the real timeout.
    with pytest.raises(RuntimeError, match="is not running$"):
        cli._down(None)
    monkeypatch.setattr(cli, "_RPC_TIMEOUT_S", 0.2)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        # Accepts (into the backlog) but never answers, like a hub too busy to
        # reply. The patched _connect reads `url` at call time.
        url = f"http://127.0.0.1:{silent.getsockname()[1]}"
        with pytest.raises(RuntimeError, match=r"did not answer shutdown within 0\.2 s$"):
            cli._down(None)


def test_status_from_nested_directory_and_worktree(
    repository: tuple[Path, dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, env = repository
    nested = root / "nested"
    nested.mkdir()
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "start",
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )
    worktree = tmp_path / "linked"
    subprocess.run(
        ["git", "worktree", "add", "-b", "linked", str(worktree)],
        cwd=root,
        check=True,
        capture_output=True,
    )
    process = start(root, env)
    try:
        info = await_hub(root, process)
        # The linked worktree owns no hub, so it reaches the main checkout's
        # hub only when selected (#147).
        # #265: all status reads are read-only; run them in-process.
        refused = _inproc_cli(monkeypatch, capsys, worktree, env, "status")
        assert refused.returncode == 1
        assert f"no hub is recorded for checkout {worktree}" in refused.stderr
        assert "--hub" in refused.stderr and str(info["url"]) in refused.stderr
        for cwd, selector in (
            (nested, []),
            (worktree, ["--hub", "repo"]),
            (tmp_path, ["--hub", str(root)]),
        ):
            result = _inproc_cli(monkeypatch, capsys, cwd, env, "status", *selector)
            assert result.returncode == 0, result.stderr
            assert "Hub: repo  " in result.stdout and str(info["url"]) in result.stdout
            assert f"Checkout: {root}" in result.stdout
            assert f"Repository: {root}" in result.stdout
            assert f"State: {hub_state(root)}" in result.stdout
            # #652: status names the hub's persistent log file.
            assert f"Log: {hub_state(root) / 'logs' / 'hub.log'}" in result.stdout
            assert "Workflow: none" in result.stdout
            result = _inproc_cli(monkeypatch, capsys, cwd, env, "status", "--json", *selector)
            status = json.loads(result.stdout)
            assert (status["repo_root"], status["checkout"]) == (str(root), str(root))
            assert (status["name"], status["git_common_dir"]) == ("repo", str(root / ".git"))
            # Operator tools take the state location from here (spec §4).
            assert status["state_dir"] == str(hub_state(root))
            assert status["token_file"] == str(hub_token(root))
        stop(root, env, process)
        stopped = _inproc_cli(monkeypatch, capsys, nested, env, "status")
        assert stopped.returncode != 0
        assert f"Hub repo ({root}): not running" in stopped.stdout
        assert str(info["url"]) in stopped.stdout
        assert str(info["port"]) in stopped.stdout
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_status_renders_seeded_workflow_and_agents(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, env = repository
    directory = root / ".robomate"
    directory.mkdir()
    database_path = directory / "hub.db"
    initialize_database(database_path)
    hub_store = HubStore(database_path)
    hub_store.start_workflow("\n\nBuild issue #43\nmore detail")
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    task = hub_store.assign_task("bob", "implementer", "Build", "secret instructions")
    hub_store.open_question(task.id, "bob", "secret question", "q1")
    hub_store.register_worker("dave", AgentProfile())
    hub_store.release_agent("dave")
    process = start(root, env)
    try:
        info = await_hub(root, process)
        token = (directory / "token").read_text().strip()
        request = urllib.request.Request(
            f"{info['url']}/rpc",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "hub.heartbeat"}).encode(),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "X-Robomate-Actor": "alice",
                "X-Robomate-Session": "5f0c6f0e-8f3c-4d57-9d0a-0b8b1c1e2f3a",
            },
        )
        with urllib.request.urlopen(request, timeout=LIVENESS_S) as response:
            assert json.load(response)["result"] == {"ok": True}
        # #265: seeded-workflow rendering is read-only; run it in-process.
        result = _inproc_cli(monkeypatch, capsys, root, env, "status")
        assert result.returncode == 0, result.stderr
        assert "Workflow: active — Build issue #43" in result.stdout
        # A heartbeat alone is bridge liveness, never activity (#95).
        assert (
            "Orchestrator: alice  idle  no hub call seen  (bridge connected, 1 open task)\n"
            "  session 5f0c6f0e-8f3c-4d57-9d0a-0b8b1c1e2f3a\n"
        ) in result.stdout, result.stdout
        assert "last seen" not in result.stdout
        # #785: the seeded rows predate this hub process, so none is plainly alive.
        assert f"bob: codex / gpt-6-sol  not heard from since restart  task {task.id}" in (
            result.stdout
        )
        assert "1 not heard from since restart" in result.stdout
        assert "dave: unknown / unknown  released" in result.stdout
        assert f"{task.id}: implementer  bob  input-required" in result.stdout
        assert "Pending questions: 1" in result.stdout
        assert "secret instructions" not in result.stdout
        assert "secret question" not in result.stdout
    finally:
        stop(root, env, process)


def test_status_shows_run_id_and_queue_length(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """M2 Step 3: `robomate status` shows the run ID and queue length."""

    root, env = repository
    directory = root / ".robomate"
    directory.mkdir()
    database_path = directory / "hub.db"
    initialize_database(database_path)
    hub_store = HubStore(database_path)
    hub_store.start_workflow("First run")
    first_run_id = hub_store.get_state()["workflow"]["run_id"]
    hub_store.start_workflow("Second run")
    process = start(root, env)
    try:
        await_hub(root, process)
        # #265: run-ID/queue rendering is read-only; run it in-process.
        result = _inproc_cli(monkeypatch, capsys, root, env, "status")
        assert result.returncode == 0, result.stderr
        assert f"Run ID: {first_run_id}" in result.stdout
        assert "Queue length: 1" in result.stdout
        # #660: the next run does not inherit this workflow's supervision.
        assert "next run: supervision is per workflow" in result.stdout
        as_json = _inproc_cli(monkeypatch, capsys, root, env, "status", "--json")
        assert as_json.returncode == 0, as_json.stderr
        payload = json.loads(as_json.stdout)
        assert payload["run_id"] == first_run_id
        assert payload["queue_length"] == 1
    finally:
        stop(root, env, process)


def _rpc_as_alice(url: str, token: str, method: str, **params: Any) -> dict[str, Any]:
    request = urllib.request.Request(
        f"{url}/rpc",
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-Robomate-Actor": "alice",
            "X-Robomate-Session": "5f0c6f0e-8f3c-4d57-9d0a-0b8b1c1e2f3a",
        },
    )
    with urllib.request.urlopen(request, timeout=LIVENESS_S) as response:
        body: dict[str, Any] = json.load(response)
    return body


def test_status_after_a_restart_shows_alice_finished_with_her_persisted_last_call(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#95: a done run's idle Alice reads finished, not freshly seen, across a restart."""

    root, env = repository
    directory = root / ".robomate"
    directory.mkdir()
    database_path = directory / "hub.db"
    initialize_database(database_path)
    # The previous hub process: Alice's close-out was her last call.
    previous = HubStore(database_path)
    previous.start_workflow("Build issue #95")
    previous.note_orchestrator_session("alice", "5f0c6f0e-8f3c-4d57-9d0a-0b8b1c1e2f3a")
    with previous.orchestrator_call(
        "5f0c6f0e-8f3c-4d57-9d0a-0b8b1c1e2f3a", "set_workflow_status", 75
    ):
        finish_run(
            previous,
            "Merged",
            actor="alice",
            session="5f0c6f0e-8f3c-4d57-9d0a-0b8b1c1e2f3a",
        )
    process = start(root, env)
    try:
        info = await_hub(root, process)
        token = (directory / "token").read_text().strip()

        def status_text() -> str:
            # #265: restart rendering is read-only; run it in-process.
            result = _inproc_cli(monkeypatch, capsys, root, env, "status")
            assert result.returncode == 0, result.stderr
            return result.stdout

        out = status_text()
        assert re.search(
            r"Orchestrator: alice  finished  last call \d+s ago"
            r" \(set_workflow_status, before hub restart\)"
            r"  \(bridge not seen by this hub, workflow done\)\n"
            r"  session none seen by this hub process\n",
            out,
        ), out
        # Her bridge still heartbeats: connected, still finished.
        assert _rpc_as_alice(str(info["url"]), token, "hub.heartbeat")["result"] == {"ok": True}
        out = status_text()
        assert re.search(
            r"Orchestrator: alice  finished  last call \d+s ago"
            r" \(set_workflow_status, before hub restart\)"
            r"  \(bridge connected, workflow done\)\n"
            r"  session 5f0c6f0e-8f3c-4d57-9d0a-0b8b1c1e2f3a\n",
            out,
        ), out
        assert "last seen" not in out and "STALLED" not in out
        status = json.loads(_inproc_cli(monkeypatch, capsys, root, env, "status", "--json").stdout)
        # Additive: the legacy session block is still there.
        assert status["orchestrator"]["last_seen"]
        alice = status["orchestrator_activity"]
        assert (alice["state"], alice["bridge"], alice["last_call_restored"]) == (
            "finished",
            "connected",
            True,
        )
    finally:
        stop(root, env, process)


def _activity(**fields: Any) -> dict[str, Any]:
    return {
        "state": "active",
        "holding": None,
        "hold_age_s": None,
        "last_call": "get_state",
        "last_call_age_s": 5.0,
        "last_call_actor": "alice",
        "last_call_restored": False,
        "bridge": "connected",
        "bridge_age_s": 5.0,
        "actor": "alice",
    } | fields


def _with_alice(activity: dict[str, Any] | None, **status: Any) -> dict[str, Any]:
    return {
        "orchestrator": {"name": "alice", "session": "s-1", "last_seen": "2026-10-08T12:00:00Z"},
        "orchestrator_activity": activity,
        "workflow": {"status": "active"},
        "tasks": [],
    } | status


@pytest.mark.parametrize(
    ("status", "line"),
    [
        (
            _with_alice(_activity()),
            "Orchestrator: alice  active  last call 5s ago (get_state)  (bridge connected)",
        ),
        (
            _with_alice(_activity(state="holding", holding="wait_for_event", hold_age_s=40.0)),
            "Orchestrator: alice  waiting in wait_for_event 40s"
            "  last call 5s ago (get_state)  (bridge connected)",
        ),
        (
            _with_alice(
                _activity(state="idle", last_call="assign_task", last_call_age_s=1320.0),
                tasks=[{"id": "t1"}, {"id": "t2"}],
            ),
            "Orchestrator: alice  idle  last call 22m 0s ago (assign_task)"
            "  (bridge connected, 2 open tasks)",
        ),
        (
            _with_alice(
                _activity(
                    state="finished", last_call="set_workflow_status", last_call_age_s=1320.0
                ),
                workflow={"status": "done"},
            ),
            "Orchestrator: alice  finished  last call 22m 0s ago (set_workflow_status)"
            "  (bridge connected, workflow done)",
        ),
        (
            _with_alice(
                _activity(state="idle", bridge="disconnected", bridge_age_s=600.0),
                workflow={"status": "escalated"},
            ),
            "Orchestrator: alice  idle  last call 5s ago (get_state)"
            "  (bridge disconnected, last heard 10m 0s ago, workflow escalated)",
        ),
    ],
)
def test_the_orchestrator_line_separates_her_activity_from_bridge_liveness(
    status: dict[str, Any], line: str
) -> None:
    assert cli._orchestrator_lines(status) == [line, "  session s-1"]


def test_the_orchestrator_line_falls_back_for_a_hub_older_than_95() -> None:
    status = _with_alice({"stalled": False})
    (line,) = cli._orchestrator_lines(status)
    assert re.fullmatch(r"Orchestrator: alice  session s-1  last seen [\dhms ]+ ago", line), line
    assert cli._orchestrator_lines(_with_alice(None, orchestrator=None)) == ["Orchestrator: none"]


def test_no_orchestrator_at_all_reads_none() -> None:
    status = _with_alice(
        _activity(
            state="not_seen",
            last_call=None,
            last_call_age_s=None,
            last_call_actor=None,
            actor=None,
            bridge="not_seen",
        ),
        orchestrator=None,
    )
    assert cli._orchestrator_lines(status) == ["Orchestrator: none"]


def test_status_shows_stalled_agents_with_evidence(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#144: a fresh bridge heartbeat with no hub call reads STALLED, with its evidence."""

    root, env = repository
    # #264 r1-2: status computes stalls on demand. Keep the background sweeper
    # from appending agent_stalled events during slow CLI startup; this test
    # asserts the seeded backlog and that status itself writes nothing.
    env = {**env, "HUB_SWEEP_INTERVAL_S": "3600"}
    directory = root / ".robomate"
    directory.mkdir()
    database_path = directory / "hub.db"
    initialize_database(database_path)
    hub_store = HubStore(database_path)
    # About 60 ms, so the test need not wait minutes for the threshold.
    hub_store.start_workflow("Build issue #43", {"stall_after_min": 0.001})
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    task = hub_store.assign_task("bob", "implementer", "Build", "secret instructions")
    process = start(root, env)
    try:
        info = await_hub(root, process)
        token = (directory / "token").read_text().strip()
        assert _rpc_as_alice(str(info["url"]), token, "hub.heartbeat")["result"] == {"ok": True}
        time.sleep(0.2)
        # #265: stall rendering is read-only; run it in-process.
        result = _inproc_cli(monkeypatch, capsys, root, env, "status")
        assert result.returncode == 0, result.stderr
        out = result.stdout
        assert re.search(
            r"Orchestrator: alice .*\n  session \S+\n"
            r"  STALLED — no hub call for \d+s \(none seen\);"
            r" event 1 \(agent_checked_in\) queued \d+s undelivered; bridge heartbeat \d+s ago;"
            r" threshold 0s\n",
            out,
        ), out
        assert f"bob: codex / gpt-6-sol  STALLED  task {task.id}\n" in out
        assert re.search(
            rf"    no hub call for \d+s \(none seen\); task {task.id} no progress for \d+s;"
            r" bridge heartbeat \d+s ago; threshold 0s\n",
            out,
        ), out
        assert cli.STALL_NOTE in out
        assert "secret instructions" not in out

        status = json.loads(_inproc_cli(monkeypatch, capsys, root, env, "status", "--json").stdout)
        (bob,) = status["agents"]
        assert bob["stalled"] is True and bob["status"] == "busy" and bob["alive"] is True
        assert bob["activity"]["reasons"] == ["no_hub_call", "no_task_progress"]
        assert status["orchestrator_activity"]["reasons"] == ["no_hub_call", "event_backlog"]
        assert status["orchestrator_activity"]["stale_events"][0]["id"] == 1
        assert status["stall_after_min"] == 0.001
        # Reading status changed nothing: no session took over, no event moved.
        with database(database_path) as connection:
            assert connection.execute("SELECT COUNT(*) FROM rpc_audit").fetchone()[0] == 0
            assert tuple(
                connection.execute(
                    "SELECT state, delivery_attempts FROM event WHERE id = 1"
                ).fetchone()
            ) == ("queued", 0)
    finally:
        stop(root, env, process)


def test_status_snapshot_matches_get_state_and_changes_nothing(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#146: the before-snapshot, from bearer-only reads, without superseding Alice."""

    root, env = repository
    directory = root / ".robomate"
    directory.mkdir()
    database_path = directory / "hub.db"
    initialize_database(database_path)
    hub_store = HubStore(database_path)
    workflow_id = hub_store.start_workflow("Build issue #43")
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    task = hub_store.assign_task("bob", "implementer", "Build", "secret instructions")
    delivered = hub_store.lease_next_event()
    assert delivered is not None
    process = start(root, env)
    try:
        info = await_hub(root, process)
        url = str(info["url"])
        token = (directory / "token").read_text().strip()
        state = _rpc_as_alice(url, token, "get_state")["result"]

        # #265: snapshot reads are read-only; run them in-process.
        def robomate(*args: str) -> subprocess.CompletedProcess[str]:
            return _inproc_cli(monkeypatch, capsys, root, env, *args)

        result = robomate(
            "status", "--snapshot", "--json", "--stopped-at", "2026-10-08T14:00:00+02:00"
        )
        assert result.returncode == 0, result.stderr
        snapshot = json.loads(result.stdout)
        assert snapshot["hub_id"] == info["hub_id"]
        assert snapshot["stopped_at"] == "2026-10-08T12:00:00Z"
        assert snapshot["workflow"]["id"] == workflow_id
        assert snapshot["workflow"]["status"] == "active"
        assert snapshot["workflow"]["run_id"] == state["workflow"]["run_id"]
        assert snapshot["orchestrator"]["session"] == "5f0c6f0e-8f3c-4d57-9d0a-0b8b1c1e2f3a"
        open_tasks = [t for t in state["tasks"] if t["state"] not in TERMINAL]
        assert [(t["id"], t["assignee"], t["role"], t["state"]) for t in snapshot["tasks"]] == [
            (t["id"], t["assignee"], t["role"], t["state"]) for t in open_tasks
        ]
        assert [
            (
                d["event_id"],
                d["delivery_id"],
                d["attempt"],
                d["delivered_at"],
                d["delivery_expires"],
            )
            for d in snapshot["deliveries"]
        ] == [
            (
                e["id"],
                e["delivery_id"],
                e["delivery_attempts"],
                e["delivered_at"],
                e["delivery_expires"],
            )
            for e in state["unacked_delivered"]
        ]
        assert snapshot["deliveries"][0]["delivery_id"] == delivered.delivery_id

        text = robomate("status", "--snapshot")
        assert text.returncode == 0, text.stderr
        assert (
            text.stdout
            == cli.render_snapshot(
                json.loads(robomate("status", "--snapshot", "--json").stdout)
                | {"taken_at": _taken_at(text.stdout)}
            )
            + "\n"
        )
        assert "- Old process stop time: not supplied\n" in text.stdout
        assert f"  - task {task.id}: owner bob, role implementer, state submitted\n" in text.stdout
        assert "secret instructions" not in text.stdout

        bad = robomate("status", "--snapshot", "--stopped-at", "yesterday")
        assert bad.returncode == 1 and "ISO 8601" in bad.stderr
        lone = robomate("status", "--stopped-at", "2026-10-08T12:00:00Z")
        assert lone.returncode == 1 and "goes with --snapshot" in lone.stderr

        # Nothing moved: the same delivery, no takeover row, the same session.
        with database(database_path) as connection:
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM rpc_audit WHERE method = 'session.supersede'"
                ).fetchone()[0]
                == 0
            )
        # Compare persisted state directly because Alice's RPC renews live leases.
        after = hub_store.get_state()
        assert after["unacked_delivered"] == state["unacked_delivered"]
        assert after["tasks"] == state["tasks"]
    finally:
        stop(root, env, process)


TERMINAL = ("completed", "failed", "canceled")


def _taken_at(text: str) -> str:
    match = re.search(r"- Snapshot time: (\S+) ", text)
    assert match, text
    return match.group(1)


def test_report_cli_matches_the_terminal_file_and_headline(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    root, env = repository
    # Stub only the forge read in the child hub. The RPC and terminal export
    # run in that process through the usual CLI and done entry points.
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "sitecustomize.py").write_text(
        "from agent_hub.merge_gate import MergeGate\n"
        "from delivery_support import DeliveredForge\n"
        "async def delivered(self, pr_url, expected_head_sha):\n"
        "    return DeliveredForge().reading(pr_url, expected_head_sha)\n"
        "MergeGate.check = delivered\n",
        encoding="utf-8",
    )
    child_pythonpath = os.pathsep.join(
        filter(None, (str(shim), str(Path(__file__).resolve().parent), env.get("PYTHONPATH")))
    )
    process = start(root, {**env, "PYTHONPATH": child_pythonpath})
    try:
        info = await_hub(root, process)
        store = HubStore(hub_state(root) / "hub.db")
        workflow_id = store.start_workflow("Address issue `example/repo#43`", source="submit:issue")
        run_id = store.get_workflow(workflow_id)["run_id"]
        report = hub_state(root) / "runs" / run_id / "report.md"
        store.register_worker("charlie", profile=AgentProfile(model="Unicode ∧ report detail"))

        def command(
            *args: str, environ: dict[str, str] = env, cwd: Path = root
        ) -> subprocess.CompletedProcess[str]:
            return _run_cli([CLI, *args], cwd=cwd, env=environ, capture_output=True)

        draft = command("report")
        assert draft.returncode == 0, draft.stderr
        assert draft.stdout.startswith("# Draft run report")
        assert "https://github.com/example/repo/issues/43" in draft.stdout
        assert "Unicode ∧ report detail" in draft.stdout and not report.exists()
        no_token = {**env, "ROBOMATE_OPERATOR_TOKEN_FILE": str(tmp_path / "absent")}
        refused = command("report", environ=no_token)
        assert refused.returncode == 1 and "operator token" in refused.stderr

        assert seed_delivery(store) == run_id
        finished = _rpc_as_alice(
            str(info["url"]),
            hub_token(root).read_text(encoding="utf-8").strip(),
            "set_workflow_status",
            status="done",
            summary="Done",
            run_id=run_id,
        )
        assert "result" in finished, finished
        # Explicit selection works outside the hub checkout.
        result = command("report", run_id, "--hub", str(info["hub_id"]), cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith("# Final run report")
        assert report.is_file(), "the hub subprocess must export the completed run"
        assert result.stdout == report.read_text(encoding="utf-8")
        redirected = subprocess.run(
            [CLI, "report", run_id],
            cwd=root,
            env={**env, "PYTHONIOENCODING": "cp1252:strict"},
            capture_output=True,
            encoding="cp1252",
            timeout=CLI_COMMAND_TIMEOUT_S,
            check=False,
        )
        assert redirected.returncode == 0, redirected.stderr
        assert r"Unicode \u2227 report detail" in redirected.stdout
        unknown = command("report", "19990101_deadbeef")
        assert unknown.returncode == 1 and "unknown run" in unknown.stderr
        path = command("report", "../report.md")
        assert path.returncode == 1 and "invalid run ID" in path.stderr

        headline = command("status", "--brief")
        assert headline.returncode == 0, headline.stderr
        for label, content in (
            ("Delivery", "merged"),
            ("Findings", "0 unresolved"),
            ("Closeout", "steps 0 incomplete"),
        ):
            assert re.search(rf"^{label}: +{content}$", headline.stdout, re.MULTILINE)
        assert "Unicode" not in headline.stdout
    finally:
        stop(root, env, process)


@pytest.mark.parametrize("reason", [None, "Switching schedules"])
def test_abandon_cli_addresses_only_the_live_run(
    repository: tuple[Path, dict[str, str]], tmp_path: Path, reason: str | None
) -> None:
    root, env = repository
    process = start(root, env)
    try:
        info = await_hub(root, process)
        store = HubStore(hub_state(root) / "hub.db")
        current = store.start_workflow("End this run")
        run_id = store.get_workflow(current)["run_id"]
        queued = store.start_workflow("Leave this queued")
        hub_id = str(info["hub_id"])

        def command(*args: str, environ: dict[str, str] = env) -> subprocess.CompletedProcess[str]:
            return _run_cli(
                [CLI, *args, "--hub", hub_id], cwd=tmp_path, env=environ, capture_output=True
            )

        without_credential = {**env, "ROBOMATE_OPERATOR_TOKEN_FILE": str(tmp_path / "absent")}
        denied = command("abandon", environ=without_credential)
        assert denied.returncode == 1 and "operator token" in denied.stderr
        blank = command("abandon", "--reason", " ")
        assert blank.returncode == 1 and "reason must not be empty" in blank.stderr
        result = command("abandon", *(("--reason", reason) if reason is not None else ()))
        assert result.returncode == 0, result.stderr
        assert result.stdout == f"Abandoned run {run_id}.\n"
        assert store.get_workflow(current)["status"] == "abandoned"
        assert store.get_workflow(queued)["status"] == "queued"
        report = command("report")
        assert report.returncode == 0, report.stderr
        assert (reason or "not supplied") in report.stdout
        assert "Delivery · no delivery asserted" in report.stdout
        no_run = command("abandon")
        assert no_run.returncode == 1 and "no live run" in no_run.stderr
    finally:
        stop(root, env, process)


def test_inbox_answer_and_status_serve_the_operator(
    repository: tuple[Path, dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#130: the operator lists open questions, answers them once, and status counts them."""

    root, env = repository
    directory = root / ".robomate"
    directory.mkdir()
    database_path = directory / "hub.db"
    initialize_database(database_path)
    hub_store = HubStore(database_path)
    hub_store.start_workflow("Build issue #43")
    hub_store.ask_user("Merge or wait?\x1b[2J", ["merge", "wait"], actor="alice", session=None)
    hub_store.ask_user("Which follow-up label?", None, actor="alice", session=None)

    # #265: inbox/status/answer are read-only operator reads; run them in-process.
    def robomate(*args: str, environ: dict[str, str] = env) -> subprocess.CompletedProcess[str]:
        return _inproc_cli(monkeypatch, capsys, root, environ, *args)

    process = start(root, env)
    try:
        await_hub(root, process)
        status = robomate("status")
        assert status.returncode == 0, status.stderr
        assert "Operator questions: 2  (see robomate inbox)" in status.stdout

        inbox = robomate("inbox")
        assert inbox.returncode == 0, inbox.stderr
        assert re.search(r"\[1\] asked \S+ \(\d+s ago\) by alice\n", inbox.stdout), inbox.stdout
        assert "    Merge or wait?\\x1b[2J\n" in inbox.stdout
        assert "\x1b" not in inbox.stdout
        assert "    --option 2: wait\n" in inbox.stdout
        assert "[2] asked" in inbox.stdout and "    Which follow-up label?\n" in inbox.stdout
        listed = json.loads(robomate("inbox", "--json").stdout)
        assert [q["question_id"] for q in listed] == [1, 2]

        # Without the operator credential the hub is never asked.
        no_token = {**env, "ROBOMATE_OPERATOR_TOKEN_FILE": str(tmp_path / "absent")}
        refused = robomate("answer", "1", "merge", environ=no_token)
        assert refused.returncode == 1 and "operator token" in refused.stderr

        for args, message in (
            (("answer", "1"), "either an answer text or --option N"),
            (("answer", "1", "merge", "--option", "1"), "either an answer text or --option N"),
            (("answer", "1", "--option", "3"), "has no option 3; choose 1 to 2"),
            (("answer", "2", "--option", "1"), "has no option 1; answer with text"),
            (("answer", "9", "--option", "1"), "question 9 is not open"),
            (("answer", "9", "yes"), "unknown operator question: 9"),
        ):
            result = robomate(*args)
            assert result.returncode == 1 and message in result.stderr, (args, result.stderr)

        answered = robomate("answer", "1", "--option", "2")
        assert answered.returncode == 0, answered.stderr
        assert answered.stdout == "Answered question 1: wait\n"
        answered = robomate("answer", "2", "needs-triage")
        assert answered.returncode == 0, answered.stderr
        again = robomate("answer", "2", "other")
        assert again.returncode == 1 and "already answered" in again.stderr

        assert robomate("inbox").stdout == "No open questions.\n"
        assert "Operator questions: 0\n" in robomate("status").stdout
        assert hub_store.operator_answer(1)["answer"] == "wait"
        assert hub_store.operator_answer(2)["answer"] == "needs-triage"
        with database(database_path) as connection:
            rows = connection.execute(
                "SELECT payload_json FROM event WHERE kind = 'user_answered' ORDER BY id"
            ).fetchall()
        assert [json.loads(row[0]) for row in rows] == [
            {"question_id": 1, "answer": "wait"},
            {"question_id": 2, "answer": "needs-triage"},
        ]

        # #171: a moot task-wait question disappears without an operator answer.
        hub_store.register_worker("bob")
        hub_store.set_workflow_status(
            WorkflowStatus.ACTIVE, "Continue", actor="alice", session="s1"
        )
        task = hub_store.assign_task("bob", "implementer", "Fix", "Do it")
        question_id = hub_store.ask_user(
            "Still waiting?", None, actor="alice", session="s1", waiting_on_task_id=task.id
        )
        assert [q["question_id"] for q in json.loads(robomate("inbox", "--json").stdout)] == [
            question_id
        ]
        hub_store.submit_result(task.id, "bob", TaskState.COMPLETED, "Done")
        with database(database_path) as connection:
            event_id = connection.execute("SELECT MAX(id) FROM event").fetchone()[0]
        hub_store.withdraw_question(
            question_id, "Task completed", event_id, actor="alice", session="s1"
        )
        assert robomate("inbox").stdout == "No open questions.\n"
        assert json.loads(robomate("inbox", "--json").stdout) == []
        assert json.loads(robomate("status", "--json").stdout)["operator_questions"] == 0
        assert "Operator questions: 0\n" in robomate("status").stdout
        late = robomate("answer", str(question_id), "reassign")
        assert late.returncode == 1 and "withdrawn" in late.stderr
    finally:
        stop(root, env, process)


def test_status_reports_auth_failure_without_calling_hub_stopped(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, env = repository
    process = start(root, env)
    try:
        await_hub(root, process)
        token_file = hub_token(root)
        original = token_file.read_text()
        try:
            token_file.write_text("incorrect-token")
            # #265: auth-failure reporting is read-only; run it in-process.
            result = _inproc_cli(monkeypatch, capsys, root, env, "status")
            assert result.returncode == 1
            assert "HTTP 401" in result.stderr
            assert "not running" not in result.stdout
        finally:
            token_file.write_text(original)
    finally:
        stop(root, env, process)


def test_status_never_attaches_to_the_only_hub_but_takes_an_explicit_url(
    repository: tuple[Path, dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, env = repository
    other = tmp_path / "worker-clone"
    other.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=other, check=True, capture_output=True)
    process = start(root, env)
    try:
        info = await_hub(root, process)
        # #416, #420: await_hub ensures live registration; also check that the
        # registry entry matches this hub's identity and pid for the refusal.
        await_registry(
            env,
            lambda found: any(
                e.get("hub_id") == info["hub_id"] and e.get("pid") == info["pid"] for e in found
            ),
        )
        # #265: discovery refusals and the explicit-URL read are read-only;
        # run them in-process against the live hub.
        for command in (["status"], ["status", "--snapshot"], ["inbox"], ["down"]):
            refused = _inproc_cli(monkeypatch, capsys, other, env, *command)
            assert refused.returncode == 1, command
            assert "no hub is recorded" in refused.stderr and str(root) in refused.stderr
        assert process.poll() is None
        explicit_env = {
            **env,
            "ROBOMATE_HUB_URL": str(info["url"]),
            "ROBOMATE_TOKEN_FILE": str(hub_token(root)),
        }
        explicit = _inproc_cli(monkeypatch, capsys, tmp_path, explicit_env, "status")
        assert explicit.returncode == 0, explicit.stderr
        assert str(root) in explicit.stdout and str(info["url"]) in explicit.stdout
    finally:
        stop(root, env, process)


def test_status_with_unreachable_explicit_url_does_not_claim_current_repo(
    repository: tuple[Path, dict[str, str]],
) -> None:
    root, env = repository
    explicit_env = {**env, "ROBOMATE_HUB_URL": "http://127.0.0.1:1", "ROBOMATE_TOKEN": "test-token"}
    result = _run_cli(
        [CLI, "status", "--json"],
        cwd=root,
        env=explicit_env,
        text=True,
        capture_output=True,
        timeout=CLI_COMMAND_TIMEOUT_S,
    )
    assert result.returncode == 1
    assert json.loads(result.stdout) == {
        "running": False,
        "repo_root": None,
        "url": "http://127.0.0.1:1",
        "port": 1,
    }
    human = _run_cli(
        [CLI, "status"],
        cwd=root,
        env=explicit_env,
        text=True,
        capture_output=True,
        timeout=CLI_COMMAND_TIMEOUT_S,
    )
    assert human.returncode == 1
    assert human.stdout.startswith("Hub: not running")
    assert str(root) not in human.stdout


def test_status_uses_matching_hub_health_when_pid_is_not_visible(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _ = repository
    state = root / ".robomate"
    state.mkdir()
    (state / "token").write_text("test-token")
    write_hub_json(
        legacy_state_dir(root),
        {"url": "http://127.0.0.1:8420", "port": 8420, "pid": 1234, "hub_id": "same-hub"},
    )
    monkeypatch.chdir(root)
    monkeypatch.setattr(cli, "process_alive", lambda _pid: False)
    monkeypatch.setattr(cli, "check_healthz", lambda _url, _timeout: HealthCheck("same-hub"))

    def status(_url: str, _token: str, method: str) -> dict[str, Any]:
        assert method == "hub.status"
        return {"running": True, "hub_id": "same-hub"}

    monkeypatch.setattr(cli, "_rpc", status)
    cli._status(True, None)
    assert json.loads(capsys.readouterr().out) == {
        "running": True,
        "hub_id": "same-hub",
        "state_dir": str(state),
        "token_file": str(state / "token"),
    }


def test_status_reports_unreachable_with_visible_recorded_pid(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _ = repository
    state = root / ".robomate"
    state.mkdir()
    write_hub_json(
        legacy_state_dir(root),
        {"url": "http://127.0.0.1:8420", "port": 8420, "pid": 1234, "hub_id": "same-hub"},
    )
    monkeypatch.chdir(root)
    monkeypatch.setattr(cli, "process_alive", lambda _pid: True)
    monkeypatch.setattr(
        cli, "check_healthz", lambda _url, _timeout: HealthCheck(None, "unreachable")
    )
    with pytest.raises(SystemExit, match="1"):
        cli._status(True, None)
    assert json.loads(capsys.readouterr().out) == {
        "running": False,
        "repo_root": str(root),
        "name": None,
        "checkout": str(root),
        "state_dir": str(root / ".robomate"),
        "token_file": str(root / ".robomate" / "token"),
        "url": "http://127.0.0.1:8420",
        "port": 8420,
        "reason": "unreachable; recorded pid 1234 is visible",
    }


def test_status_tells_a_silent_hub_and_a_wrong_hub_from_an_unreachable_one(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    healthz: Callable[[str], str],
    silent_url: Callable[[], str],
) -> None:
    """#230: status names a /healthz timeout and a wrong hub_id, not "unreachable"."""

    root, _ = repository
    (root / ".robomate").mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setattr(cli, "HEALTHZ_TIMEOUT_S", 0.2)
    monkeypatch.setattr(cli, "HEALTHZ_LIVE_PID_TIMEOUT_S", 0.4)

    def reason(url: str, alive: bool) -> str:
        write_hub_json(
            legacy_state_dir(root), {"url": url, "port": 1, "pid": 1234, "hub_id": "same-hub"}
        )
        monkeypatch.setattr(cli, "process_alive", lambda _pid: alive)
        with pytest.raises(SystemExit, match="1"):
            cli._status(True, None)
        return str(json.loads(capsys.readouterr().out)["reason"])

    silent = silent_url()
    assert reason(silent, True) == (
        "did not answer /healthz within 0.4 s; recorded pid 1234 is visible"
    )
    assert reason(silent, False) == "did not answer /healthz within 0.2 s"
    assert reason(healthz("other-hub"), True) == "answers as hub other-hub, not same-hub"


def test_up_refuses_to_start_over_a_live_hub_too_busy_to_answer(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    silent_url: Callable[[], str],
) -> None:
    """#230: a silent hub whose recorded pid is alive is not replaced by a second one."""

    root, env = repository
    for name in ("XDG_STATE_HOME", "LOCALAPPDATA", "ROBOMATE_BASE_PORT"):
        monkeypatch.setenv(name, env[name])
    url = silent_url()
    write_hub_json(
        legacy_state_dir(root), {"url": url, "port": 1, "pid": 1234, "hub_id": "busy-hub"}
    )
    monkeypatch.setattr(cli, "process_alive", lambda pid: pid == 1234)
    monkeypatch.setattr(cli, "HEALTHZ_LIVE_PID_TIMEOUT_S", 0.4)
    repo = resolve_repository(root)
    args = argparse.Namespace(name=None, port=None, forge=None)
    with pytest.raises(
        RuntimeError,
        match=rf"hub at {re.escape(url)} did not answer /healthz within 0.4 s; "
        "recorded pid 1234 is alive",
    ):
        anyio.run(cli._run_up, args, repo, _legacy_placement(root))
    assert read_hub(root) == {
        "url": url,
        "port": 1,
        "pid": 1234,
        "hub_id": "busy-hub",
    }


def test_ls_lists_two_live_hubs_and_prunes_stale_entry(
    repository: tuple[Path, dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, env = repository
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=other, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:example/other.git"],
        cwd=other,
        check=True,
    )
    subprocess.run(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        cwd=other,
        check=True,
    )
    first = start(root, env)
    second = start(other, env)
    try:
        first_info = await_hub(root, first)
        second_info = await_hub(other, second)

        # #320, #350, #368, #420: await_hub ensures live registration; also
        # check both hubs' registry identities, URLs and pids before adding
        # the stale entry and running ls.
        def live_registered(found: list[dict[str, Any]]) -> bool:
            by_id = {e.get("hub_id"): e for e in found}
            e1 = by_id.get(first_info["hub_id"])
            e2 = by_id.get(second_info["hub_id"])
            return bool(
                e1
                and e1.get("url") == first_info["url"]
                and e1.get("pid")
                and e2
                and e2.get("url") == second_info["url"]
                and e2.get("pid")
            )

        await_registry(env, live_registered)
        register(
            {"repo_root": "/stale", "url": "http://127.0.0.1:1", "hub_id": "stale", "pid": 999999},
            env,
        )
        # #265: ls against two live hubs is read-only; run it in-process.
        result = _inproc_cli(monkeypatch, capsys, root, env, "ls")
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        assert len(lines) == 2
        assert any(str(root) in line and str(first_info["url"]) in line for line in lines)
        assert any(str(other) in line and str(second_info["url"]) in line for line in lines)
        assert all("agents 0" in line and "workflow none" in line for line in lines)
        entries = await_registry(env, lambda found: all(e["hub_id"] != "stale" for e in found))
        assert "stale" not in [e["hub_id"] for e in entries]
        result = _inproc_cli(monkeypatch, capsys, root, env, "ls", "--json")
        assert len(json.loads(result.stdout)) == 2
    finally:
        for repo, process in ((root, first), (other, second)):
            if process.poll() is None:
                stop(repo, env, process)


def test_worker_mcp_first_call_needs_no_further_stdin(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """The first worker tool call validates HUB_WORKSPACE with git (#65).

    On Windows a git child that inherits the MCP stdin pipe blocks until the
    harness writes again, so join hung until a timeout or shutdown. After
    sending join this test writes nothing more and requires the answer.
    """
    root, env = repository
    workspace = (tmp_path / "charlie").resolve()
    workspace.mkdir()
    origin = "git@github.com:example/repo.git"
    subprocess.run(["git", "init", "-b", "main"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", origin], cwd=workspace, check=True)
    identity = workspace / ".git" / "robo-agents-workspace.json"
    identity.write_text(
        json.dumps(
            {
                "agent": "charlie",
                "path": str(workspace),
                "repository": origin,
                "workspace_id": "c" * 64,
            }
        )
    )
    identity.chmod(0o600)
    port = reserve_port_block(1)
    hub = start(root, env, "--port", str(port))
    worker: subprocess.Popen[bytes] | None = None
    try:
        info = await_hub(root, hub)
        worker_env = {
            **env,
            "ROBOMATE_HUB_URL": str(info["url"]),
            "ROBOMATE_TOKEN_FILE": str(hub_token(root)),
            "AGENT_NAME": "charlie",
            "HUB_HARNESS": "claude-code",
            "HUB_MODEL": "opus",
            "HUB_PROVIDER": "anthropic",
            "HUB_WORKSPACE": str(workspace),
        }
        worker = subprocess.Popen(
            [CLI, "mcp"],
            cwd=workspace,
            env=worker_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        stdin, stdout = worker.stdin, worker.stdout
        assert stdin is not None and stdout is not None
        responses: queue.Queue[dict[str, Any]] = queue.Queue()

        def read() -> None:
            try:
                for line in stdout:
                    responses.put(json.loads(line))
            except ValueError:
                pass  # stdout closed during shutdown

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        for payload in (
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "join", "arguments": {"name": "charlie", "role": "reviewer"}},
            },
        ):
            stdin.write((json.dumps(payload) + "\n").encode())
            stdin.flush()
        deadline = time.monotonic() + 30
        while True:
            try:
                response = responses.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise AssertionError("join got no answer without a further stdin write") from None
            if response.get("id") == 2:
                break
        result = response["result"]
        assert not result.get("isError"), result
        assert json.loads(result["content"][0]["text"])["status"] == "registered"
        stdin.close()
        worker.wait(timeout=PROCESS_EXIT_TIMEOUT_S)
        stdout.close()
        reader.join(timeout=10)
        stop(root, env, hub)
    finally:
        if worker is not None:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=PROCESS_EXIT_TIMEOUT_S)
            if worker.stdin is not None and not worker.stdin.closed:
                worker.stdin.close()
            if worker.stdout is not None and not worker.stdout.closed:
                worker.stdout.close()
        if hub.poll() is None:
            hub.terminate()
            hub.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (-3, "0s"),
        (42, "42s"),
        (125, "2m 5s"),
        (4 * 3600 + 61, "4h 1m"),
    ],
)
def test_status_age_is_compact(seconds: int, text: str) -> None:
    assert cli._age(timedelta(seconds=seconds)) == text


@pytest.mark.parametrize("origin", ["https://[::1/a/b.git", "https://[gitlab-box.local]/a/b.git"])
def test_up_malformed_origin_warns_and_serves(
    repository: tuple[Path, dict[str, str]],
    origin: str,
) -> None:
    root, env = repository
    subprocess.run(["git", "remote", "set-url", "origin", origin], cwd=root, check=True)
    process = start(root, env)
    try:
        info = await_hub(root, process)
        assert info["forge"] == "unknown"
        stop(root, env, process)
        stdout = _hub_stdout(process)
        assert "forge is unknown" in stdout
        assert "orchestrator join is refused" in stdout
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_up_no_origin_fails_fast_with_cause(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """#301: a smoke checkout with no origin fails fast instead of hanging."""

    _, env = repository
    root = tmp_path / "no-origin"
    root.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    result = _run_cli(
        [CLI, "up"],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        timeout=CLI_COMMAND_TIMEOUT_S,
    )
    assert result.returncode == 1
    assert "origin" in result.stderr.lower()
    assert "smoke" in result.stderr.lower() or "guides/worker.md" in result.stderr
    assert not (root / ".robomate" / "hub.json").exists()


def test_up_unset_origin_head_fails_fast_with_cause(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """#301: a checkout with origin but no origin/HEAD fails fast, naming the fix."""

    _, env = repository
    root = tmp_path / "no-head"
    root.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:example/repo.git"],
        cwd=root,
        check=True,
    )
    result = _run_cli(
        [CLI, "up"],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        timeout=CLI_COMMAND_TIMEOUT_S,
    )
    assert result.returncode == 1
    assert "origin/HEAD is unset" in result.stderr
    assert "smoke" in result.stderr.lower() or "set-head" in result.stderr


def test_down_reports_stale_state_left_by_failed_up(
    repository: tuple[Path, dict[str, str]],
) -> None:
    """#301: down names the stale hub.json a hung or killed up left behind."""

    root, env = repository
    port = reserve_port_block(1)
    write_hub_json(
        legacy_state_dir(root),
        {
            "hub_id": "stale-id",
            "name": "repo",
            "checkout": str(root),
            "repo_root": str(root),
            "git_common_dir": str(root / ".git"),
            "origin": "git@github.com:example/repo.git",
            "forge": "github",
            "default_branch": "main",
            "url": f"http://127.0.0.1:{port}",
            "port": port,
            "pid": 999999,
            "started_at": "2026-01-01T00:00:00+00:00",
        },
    )
    result = _run_cli(
        [CLI, "down"],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        timeout=CLI_COMMAND_TIMEOUT_S,
    )
    assert result.returncode == 1
    assert "stale state remains in" in result.stderr
    assert "hub.json" in result.stderr


def test_status_gates_stale_partial_on_existing_hub_json(
    repository: tuple[Path, dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#301 r5-1: status names stale partial state only when hub.json exists.

    An empty bound state directory (binding exists, hub.json absent: still
    starting) reports bare not-running like down does; a real identity-only
    hub.json reports the stale partial record.
    """

    root, env = repository
    state = tmp_path / "ns" / "state"
    state.mkdir(parents=True)
    write_binding(
        checkout_git_dir(root),
        Binding("owner", "r5-hub", "repo", root, state, tmp_path / "ns" / "token" / "token"),
    )
    empty = _inproc_cli(monkeypatch, capsys, root, env, "status", "--json")
    assert empty.returncode == 1
    assert json.loads(empty.stdout)["running"] is False
    assert "reason" not in empty.stdout
    assert "stale partial state" not in empty.stdout + empty.stderr

    write_hub_json(state, {"hub_id": "r5-hub", "name": "repo"})
    partial = _inproc_cli(monkeypatch, capsys, root, env, "status", "--json")
    assert partial.returncode == 1
    assert "stale partial state remains in" in partial.stdout
    assert "startup never finished" in partial.stdout


def test_up_failed_startup_leaves_reportable_stale_state(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#301 r1-1/r1-3: a startup that never serves fails fast; down names the stale record.

    Drives a real `up` (in-process) against a stub server that never starts,
    through the startup deadline. Pre-fix code hangs at this wait forever;
    the deadline makes it fail fast with the cause named.
    """

    class NeverServingHub:
        started = False

        def __init__(self, *args: object, **kwargs: object) -> None:
            self.should_exit = False

        async def serve(self, sockets: object) -> None:
            await asyncio.Event().wait()

    root, env = repository
    port = reserve_port_block(1)
    monkeypatch.setattr("agent_hub.main.HubServer", NeverServingHub)
    monkeypatch.setattr("agent_hub.main._START_TIMEOUT_S", 0.05)
    up = _inproc_cli(monkeypatch, capsys, root, env, "up", "--port", str(port))
    assert up.returncode == 1
    assert "did not start serving within" in up.stderr
    placed = local_hub(root)
    assert placed is not None
    saved = read_hub_json(placed.state_dir)
    assert saved is not None and saved.get("hub_id")
    assert not saved.get("url")
    down = _inproc_cli(monkeypatch, capsys, root, env, "down")
    assert down.returncode == 1
    assert "never finished starting" in down.stderr
    assert "stale partial state remains in" in down.stderr
    assert "no hub is recorded for checkout" not in down.stderr


def test_up_git_timeout_names_hung_command(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#301 r1-4: a hung `git` child fails `up` fast with the command named."""

    root, env = repository

    def hung(_cwd: Path, *args: str) -> str:
        raise GitTimeoutError(
            f"git {' '.join(args)} timed out after 10 s; check the repository and try again (#301)"
        )

    monkeypatch.setattr("agent_hub_common.discovery._git", hung)
    up = _inproc_cli(monkeypatch, capsys, root, env, "up", "--port", "8521")
    assert up.returncode == 1
    assert "timed out" in up.stderr
    assert "not inside a git repository" not in up.stderr


def test_up_forge_flag_overrides_detection(repository: tuple[Path, dict[str, str]]) -> None:
    root, env = repository
    subprocess.run(
        ["git", "remote", "set-url", "origin", "git@gitlab.com:group/project.git"],
        cwd=root,
        check=True,
    )
    process = start(root, env, "--forge", "github")
    try:
        assert await_hub(root, process)["forge"] == "github"
        stop(root, env, process)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_agent_context_markers_cover_launcher_and_certify_identity() -> None:
    """#1034: the forget guard checks every launcher/certify agent marker."""

    assert set(cli.AGENT_CONTEXT_ENV_MARKERS) == {
        "AGENT_NAME",
        "ROBOMATE_HUB_ID",
        "ROBOMATE_HUB_URL",
        "ROBOMATE_LAUNCH_HUB_CHECKOUT",
        "ROBOMATE_TOKEN",
        "ROBOMATE_TOKEN_FILE",
    }


@pytest.mark.parametrize("marker", cli.AGENT_CONTEXT_ENV_MARKERS)
def test_forget_refuses_a_launched_agent_environment(
    marker: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#1034: forget is operator-only and refuses launcher-injected agent env.

    Refusal happens before reading the machine registry, so Claude Code's
    `robomate forge*` excludedCommands cannot make an agent forget hubs.
    """

    for name in cli.AGENT_CONTEXT_ENV_MARKERS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(marker, "launched-agent")
    monkeypatch.setattr(sys, "argv", ["robomate", "forget", "--all"])

    def unexpected_registry_read(*args: object, **kwargs: object) -> None:
        raise AssertionError("forget read the registry despite the agent guard")

    monkeypatch.setattr(cli, "hub_entries", unexpected_registry_read)
    registry = registry_path()
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "robomate forget is operator-only" in err
    assert marker in err
    assert not registry.exists()


def test_forget_releases_name_and_port_and_next_up_takes_first_free(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """#159: forget a stopped hub; ls drops it, state stays, next up takes first free."""

    root, env = repository
    wt_a, wt_b, wt_c = tmp_path / "wt-a", tmp_path / "wt-b", tmp_path / "wt-c"
    _commit_and_add_worktrees(root, wt_a, wt_b, wt_c)
    hub_a, hub_b = start(wt_a, env), start(wt_b, env)
    try:
        a, b = await_hub(wt_a, hub_a), await_hub(wt_b, hub_b)
        assert (a["name"], b["name"]) == ("wt-a", "wt-b")
        assert a["port"] != b["port"]
        # #327, #420: await_hub ensures live registration; also wait for both
        # prints from the concurrent first `up`s sharing one worktree root.
        await_hub_stdout(hub_a, "ROBOMATE_TOKEN_FILE=")
        await_hub_stdout(hub_b, "ROBOMATE_TOKEN_FILE=")

        # A live hub is never forgotten.
        refused = _cli(wt_a, env, "forget", "wt-a")
        assert refused.returncode == 1 and "stop it with robomate down first" in refused.stderr

        stop(wt_a, env, hub_a)
        rows = {row["name"]: row for row in json.loads(_cli(root, env, "ls", "--json").stdout)}
        assert (rows["wt-a"]["live"], rows["wt-b"]["live"]) == (False, True)

        forgotten = _cli(root, env, "forget", "wt-a")
        assert forgotten.returncode == 0, forgotten.stderr
        assert "Forgot hub wt-a" in forgotten.stdout and "state kept" in forgotten.stdout
        # State and run reports are kept; only the registry entry goes.
        assert (hub_state(wt_a) / "hub.json").is_file()
        assert (hub_state(wt_a) / "hub.db").is_file()
        rows = {row["name"]: row for row in json.loads(_cli(root, env, "ls", "--json").stdout)}
        assert "wt-a" not in rows and rows["wt-b"]["live"] is True

        # The freed port goes to the next hub that starts (it is the
        # smallest free port: the sibling's port is still held live, and the
        # scan runs on an isolated block per #198).
        hub_c = start(wt_c, env)
        try:
            c = await_hub(wt_c, hub_c)
            assert int(str(c["port"])) == int(str(a["port"]))
            # The forgotten hub's restart takes the next first-free port and says so.
            hub_a = start(wt_a, env)
            again = await_hub(wt_a, hub_a)
            assert again["hub_id"] == a["hub_id"] and again["name"] == "wt-a"
            assert int(str(again["port"])) not in (int(str(b["port"])), int(str(c["port"])))
            out = await_hub_stdout(hub_a, "previously used port")
            assert f"previously used port {a['port']}" in out
            assert "port was released" in out and str(again["port"]) in out
        finally:
            if hub_c.poll() is None:
                stop(wt_c, env, hub_c)
            if hub_a.poll() is None:
                stop(wt_a, env, hub_a)
    finally:
        for checkout, process in ((wt_a, hub_a), (wt_b, hub_b)):
            if process.poll() is None:
                stop(checkout, env, process)


def test_forget_all_only_forgets_stopped_hubs(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """#159: forget --all drops every stopped hub and keeps live ones and state."""

    root, env = repository
    wt_a, wt_b = tmp_path / "wt-a", tmp_path / "wt-b"
    _commit_and_add_worktrees(root, wt_a, wt_b)
    hub_a, hub_b = start(wt_a, env), start(wt_b, env)
    try:
        await_hub(wt_a, hub_a)
        await_hub(wt_b, hub_b)
        stop(wt_a, env, hub_a)
        result = _cli(root, env, "forget", "--all")
        assert result.returncode == 0, result.stderr
        assert "Forgot hub wt-a" in result.stdout
        rows = {row["name"]: row for row in json.loads(_cli(root, env, "ls", "--json").stdout)}
        assert list(rows) == ["wt-b"] and rows["wt-b"]["live"] is True
        assert (hub_state(wt_a) / "hub.db").is_file()
        again = _cli(root, env, "forget", "--all")
        assert again.returncode == 0 and "No stopped hubs to forget." in again.stdout
        # r1-5: the released port is still the first free one, so the restart
        # reuses it and says so; the marker is then cleared, so the next
        # restart is silent.
        stopped_info = read_hub(wt_a)
        assert stopped_info is not None
        assert stopped_info.get("released_port") == stopped_info.get("port")
        restarted = start(wt_a, env)
        try:
            back = await_hub(wt_a, restarted)
            assert back["port"] == stopped_info["port"]
            out = await_hub_stdout(restarted, "first free port")
            assert "was released; it was still the first free port" in out
            cleared = read_hub(wt_a)
            assert cleared is not None and cleared.get("released_port") is None
        finally:
            stop(wt_a, env, restarted)
        second = start(wt_a, env)
        try:
            assert (await_hub(wt_a, second))["port"] == stopped_info["port"]
            stop(wt_a, env, second)
            out = _hub_stdout(second)
            assert "previously used port" not in out and "was released" not in out
        finally:
            if second.poll() is None:
                second.terminate()
                second.wait(timeout=PROCESS_EXIT_TIMEOUT_S)
    finally:
        for checkout, process in ((wt_a, hub_a), (wt_b, hub_b)):
            if process.poll() is None:
                stop(checkout, env, process)


def test_down_all_stops_every_live_hub(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """#159: one command stops all live hubs; ls then shows none live."""

    root, env = repository
    wt_a, wt_b = tmp_path / "wt-a", tmp_path / "wt-b"
    _commit_and_add_worktrees(root, wt_a, wt_b)
    hub_a, hub_b = start(wt_a, env), start(wt_b, env)
    try:
        a, b = await_hub(wt_a, hub_a), await_hub(wt_b, hub_b)
        assert hub_a.poll() is None and hub_b.poll() is None
        result = _cli(root, env, "down", "--all")
        assert result.returncode == 0, result.stderr
        assert f"Stopping hub wt-a at {a['url']}" in result.stdout
        assert f"Stopping hub wt-b at {b['url']}" in result.stdout
        assert hub_a.wait(timeout=PROCESS_EXIT_TIMEOUT_S) == 0
        assert hub_b.wait(timeout=PROCESS_EXIT_TIMEOUT_S) == 0
        rows = json.loads(_cli(root, env, "ls", "--json").stdout)
        assert len(rows) == 2 and all(not row["live"] for row in rows)
        assert (hub_state(wt_a) / "hub.db").is_file()
        assert (hub_state(wt_b) / "hub.db").is_file()
        idle = _cli(root, env, "down", "--all")
        assert idle.returncode == 0 and "No live hubs." in idle.stdout
    finally:
        for process in (hub_a, hub_b):
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_forgotten_hub_can_be_renamed_and_pinned(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """#159 r1-3/r1-4/r2-2: stolen name forces rename; --port pins with marker present."""

    root, env = repository
    wt_a, wt_c = tmp_path / "wt-a", tmp_path / "wt-c"
    _commit_and_add_worktrees(root, wt_a, wt_c)
    # A legacy hub (its own config.toml in the checkout) keeps its name only in
    # the registry; a new hub's name is also a directory under the worktree root.
    legacy_state_dir(wt_a).mkdir()
    (legacy_state_dir(wt_a) / "config.toml").write_text("", encoding="utf-8")
    hub_a = start(wt_a, env)
    hub_c: subprocess.Popen[str] | None = None
    try:
        a = await_hub(wt_a, hub_a)
        stop(wt_a, env, hub_a)
        assert _cli(root, env, "forget", "wt-a").returncode == 0
        # A sibling takes the freed name.
        hub_c = start(wt_c, env, "--name", "wt-a")
        assert await_hub(wt_c, hub_c)["name"] == "wt-a"
        # A plain up is refused naming the holder; an explicit --name renames,
        # and the forgotten port is released to first-free with a message.
        refused = _cli(wt_a, env, "up")
        assert refused.returncode == 1 and "'wt-a' is taken" in refused.stderr
        hub_a = start(wt_a, env, "--name", "wt-a2")
        renamed = await_hub(wt_a, hub_a)
        assert renamed["name"] == "wt-a2"
        out = await_hub_stdout(hub_a, "previously used port")
        assert f"previously used port {a['port']}" in out
        stop(wt_a, env, hub_a)
        # r2-2: forget again, then pin with --port while the marker is present:
        # it binds the pinned port, prints no release message, clears the marker.
        assert _cli(root, env, "forget", "wt-a2").returncode == 0
        marked = read_hub(wt_a)
        assert marked is not None and marked.get("released_port") is not None
        pinned = reserve_port_block(1)
        hub_a = start(wt_a, env, "--port", str(pinned))
        assert await_hub(wt_a, hub_a)["port"] == pinned
        stop(wt_a, env, hub_a)
        out = _hub_stdout(hub_a)
        assert "previously used port" not in out and "was released" not in out
        cleared = read_hub(wt_a)
        assert cleared is not None and cleared.get("released_port") is None
    finally:
        for checkout, process in ((wt_a, hub_a), (wt_c, hub_c)):
            if process is not None and process.poll() is None:
                stop(checkout, env, process)


def test_down_all_partial_failure_stops_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#159 r1-2: one malformed shutdown response is reported, not fatal to the loop."""

    operator_file = tmp_path / "operator-token"
    operator_file.write_text("operator-token")
    operator_file.chmod(0o600)
    monkeypatch.setattr(cli, "operator_token_path", lambda: operator_file)
    checkouts = []
    for name in ("one", "two"):
        checkout = tmp_path / name
        (checkout / ".robomate").mkdir(parents=True)
        (checkout / ".robomate" / "token").write_text("bearer-token")
        checkouts.append(checkout)
    entries = [
        {
            "hub_id": f"id-{name}",
            "name": name,
            "checkout": str(checkout),
            "url": f"http://127.0.0.1:{port}",
        }
        for name, checkout, port in zip(("one", "two"), checkouts, (8400, 8401), strict=True)
    ]
    monkeypatch.setattr(cli, "live_entries", lambda: entries)
    calls: list[str] = []

    def fake_rpc(
        url: str,
        token: str,
        method: str,
        *,
        operator_token: str | None = None,
        params: dict[str, object] | None = None,
    ) -> dict[str, object]:
        calls.append(url)
        assert method == "hub.shutdown"
        assert operator_token == "operator-token" and token == "bearer-token"
        if url.endswith(":8400"):
            raise ValueError("invalid JSON in response")
        return {"stopping": True}

    monkeypatch.setattr(cli, "_rpc", fake_rpc)
    with pytest.raises(RuntimeError, match="failed to stop 1 of 2"):
        cli._down_all(False)
    assert calls == [entry["url"] for entry in entries]
    out = capsys.readouterr().out
    assert "Failed to stop hub one" in out and "Stopping hub two" in out


def test_down_json_requires_all(repository: tuple[Path, dict[str, str]]) -> None:
    """#159 r1-7: down --json without --all is refused instead of ignored."""

    root, env = repository
    result = _cli(root, env, "down", "--json")
    assert result.returncode == 1 and "--json goes with --all" in result.stderr


def test_forget_one_lock_contention_skips_under_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#159 r2-1, #162: a held _hub_lock is a skip under --all, with an accurate message.

    Contention is detected by HubLockBusy type, not message text: the raised
    message deliberately lacks the old "already running/starting" wording.
    """

    from agent_hub_common.discovery import write_hub_json as _write_hub_json

    checkout = tmp_path / "wt-a"
    (checkout / ".robomate").mkdir(parents=True)
    _write_hub_json(
        legacy_state_dir(checkout),
        {
            "hub_id": "hid-a",
            "name": "wt-a",
            "url": "http://127.0.0.1:8420",
            "port": 8420,
            "pid": None,
        },
    )
    entry = {
        "hub_id": "hid-a",
        "name": "wt-a",
        "checkout": str(checkout),
        "url": "http://127.0.0.1:8420",
        "port": 8420,
        "live": False,
    }

    def locked(_state: Path) -> object:
        raise cli.HubLockBusy("test contention")

    monkeypatch.setattr(cli, "_hub_lock", locked)

    # The holder is live: --all skips it naming liveness; explicit mode raises.
    monkeypatch.setattr(cli, "hub_entries", lambda: [entry | {"live": True}])
    outcome = cli._forget_one(entry, forget_all=True, as_json=False)
    assert outcome == {
        "hub_id": "hid-a",
        "name": "wt-a",
        "forgotten": False,
        "reason": "hub wt-a is live at http://127.0.0.1:8420; stop it with robomate down first",
    }
    assert "Skipping hub wt-a is live" in capsys.readouterr().out
    with pytest.raises(RuntimeError, match="is live"):
        cli._forget_one(entry, forget_all=False, as_json=False)

    # The holder is only starting: the message says so, and --all still skips.
    monkeypatch.setattr(cli, "hub_entries", lambda: [entry | {"live": False}])
    outcome = cli._forget_one(entry, forget_all=True, as_json=True)
    assert outcome == {
        "hub_id": "hid-a",
        "name": "wt-a",
        "forgotten": False,
        "reason": "hub wt-a is starting; wait for robomate up to finish and try again",
    }
    with pytest.raises(RuntimeError, match="is starting"):
        cli._forget_one(entry, forget_all=False, as_json=False)


def test_forget_one_real_lock_contention_skips_under_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#162: holding the real _hub_lock makes _forget_one skip under --all."""

    from agent_hub_common.discovery import write_hub_json as _write_hub_json

    checkout = tmp_path / "wt-real"
    (checkout / ".robomate").mkdir(parents=True)
    _write_hub_json(
        legacy_state_dir(checkout),
        {
            "hub_id": "hid-real",
            "name": "wt-real",
            "url": "http://127.0.0.1:8420",
            "port": 8420,
            "pid": None,
        },
    )
    entry = {
        "hub_id": "hid-real",
        "name": "wt-real",
        "checkout": str(checkout),
        "url": "http://127.0.0.1:8420",
        "port": 8420,
        "live": False,
    }
    with cli._hub_lock(legacy_state_dir(checkout)):
        monkeypatch.setattr(cli, "hub_entries", lambda: [entry | {"live": True}])
        outcome = cli._forget_one(entry, forget_all=True, as_json=True)
        assert outcome == {
            "hub_id": "hid-real",
            "name": "wt-real",
            "forgotten": False,
            "reason": (
                "hub wt-real is live at http://127.0.0.1:8420; stop it with robomate down first"
            ),
        }
        with pytest.raises(RuntimeError, match="is live"):
            cli._forget_one(entry, forget_all=False, as_json=False)

        monkeypatch.setattr(cli, "hub_entries", lambda: [entry | {"live": False}])
        outcome = cli._forget_one(entry, forget_all=True, as_json=True)
        assert outcome == {
            "hub_id": "hid-real",
            "name": "wt-real",
            "forgotten": False,
            "reason": "hub wt-real is starting; wait for robomate up to finish and try again",
        }
        with pytest.raises(RuntimeError, match="is starting"):
            cli._forget_one(entry, forget_all=False, as_json=False)


def test_forget_one_body_registry_error_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#162: a RegistryError inside the locked body propagates, never a skip."""

    from agent_hub_common.discovery import write_hub_json as _write_hub_json
    from agent_hub_common.registry import RegistryError

    checkout = tmp_path / "wt-body"
    (checkout / ".robomate").mkdir(parents=True)
    _write_hub_json(
        legacy_state_dir(checkout),
        {
            "hub_id": "hid-body",
            "name": "wt-body",
            "url": "http://127.0.0.1:8420",
            "port": 8420,
            "pid": None,
        },
    )
    entry = {
        "hub_id": "hid-body",
        "name": "wt-body",
        "checkout": str(checkout),
        "url": "http://127.0.0.1:8420",
        "port": 8420,
        "live": False,
    }

    @contextmanager
    def _uncontended(_state: Path) -> Iterator[None]:
        yield

    monkeypatch.setattr(cli, "_hub_lock", _uncontended)

    def _boom() -> list[dict[str, Any]]:
        raise RegistryError("registry boom")

    monkeypatch.setattr(cli, "hub_entries", _boom)
    with pytest.raises(RegistryError, match="registry boom"):
        cli._forget_one(entry, forget_all=True, as_json=True)
    with pytest.raises(RegistryError, match="registry boom"):
        cli._forget_one(entry, forget_all=False, as_json=False)

    # A body RuntimeError carrying the old lock wording still propagates: only
    # lock acquisition is classified as contention.
    monkeypatch.setattr(cli, "hub_entries", lambda: [entry | {"live": False}])

    def _forget_boom(_hub_id: str) -> None:
        raise RuntimeError("hub already running at http://127.0.0.1:8420")

    monkeypatch.setattr(cli, "forget_entry", _forget_boom)
    with pytest.raises(RuntimeError, match="already running"):
        cli._forget_one(entry, forget_all=True, as_json=True)
    with pytest.raises(RuntimeError, match="already running"):
        cli._forget_one(entry, forget_all=False, as_json=False)


@contextmanager
def _mcp_worker_bridge(
    cwd: Path, env: dict[str, str], *extra_args: str
) -> Iterator[Callable[[str, dict[str, Any]], dict[str, Any]]]:
    """Run `robomate mcp` over stdio and yield a caller after the MCP handshake."""

    worker = subprocess.Popen(
        [CLI, "mcp", "--harness", "claude-code", *extra_args],
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    stdin, stdout = worker.stdin, worker.stdout
    assert stdin is not None and stdout is not None
    responses: queue.Queue[dict[str, Any]] = queue.Queue()

    def read() -> None:
        try:
            for line in stdout:
                responses.put(json.loads(line))
        except ValueError:
            pass  # stdout closed during shutdown

    reader = threading.Thread(target=read, daemon=True)
    reader.start()

    def send(payload: dict[str, Any]) -> None:
        stdin.write((json.dumps(payload) + "\n").encode())
        stdin.flush()

    def wait_id(req_id: int) -> dict[str, Any]:
        deadline = time.monotonic() + 30
        while True:
            try:
                response = responses.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise AssertionError(f"request {req_id} timed out") from None
            if response.get("id") == req_id:
                return response

    next_id = 2

    def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        nonlocal next_id
        req_id = next_id
        next_id += 1
        send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        return cast(dict[str, Any], wait_id(req_id)["result"])

    send(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        }
    )
    wait_id(1)
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    try:
        yield call
    finally:
        stdin.close()
        try:
            worker.wait(timeout=PROCESS_EXIT_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            worker.kill()
            worker.wait(timeout=PROCESS_EXIT_TIMEOUT_S)
        stdout.close()
        reader.join(timeout=10)


def test_unjoined_mcp_join_whoami_and_hub_selector(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """#238/#526: `robomate mcp` starts unjoined, guards tools, and binds via `join`."""

    root, env = repository
    outside = tmp_path / "outside"
    outside.mkdir()
    hub = start(root, env, "--name", "alpha")
    try:
        info = await_hub(root, hub)
        await_registry(env, lambda found: any(e.get("hub_id") == info["hub_id"] for e in found))
        worker_env = {
            key: value
            for key, value in env.items()
            if not key.startswith(("ROBOMATE_HUB_", "ROBOMATE_TOKEN")) and key != "AGENT_NAME"
        }

        # 1. Without the operator opt-in an unbound bridge refuses an
        #    agent-chosen hub= with the fail-closed text and no listing (#526).
        with _mcp_worker_bridge(outside, worker_env | {"AGENT_NAME": "bob"}) as call:
            whoami_before = call("whoami", {})
            assert not whoami_before.get("isError"), whoami_before
            before_body = json.loads(whoami_before["content"][0]["text"])
            assert before_body["joined"] is False and before_body["hub"] is None
            # An unbound bridge fails closed: no hub names, URLs or hub= hint (#511).
            assert "this robomate bridge has no hub" in before_body["discovery_error"]
            assert "report blocked" in before_body["discovery_error"]
            assert str(info["url"]) not in before_body["discovery_error"]
            assert str(info["hub_id"]) not in before_body["discovery_error"]
            assert "Live hubs:" not in before_body["discovery_error"]
            assert "hub=" not in before_body["discovery_error"]

            # 2. await_assignment before join fails naming join
            guarded = call("await_assignment", {})
            assert guarded.get("isError") is True
            assert "join" in guarded["content"][0]["text"]

            # 3. An agent-chosen registered hub is refused without the opt-in.
            refused = call(
                "join",
                {"role": "implementer", "name": "bob", "hub": str(info["name"])},
            )
            assert refused.get("isError") is True
            refused_text = refused["content"][0]["text"]
            assert "this robomate bridge has no hub" in refused_text
            assert "report blocked" in refused_text
            assert "hub=" not in refused_text
            assert str(info["name"]) not in refused_text
            assert str(info["url"]) not in refused_text
            assert str(info["hub_id"]) not in refused_text
            assert "Live hubs:" not in refused_text

        # 4. The operator opt-in in the MCP entry keeps the hub= route.
        with _mcp_worker_bridge(outside, worker_env, "--allow-hub-selection") as call:
            # An unknown selector still lists live hubs for the operator.
            bad_hub = call(
                "join",
                {"role": "implementer", "name": "bob", "hub": "no-such-hub"},
            )
            assert bad_hub.get("isError") is True
            assert str(info["name"]) in bad_hub["content"][0]["text"]

            # join with hub=<name> succeeds and records install harness source
            joined = call(
                "join",
                {
                    "role": "implementer",
                    "name": "bob",
                    "hub": str(info["name"]),
                    "model": "claude-opus-4-7",
                    "effort": "high",
                },
            )
            assert not joined.get("isError"), joined
            joined_body = json.loads(joined["content"][0]["text"])
            assert joined_body["status"] == "registered"
            assert joined_body["agent"] == "bob"
            assert joined_body["role"] == "implementer"
            assert joined_body["profile"]["harness"] == "claude-code"
            assert joined_body["profile"]["harness_source"] == "install"
            assert joined_body["profile"]["model"] == "claude-opus-4-7"
            assert joined_body["profile"]["effort"] == "high"
            assert joined_body["hub"]["name"] == info["name"]
            assert "workspace_path" in joined_body

            # 5. whoami after join reflects hub state
            whoami_after = call("whoami", {})
            assert not whoami_after.get("isError"), whoami_after
            after_body = json.loads(whoami_after["content"][0]["text"])
            assert after_body["joined"] is True
            assert after_body["name"] == info["name"]
            assert after_body["agent_name"] == "bob"
            assert after_body["role"] == "implementer"
            assert after_body["hub"] == info["url"]

        stop(root, env, hub)
    finally:
        if hub.poll() is None:
            hub.terminate()
            hub.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


@pytest.mark.parametrize("parent_encoding", ["cp437", "cp1252"])
def test_cli_capture_uses_utf8_independent_of_parent_code_page(
    monkeypatch: pytest.MonkeyPatch, parent_encoding: str
) -> None:
    monkeypatch.setenv("PYTHONIOENCODING", parent_encoding)
    result = _run_cli(
        [sys.executable, "-c", "print('Workflow: active \u2014 issue')"],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "Workflow: active \u2014 issue\n"


def test_cli_timeout_reports_elapsed_and_partial_output(monkeypatch: pytest.MonkeyPatch) -> None:
    def timed_out(argv: list[str], **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"], b"partial out", b"partial err")

    monkeypatch.setattr(subprocess, "run", timed_out)
    with pytest.raises(AssertionError, match="timed out after") as caught:
        _run_cli([CLI, "status"], text=True, capture_output=True)
    message = str(caught.value)
    assert f"budget {CLI_COMMAND_TIMEOUT_S:g}s" in message
    assert "partial out" in message and "partial err" in message


@pytest.mark.parametrize("encoding", ["cp437", "cp1252"])
def test_status_redirected_oem_output_escapes_unencodable_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, encoding: str
) -> None:
    status: dict[str, Any] = {
        "repo_root": str(tmp_path),
        "url": "http://hub.test",
        "origin": "o/r",
        "forge": "github",
        "default_branch": "main",
        "workflow": {
            "status": "active",
            "headline": "Build \u0101",
        },
        "orchestrator": None,
        "agents": [],
        "tasks": [],
        "pending_questions": 0,
    }
    monkeypatch.setattr(
        cli, "find_hub", lambda *args, **kwargs: HubEndpoint("http://hub.test", "t")
    )
    monkeypatch.setattr(cli, "_rpc", lambda *args, **kwargs: status)
    with io.BytesIO() as buffer, io.TextIOWrapper(buffer, encoding=encoding) as stdout:
        monkeypatch.setattr(sys, "stdout", stdout)
        cli._status(False, None)
        stdout.flush()
        output = buffer.getvalue().decode(encoding)
        assert "Build \\u0101" in output
        assert (
            "Workflow: active \\u2014" if encoding == "cp437" else "Workflow: active —"
        ) in output


def test_up_refuses_disallowed_config_layer_keys(
    repository: tuple[Path, dict[str, str]],
) -> None:
    root, env = repository
    hub_cfg = root / ".robomate" / "config.toml"
    hub_cfg.parent.mkdir(parents=True, exist_ok=True)
    hub_cfg.write_text('worktree_root = "/srv/not-allowed-in-hub"\n', encoding="utf-8")

    res = _run_cli([CLI, "up"], cwd=root, env=env, text=True, capture_output=True)
    assert res.returncode == 1
    assert str(hub_cfg) in res.stderr
    assert "worktree_root" in res.stderr
    assert read_hub(root) is None

    hub_cfg.unlink()
    user_base = Path(env["APPDATA"] if sys.platform == "win32" else env["XDG_CONFIG_HOME"])
    user_cfg = user_base / "robomate" / "config.toml"
    user_cfg.parent.mkdir(parents=True, exist_ok=True)
    user_cfg.write_text("nits_issue = 4\n", encoding="utf-8")

    res_user = _run_cli([CLI, "up"], cwd=root, env=env, text=True, capture_output=True)
    assert res_user.returncode == 1
    assert str(user_cfg) in res_user.stderr
    assert "nits_issue" in res_user.stderr
    assert read_hub(root) is None


def test_up_honours_legacy_forge_in_robomate_config_toml_with_warning(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, env = repository
    subprocess.run(
        ["git", "remote", "set-url", "origin", "git@gl-legacy.corp.example:team/repo.git"],
        cwd=root,
        check=True,
    )
    legacy_cfg = root / ".robomate" / "config.toml"
    legacy_cfg.parent.mkdir(parents=True, exist_ok=True)
    legacy_cfg.write_text(
        '[forge]\ngitlab_hosts = ["gl-legacy.corp.example"]\n',
        encoding="utf-8",
    )

    repo = resolve_repository(root)
    assert repo.forge == "gitlab"

    async def fake_gitlab_preflight(_origin: str) -> list[Any]:
        return []

    async def fake_serve_http(
        _settings: Any, _sockets: list[socket.socket], _info: dict[str, Any], started: Any
    ) -> None:
        started()
        for sock in _sockets:
            sock.close()

    monkeypatch.setattr(cli, "gitlab_preflight", fake_gitlab_preflight)
    monkeypatch.setattr(cli, "serve_http", fake_serve_http)
    for key, val in env.items():
        monkeypatch.setenv(key, val)

    args = argparse.Namespace(
        forge=None,
        name=None,
        bind="127.0.0.1",
        public_url=None,
        port=None,
        no_call_accounting=False,
    )
    buffer = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buffer)
    try:
        anyio.run(cli._run_up, args, repo, _legacy_placement(root))
        out = buffer.getvalue()
        assert out.count("Warning:") == 1
        assert str(legacy_cfg) in out
        assert str(repo.git_common_dir / "robomate" / "config.toml") in out
        info = read_hub(root)
        assert info is not None
        assert info["forge"] == "gitlab"
    finally:
        # The in-process `_run_up` configures the hub's shared logging (#652)
        # on the test's root logger; remove it before the next test logs.
        clear_hub_logging()


def test_submit_parses_policy_toml_values() -> None:
    """M2 Step 4: `--policy k=v` uses TOML typing (int, bool, bare auto/squash)."""

    import robomate.cli as cli_mod

    assert cli_mod._parse_policy_override("max_review_rounds=5") == ("max_review_rounds", 5)
    assert cli_mod._parse_policy_override("allow_no_ci=true") == ("allow_no_ci", True)
    assert cli_mod._parse_policy_override("allow_no_ci=auto") == ("allow_no_ci", "auto")
    assert cli_mod._parse_policy_override("merge_method=squash") == ("merge_method", "squash")
    with pytest.raises(ValueError, match="k=v"):
        cli_mod._parse_policy_override("max_review_rounds")


def test_submit_over_cap_refused_through_main_with_cap_and_nothing_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M2 Step 4 (#10): over-cap refused via main() with cap in message, nothing queued."""

    import robomate.cli as cli_mod
    from agent_hub_common import MAX_STATEMENT_BYTES

    big = tmp_path / "big.md"
    big.write_bytes(b"x" * (MAX_STATEMENT_BYTES + 1))
    called: list[str] = []

    def _fail_rpc(*a: object, **k: object) -> dict[str, object]:
        called.append("rpc")
        return {}

    monkeypatch.setattr(cli_mod, "_rpc", _fail_rpc)
    monkeypatch.setattr(
        cli_mod,
        "_connect",
        lambda selector=None: (type("E", (), {"url": "http://x", "token": "t"})(), None),
    )
    monkeypatch.setattr(cli_mod, "read_token_file", lambda *a, **k: "operator-token")
    import argparse

    args = argparse.Namespace(file=str(big), issue=None, policy=[], hub=None)
    with pytest.raises(ValueError) as exc_info:
        cli_mod._submit(args.file, args.issue, args.policy, args.hub)
    assert str(MAX_STATEMENT_BYTES) in str(exc_info.value)
    assert "Shorten" in str(exc_info.value) or "shorten" in str(exc_info.value).lower()
    assert called == []


def test_submit_renders_issue_and_takes_policy(tmp_path: Path) -> None:
    """M2 Step 4: `--issue N` renders one-issue statement; `--policy` passes through."""

    import robomate.cli as cli_mod

    text = cli_mod._render_issue_statement(42, "git@github.com:example/repo.git", "github")
    assert "example/repo#42" in text and "pull request" in text
    gl = cli_mod._render_issue_statement(7, "git@gitlab-box.local:grp/proj.git", "gitlab")
    assert "merge request" in gl


def test_submit_uses_deadline_above_worst_case_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """r1-1: `hub.submit` preflight (up to ~150 s) needs a client deadline above 15 s."""

    import robomate.cli as cli_mod

    sow = tmp_path / "sow.md"
    sow.write_text("Do work\n", encoding="utf-8")
    seen: dict[str, object] = {}

    def _capture_rpc(
        url: object,
        token: object,
        method: object,
        *,
        operator_token: object = None,
        params: object = None,
        timeout: object = None,
    ) -> dict[str, object]:
        seen["timeout"] = timeout
        seen["method"] = method
        return {"statement_sha256": "s" * 64, "status": "queued", "run_id": "r1"}

    monkeypatch.setattr(cli_mod, "_rpc", _capture_rpc)
    monkeypatch.setattr(
        cli_mod,
        "_connect",
        lambda selector=None: (type("E", (), {"url": "http://x", "token": "t"})(), None),
    )
    monkeypatch.setattr(cli_mod, "read_token_file", lambda *a, **k: "operator-token")
    cli_mod._submit(str(sow), None, [], None)
    assert seen["method"] == "hub.submit"
    assert seen["timeout"] == cli_mod._SUBMIT_RPC_TIMEOUT_S
    assert cli_mod._SUBMIT_RPC_TIMEOUT_S > 5 * 30


def test_submit_file_and_issue_are_mutually_exclusive(tmp_path: Path) -> None:
    """r1-3: `submit FILE --issue N` must not silently drop `--issue`."""

    import robomate.cli as cli_mod

    sow = tmp_path / "sow.md"
    sow.write_text("Do work\n", encoding="utf-8")
    with pytest.raises(ValueError, match="mutually exclusive"):
        cli_mod._submit(str(sow), 42, [], None)


# -- M2 Step 6: state and token beside the agent worktrees, bindings, relocate ---


def _seed_legacy_hub(
    root: Path, env: dict[str, str], port: int, name: str | None = None
) -> dict[str, Any]:
    """The state a hub left in the checkout before Step 6, with its token and registry entry."""

    legacy: dict[str, Any] = {
        "repo_root": str(root),
        "origin": "git@github.com:example/repo.git",
        "forge": "github",
        "default_branch": "main",
        "url": f"http://127.0.0.1:{port}",
        "port": port,
        "pid": None,
        "started_at": None,
        "robomate_version": "0.1.0",
        "hub_id": "legacy-id",
    }
    if name is not None:
        legacy["name"] = name
    write_hub_json(legacy_state_dir(root), legacy)
    token = legacy_state_dir(root) / "token"
    token.write_text("legacy-token\n")
    token.chmod(0o600)
    register({k: legacy[k] for k in ("repo_root", "url", "hub_id")} | {"pid": 999999}, env)
    return legacy


def test_a_new_hub_from_a_linked_worktree_survives_the_worktree(
    repository: tuple[Path, dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Spec §4: state outside every checkout outlives `git worktree remove`."""

    root, env = repository
    wt_a = tmp_path / "wt-a"
    _commit_and_add_worktrees(root, wt_a)
    process = start(wt_a, env)
    try:
        info = await_hub(wt_a, process)
        state, token = hub_state(wt_a), hub_token(wt_a)
        namespace = tmp_path / "repo.robomate" / "wt-a"
        assert (state, token) == (namespace / "state", namespace / "token" / "token")
        assert not (wt_a / ".robomate").exists()
        stop(wt_a, env, process)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)

    # The binding is the worktree's own, so removing the worktree removes it.
    owner = read_binding(checkout_git_dir(wt_a))
    assert owner is not None and (owner.role, owner.state_dir, owner.token_file) == (
        "owner",
        state,
        token,
    )
    subprocess.run(
        ["git", "worktree", "remove", str(wt_a)], cwd=root, check=True, capture_output=True
    )
    assert not wt_a.exists()
    assert (state / "hub.db").is_file() and (state / "hub.json").is_file() and token.is_file()
    assert not (state / "token").exists()  # state/ holds no token

    listing = _inproc_cli(monkeypatch, capsys, root, env, "ls", "--json")
    row = next(row for row in json.loads(listing.stdout) if row["name"] == "wt-a")
    assert (row["live"], row["hub_id"], row["state_dir"]) == (False, info["hub_id"], str(state))
    selected = _inproc_cli(monkeypatch, capsys, root, env, "status", "--hub", "wt-a", "--json")
    assert selected.returncode == 1  # stopped, but its state is reached
    report = json.loads(selected.stdout)
    assert (report["running"], report["state_dir"]) == (False, str(state))
    assert report["token_file"] == str(token)
    # The main checkout owns no hub: it does not attach to the survivor.
    refused = _inproc_cli(monkeypatch, capsys, root, env, "status")
    assert refused.returncode == 1 and "no hub is recorded for checkout" in refused.stderr
    assert "wt-a" not in refused.stdout
    # A new worktree of the same name finds the name taken, not the old hub.
    again = tmp_path / "again" / "wt-a"
    again.parent.mkdir()
    subprocess.run(
        ["git", "worktree", "add", "-b", "wt-a-again", str(again)],
        cwd=root,
        check=True,
        capture_output=True,
    )
    taken = _cli(again, env, "up")
    assert taken.returncode == 1 and "'wt-a' is taken" in taken.stderr
    assert read_binding(checkout_git_dir(again)) is None


def test_a_legacy_hub_starts_in_place_and_relocate_moves_it(
    repository: tuple[Path, dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, env = repository
    port = reserve_port_block(1)
    _seed_legacy_hub(root, env, port)
    (legacy_state_dir(root) / "extra-report.md").write_text("kept\n")
    _commit_and_add_worktrees(root, tmp_path / "wt-bob")
    wt_bob = tmp_path / "wt-bob"
    process = start(root, env)
    try:
        info = await_hub(root, process)
        assert (info["hub_id"], info["port"], info["name"]) == ("legacy-id", port, "repo")
        # Run in place: same state, same token, and a binding that says so.
        legacy = legacy_state_dir(root)
        assert hub_state(root) == legacy and hub_token(root) == legacy / "token"
        assert (legacy / "token").read_text() == "legacy-token\n"
        owner = read_binding(checkout_git_dir(root))
        assert owner is not None
        assert (owner.role, owner.hub_id, owner.name) == ("owner", "legacy-id", "repo")
        assert (owner.state_dir, owner.token_file) == (legacy, legacy / "token")
        assert not (tmp_path / "repo.robomate").exists()
        # Step 7 writes agent bindings; this test writes one by hand.
        write_binding(
            checkout_git_dir(wt_bob),
            Binding("agent", "legacy-id", "repo", root, legacy, legacy / "token", agent="bob"),
        )
        # Relocation is for a stopped hub.
        refused = _cli(root, env, "relocate")
        assert refused.returncode == 1 and "is running" in refused.stderr
        assert (legacy / "hub.db").is_file()
        stop(root, env, process)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)

    relocated = _cli(root, env, "relocate")
    assert relocated.returncode == 0, relocated.stderr
    namespace = tmp_path / "repo.robomate" / "repo"
    state, token = namespace / "state", namespace / "token" / "token"
    assert f"State: {state}" in relocated.stdout and f"Token: {token}" in relocated.stdout
    assert "Bindings rewritten: 2" in relocated.stdout
    # The old location keeps a pointer in place of the files; the old token is gone.
    assert [path.name for path in legacy_state_dir(root).iterdir()] == ["relocated"]
    assert str(state) in (legacy_state_dir(root) / "relocated").read_text()
    assert not (legacy_state_dir(root) / "token").exists()
    assert token.read_text() == "legacy-token\n"
    assert (state / "extra-report.md").read_text() == "kept\n"
    assert not (state / "token").exists() and not (state / "up.lock").exists()
    if sys.platform != "win32":
        assert token.stat().st_mode & 0o777 == 0o600
        assert token.parent.stat().st_mode & 0o777 == 0o700
        assert state.stat().st_mode & 0o777 == 0o700
    assert json.loads((state / "hub.json").read_text())["hub_id"] == "legacy-id"
    # Both bindings and the registry entry point there.
    for checkout, role in ((root, "owner"), (wt_bob, "agent")):
        binding = read_binding(checkout_git_dir(checkout))
        assert binding is not None and binding.role == role
        assert (binding.state_dir, binding.token_file) == (state, token)
    assert (read_binding(checkout_git_dir(wt_bob)) or owner).agent == "bob"
    entry = next(
        e for e in json.loads(registry_path(env).read_text()) if e["hub_id"] == "legacy-id"
    )
    assert (entry["state_dir"], entry["token_file"]) == (str(state), str(token))
    again = _cli(root, env, "relocate")
    assert again.returncode == 1 and "already keeps its state" in again.stderr

    # The same hub serves from the new location, with the same port and token.
    process = start(root, env)
    try:
        restarted = await_hub(root, process)
        assert (restarted["hub_id"], restarted["port"]) == ("legacy-id", port)
        assert hub_state(root) == state
        status = _inproc_cli(monkeypatch, capsys, root, env, "status", "--json")
        assert status.returncode == 0, status.stderr
        assert json.loads(status.stdout)["state_dir"] == str(state)
        # The agent's worktree follows its binding to the relocated hub.
        agent = _inproc_cli(monkeypatch, capsys, wt_bob, env, "status")
        assert agent.returncode == 0, agent.stderr
        assert f"Checkout: {root}" in agent.stdout and f"State: {state}" in agent.stdout
        stop(root, env, process)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_relocate_refuses_what_it_cannot_move_and_leaves_the_hub_where_it_is(
    repository: tuple[Path, dict[str, str]],
) -> None:
    root, env = repository
    _seed_legacy_hub(root, env, reserve_port_block(1))
    # relocate needs the operator credential, which only `up` has created so far.
    missing = _cli(root, env, "relocate")
    assert missing.returncode == 1 and "operator token" in missing.stderr
    operator = registry_path(env).with_name("operator-token")
    operator.parent.mkdir(parents=True, exist_ok=True)
    operator.write_text("operator-token\n")
    operator.chmod(0o600)

    # A hub that has never run under checkout scope has no name to place it by;
    # the first `up` records one.
    unnamed = _cli(root, env, "relocate")
    assert unnamed.returncode == 1 and "has no name yet" in unnamed.stderr
    named = json.loads((legacy_state_dir(root) / "hub.json").read_text()) | {"name": "repo"}
    write_hub_json(legacy_state_dir(root), named)

    # A hub's own config may not hold [forge] (spec §4); nothing is rewritten for the operator.
    config = legacy_state_dir(root) / "config.toml"
    config.write_text('[forge]\ngitlab_hosts = ["gl.example"]\n', encoding="utf-8")
    refused = _cli(root, env, "relocate")
    assert refused.returncode == 1
    assert "[forge]" in refused.stderr and str(root / ".git" / "robomate" / "config.toml") in (
        refused.stderr
    )
    config.unlink()

    # The hub's name must be free as a directory under the worktree root.
    worktree_root = root.parent / "repo.robomate"
    (worktree_root / "repo").mkdir(parents=True)
    (worktree_root / "repo" / "hub.db").write_text("someone else's")
    (worktree_root / "robomate-root.json").write_text(
        json.dumps({"git_common_dir": str(root / ".git")}), encoding="utf-8"
    )
    taken = _cli(root, env, "relocate")
    assert taken.returncode == 1 and "already exists under the worktree root" in taken.stderr
    # A root that belongs to another repository is not this hub's to use either.
    (worktree_root / "robomate-root.json").write_text(
        json.dumps({"git_common_dir": str(root.parent / "elsewhere" / ".git")}), encoding="utf-8"
    )
    foreign = _cli(root, env, "relocate")
    assert foreign.returncode == 1 and "belongs to the repository" in foreign.stderr

    # Nothing was moved by any refusal.
    assert (legacy_state_dir(root) / "token").read_text() == "legacy-token\n"
    assert not any(worktree_root.glob("*/token"))
    assert read_binding(checkout_git_dir(root)) is None


def test_up_is_refused_in_a_checkout_bound_as_an_agent(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    root, env = repository
    wt_bob = tmp_path / "wt-bob"
    _commit_and_add_worktrees(root, wt_bob)
    write_binding(
        checkout_git_dir(wt_bob),
        Binding("agent", "hid", "team", root, tmp_path / "s", tmp_path / "t", agent="bob"),
    )
    refused = _cli(wt_bob, env, "up")
    assert refused.returncode == 1
    assert "bound to hub team as agent 'bob'" in refused.stderr and str(root) in refused.stderr
    assert not (tmp_path / "repo.robomate").exists() and not (wt_bob / ".robomate").exists()
    assert read_binding(checkout_git_dir(wt_bob)) is not None  # left as it was


def test_up_is_refused_in_a_manager_created_agent_worktree(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """M2 Step 7a (#244): a join-created worktree (with workspace_id) refuses up.

    The binding carries the worktree's workspace identity (spec §6); `up`
    names the hub, and `git worktree list --porcelain` shows the worktree
    locked with the hub's reason (the isolated-smoke shape).
    """

    from agent_hub.worktrees import WorktreeManager, worktree_lock_reason
    from agent_hub_common.config_layers import load_config_layers
    from agent_hub_common.discovery import claim_worktree_root

    root, env = repository
    repo = resolve_repository(root)
    layered = load_config_layers(git_common_dir=repo.git_common_dir)
    assert layered.worktree_root is not None
    claim_worktree_root(layered.worktree_root, repo.git_common_dir)
    state = layered.worktree_root / "team" / "state"
    token = layered.worktree_root / "team" / "token" / "token"
    state.mkdir(parents=True, exist_ok=True)
    token.parent.mkdir(parents=True, exist_ok=True)
    manager = WorktreeManager(
        hub_id="hid-team",
        hub_name="team",
        checkout=repo.root,
        git_common_dir=repo.git_common_dir,
        default_branch=repo.default_branch,
        worktree_root=layered.worktree_root,
        state_dir=state,
        token_file=token,
    )
    # The repository fixture now has a commit and origin/main (for worktree add).
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    path, workspace_id = manager.ensure("bob")
    assert len(workspace_id) == 64
    refused = _cli(path, env, "up")
    assert refused.returncode == 1
    assert "bound to hub team as agent 'bob'" in refused.stderr
    listing = subprocess.run(
        ["git", f"--git-dir={repo.git_common_dir}", "worktree", "list", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    # `git worktree list --porcelain` prints forward slashes even on Windows.
    assert f"worktree {path.as_posix()}" in listing
    assert worktree_lock_reason("team") in listing


def test_a_worktree_root_of_another_repository_is_refused_by_up(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """Two repositories named `repo` share one `<repo>.robomate` under a user-level root."""

    root_a, env = repository
    shared = tmp_path / "shared"
    config = Path(env["APPDATA"] if sys.platform == "win32" else env["XDG_CONFIG_HOME"])
    (config / "robomate").mkdir(parents=True)
    (config / "robomate" / "config.toml").write_text(
        f"worktree_root = {json.dumps(str(shared))}\n", encoding="utf-8"
    )
    root_b = tmp_path / "other" / "repo"
    root_b.parent.mkdir()
    init_checkout(root_b)
    process = start(root_a, env)
    try:
        await_hub(root_a, process)
        assert hub_state(root_a) == shared / "repo.robomate" / "repo" / "state"
        refused = _cli(root_b, env, "up", "--name", "second")
        assert refused.returncode == 1
        assert f"belongs to the repository {root_a / '.git'}" in refused.stderr
        assert str(root_b / ".git" / "robomate" / "config.toml") in refused.stderr
        assert read_binding(checkout_git_dir(root_b)) is None
        assert not (shared / "repo.robomate" / "second").exists()
        stop(root_a, env, process)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_a_forgotten_new_hub_keeps_its_name_taken_by_its_directory(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """Spec §4 (operator decision Q2 on #243): forget frees a new hub's port, not its name.

    Its state still occupies `<worktree_root>/<hub>/`, the directory a sibling of
    that name would need. Only a legacy hub's name is freed by `forget`
    (test_forgotten_hub_can_be_renamed_and_pinned).
    """

    root, env = repository
    wt_a, wt_b = tmp_path / "wt-a", tmp_path / "wt-b"
    _commit_and_add_worktrees(root, wt_a, wt_b)
    namespace = tmp_path / "repo.robomate" / "wt-a"
    hub_a = start(wt_a, env)
    try:
        first = await_hub(wt_a, hub_a)
        stop(wt_a, env, hub_a)
        forgotten = _cli(root, env, "forget", "wt-a", "--json")
        assert forgotten.returncode == 0, forgotten.stderr
        [outcome] = json.loads(forgotten.stdout)
        assert (outcome["forgotten"], outcome["name_released"]) == (True, False)
        assert outcome["state_dir"] == str(namespace / "state")
        assert not any(
            row["name"] == "wt-a" for row in json.loads(_cli(root, env, "ls", "--json").stdout)
        )
        # A sibling cannot take the name: the forgotten hub's state holds the directory.
        taken = _cli(wt_b, env, "up", "--name", "wt-a")
        assert taken.returncode == 1 and "'wt-a' is taken" in taken.stderr
        assert (namespace / "state" / "hub.db").is_file()
        assert read_binding(checkout_git_dir(wt_b)) is None
        # The forgotten hub itself comes back under its name, from its own state.
        hub_a = start(wt_a, env)
        again = await_hub(wt_a, hub_a)
        assert (again["hub_id"], again["name"]) == (first["hub_id"], "wt-a")
        assert hub_state(wt_a) == namespace / "state"
        stop(wt_a, env, hub_a)
    finally:
        if hub_a.poll() is None:
            stop(wt_a, env, hub_a)


def test_workspace_creates_ahead_of_join_and_reuses(
    repository: tuple[Path, dict[str, str]],
) -> None:
    """M2 Step 7b (#314): `robomate workspace bob` creates ahead of join with lock/binding."""

    from agent_hub.worktrees import worktree_lock_reason

    root, env = repository
    process = start(root, env)
    try:
        info = await_hub(root, process)
        name = str(info["name"])
        # Without the operator credential the hub is never asked.
        no_token = {**env, "ROBOMATE_OPERATOR_TOKEN_FILE": str(root / "absent-token")}
        refused = _cli(root, no_token, "workspace", "bob")
        assert refused.returncode == 1 and "operator token" in refused.stderr

        first = _cli(root, env, "workspace", "bob")
        assert first.returncode == 0, first.stderr
        expected = tmp_path_worktree_root(root) / name / "bob"
        assert first.stdout.strip() == str(expected)
        assert expected.is_dir()
        binding = read_binding(checkout_git_dir(expected))
        assert binding is not None and binding.role == "agent" and binding.agent == "bob"
        listing = subprocess.run(
            ["git", f"--git-dir={root / '.git'}", "worktree", "list", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert f"worktree {expected.as_posix()}" in listing
        assert worktree_lock_reason(name) in listing

        # A second call reuses the same worktree.
        second = _cli(root, env, "workspace", "bob")
        assert second.returncode == 0, second.stderr
        assert second.stdout.strip() == str(expected)

        # Reserved names are refused.
        for reserved in ("state", "token"):
            bad = _cli(root, env, "workspace", reserved)
            assert bad.returncode == 1 and "reserved" in bad.stderr
    finally:
        if process.poll() is None:
            stop(root, env, process)


def tmp_path_worktree_root(root: Path) -> Path:
    """Default `<parent>/<repo>.robomate/` for the repository fixture."""

    return root.parent / f"{root.name}.robomate"


def test_up_with_agents_creates_worktrees_ahead_of_join(
    repository: tuple[Path, dict[str, str]],
) -> None:
    """M2 Step 7b (#314): `robomate up --agents bob,charlie` prints each path."""

    import uuid

    import httpx
    from agent_hub.worktrees import worktree_lock_reason
    from agent_hub_common import SCHEMA_VERSION, MetaKeys

    root, env = repository
    process = start(root, env, "--agents", "bob,charlie")
    try:
        info = await_hub(root, process)
        name = str(info["name"])
        out = _hub_stdout(process)
        # Each worktree path is printed for the operator to start the harness in.
        for agent in ("bob", "charlie"):
            expected = tmp_path_worktree_root(root) / name / agent
            assert str(expected) in out, out
            assert expected.is_dir()
            binding = read_binding(checkout_git_dir(expected))
            assert binding is not None and binding.agent == agent
        listing = subprocess.run(
            ["git", f"--git-dir={root / '.git'}", "worktree", "list", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert worktree_lock_reason(name) in listing

        # A later join reuses the `up --agents` worktree (r1-3a): same path.
        token = hub_token(root).read_text(encoding="utf-8").strip()
        url = str(info["url"])
        expected_bob = tmp_path_worktree_root(root) / name / "bob"
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "message/send",
            "params": {
                "message": {
                    "messageId": uuid.uuid4().hex,
                    "role": "user",
                    "parts": [{"kind": "text", "text": "READY"}],
                    "metadata": {
                        MetaKeys.AGENT: "bob",
                        MetaKeys.STANDING_ROLE: "implementer",
                        MetaKeys.TAKEOVER: False,
                        MetaKeys.CAPABILITIES: ["python"],
                        MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
                        MetaKeys.OPERATION_ID: uuid.uuid4().hex,
                        MetaKeys.WORKER_INSTANCE_ID: "bob-up-agents",
                        MetaKeys.WORKSPACE_EXPLICIT: False,
                        MetaKeys.WORKSPACE_PATH: str(root),
                    },
                }
            },
        }
        with httpx.Client(
            base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=LIVENESS_S
        ) as live:
            response = live.post("/a2a", json=payload)
        assert response.status_code == 200, response.text
        meta = response.json()["result"].get("metadata") or {}
        assert meta.get(MetaKeys.WORKSPACE_PATH) == str(expected_bob)
        assert meta.get(MetaKeys.WORKSPACE_KIND) == "worktree"
    finally:
        if process.poll() is None:
            stop(root, env, process)


def test_up_with_agents_partway_failure_leaves_reusable_worktrees(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#347: an `up --agents` failing partway leaves reusable, correctly bound worktrees.

    PR #345 (r1-2) moved worktree creation after `hub.json`, the owner
    binding, the registry name claim and the port bind (`_run_up`), so a
    failed `up` never leaves locked worktrees bound to an unrecorded
    `hub_id`. This pins the failure that ordering exists for, as checked by
    hand on the issue: a plain directory blocking charlie's path fails the
    `up` after bob's worktree was created, and the next `up --agents` reuses
    it, with a later join of bob reusing it again.
    """

    import uuid

    import httpx
    from agent_hub.worktrees import worktree_lock_reason
    from agent_hub_common import SCHEMA_VERSION, MetaKeys

    root, env = repository
    worktree_root = tmp_path_worktree_root(root)

    # A first plain up/down records the hub's identity, worktree root and
    # owner binding, so the blocked up has a hub_id to reuse.
    first = start(root, env)
    try:
        await_hub(root, first)
    finally:
        stop(root, env, first)
    stopped = read_hub(root)
    assert stopped is not None and stopped["pid"] is None
    hub_id = str(stopped["hub_id"])
    name = str(stopped["name"])

    blocked = worktree_root / name / "charlie"
    blocked.mkdir(parents=True)
    (blocked / "placeholder").write_text("not a worktree", encoding="utf-8")

    failed = start(root, env, "--agents", "bob,charlie")
    try:
        wait_until_sync(lambda: failed.poll() is not None, "the blocked `up --agents` exits")
    finally:
        # If a regression made this `up` serve, the wait above times out and
        # the hub would outlive the test (#145): stop it.
        if failed.poll() is None:
            stop(root, env, failed)
    printed = _hub_stdout(failed)
    err = _hub_stderr(failed)
    assert failed.returncode == 1, err
    bob = worktree_root / name / "bob"
    # bob's path was printed before charlie's path was refused.
    assert str(bob) in printed, printed
    assert (
        f"agent path {blocked} exists but is not a worktree of this repository; "
        "move it away before joining"
    ) in err, err
    # No hub is serving: the recorded identity stays without a live pid.
    after_failure = read_hub(root)
    assert after_failure is not None and after_failure["pid"] is None
    status = _inproc_cli(monkeypatch, capsys, root, env, "status")
    assert status.returncode == 1
    assert f"Hub {name} ({root}): not running" in status.stdout, status.stdout
    # bob's worktree exists, detached and locked with the hub's reason, and
    # its binding names the recorded hub_id.
    listing = subprocess.run(
        ["git", f"--git-dir={root / '.git'}", "worktree", "list", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    blocks = {
        block.splitlines()[0].removeprefix("worktree "): block
        for block in listing.split("\n\n")
        if block.startswith("worktree ")
    }
    bob_block = blocks.get(bob.as_posix())
    assert bob_block is not None, listing
    assert f"locked {worktree_lock_reason(name)}" in bob_block, bob_block
    assert "branch " not in bob_block, bob_block  # detached at origin/<default>
    binding = read_binding(checkout_git_dir(bob))
    assert binding is not None and binding.role == "agent" and binding.agent == "bob"
    assert binding.hub_id == after_failure["hub_id"]
    workspace_id = binding.workspace_id
    assert workspace_id is not None

    # With the blocker removed, the next `up --agents` starts: it reuses bob's
    # worktree, with the same binding, and creates charlie's.
    (blocked / "placeholder").unlink()
    blocked.rmdir()
    second = start(root, env, "--agents", "bob,charlie")
    try:
        info = await_hub(root, second)
        assert str(info["hub_id"]) == hub_id
        out = _hub_stdout(second)
        charlie = worktree_root / name / "charlie"
        for path in (bob, charlie):
            assert str(path) in out, out
        assert charlie.is_dir()
        charlie_binding = read_binding(checkout_git_dir(charlie))
        assert (
            charlie_binding is not None
            and charlie_binding.role == "agent"
            and charlie_binding.agent == "charlie"
            and charlie_binding.hub_id == hub_id
        )
        reused = read_binding(checkout_git_dir(bob))
        assert reused is not None and reused.workspace_id == workspace_id
        listing = subprocess.run(
            ["git", f"--git-dir={root / '.git'}", "worktree", "list", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert worktree_lock_reason(name) in listing

        # A later join of bob reuses the reused worktree, as the success-path
        # test above covers for a fresh `up --agents`.
        token = hub_token(root).read_text(encoding="utf-8").strip()
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "message/send",
            "params": {
                "message": {
                    "messageId": uuid.uuid4().hex,
                    "role": "user",
                    "parts": [{"kind": "text", "text": "READY"}],
                    "metadata": {
                        MetaKeys.AGENT: "bob",
                        MetaKeys.STANDING_ROLE: "implementer",
                        MetaKeys.TAKEOVER: False,
                        MetaKeys.CAPABILITIES: ["python"],
                        MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
                        MetaKeys.OPERATION_ID: uuid.uuid4().hex,
                        MetaKeys.WORKER_INSTANCE_ID: "bob-partway-failure",
                        MetaKeys.WORKSPACE_EXPLICIT: False,
                        MetaKeys.WORKSPACE_PATH: str(root),
                    },
                }
            },
        }
        with httpx.Client(
            base_url=str(info["url"]),
            headers={"Authorization": f"Bearer {token}"},
            timeout=LIVENESS_S,
        ) as live:
            response = live.post("/a2a", json=payload)
        assert response.status_code == 200, response.text
        meta = response.json()["result"].get("metadata") or {}
        assert meta.get(MetaKeys.WORKSPACE_PATH) == str(bob)
        assert meta.get(MetaKeys.WORKSPACE_KIND) == "worktree"
    finally:
        stop(root, env, second)


def test_up_with_agents_creates_no_worktrees_when_registry_refuses(
    repository: tuple[Path, dict[str, str]],
    tmp_path: Path,
) -> None:
    """#347: a first `up --agents` refused by the registry creates no worktrees.

    The partway-failure test above cannot see the r1-2 ordering (its `hub_id`
    is already recorded by the first up), only the reordering's observable
    case: if worktree creation moved back before `write_hub_json` and
    `register`, a first `up` failing at the registry claim would leave locked
    worktrees bound to a `hub_id` nothing recorded. The refusal is triggered
    for real: a sibling hub of the same repository holds the derived name.
    The `up` runs in a subprocess like every lifecycle call (#145): a
    regression that got past the claim would otherwise serve in-process, and
    instead the wait below fails with its diagnostics.
    """

    from agent_hub_common.discovery import derive_hub_name

    root, env = repository
    name = derive_hub_name(root)
    sibling_state = tmp_path / "sibling" / "state"
    sibling_state.mkdir(parents=True)
    write_hub_json(sibling_state, {"hub_id": "sibling-hub-347", "name": name})
    register(
        {
            "hub_id": "sibling-hub-347",
            "name": name,
            "checkout": str(tmp_path / "sibling"),
            "git_common_dir": str(root / ".git"),
            "state_dir": str(sibling_state),
            "token_file": str(tmp_path / "sibling" / "token" / "token"),
        },
        env,
    )

    failed = start(root, env, "--agents", "bob,charlie")
    try:
        wait_until_sync(lambda: failed.poll() is not None, "the refused `up --agents` exits")
    finally:
        # If a regression made this `up` serve, the wait above times out and
        # the hub would outlive the test (#145): stop it.
        if failed.poll() is None:
            stop(root, env, failed)
    err = _hub_stderr(failed)
    assert failed.returncode == 1, err
    assert "is taken by hub sibling-hub-347" in err, err
    # The refusal rolled the identity and binding back ...
    assert read_hub(root) is None
    assert read_binding(checkout_git_dir(root)) is None
    # ... and created no agent worktrees: creation must stay after the claim.
    worktree_root = tmp_path_worktree_root(root)
    for agent in ("bob", "charlie"):
        assert not (worktree_root / name / agent).exists()


@pytest.mark.parametrize("finalized", [False, True])
def test_status_closeout_collection(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    finalized: bool,
) -> None:
    """The CLI renders metadata only for current and most recent runs (#356)."""
    root, env = repository
    directory = root / ".robomate"
    directory.mkdir()
    initialize_database(directory / "hub.db")
    seed = HubStore(directory / "hub.db")
    seed.start_workflow("Closeout status")
    worker = seed.register_worker("bob", worker_instance_id="bob-instance")
    run_id = seed.get_state()["workflow"]["run_id"]
    seed.request_closeout_reports(run_id, "alice", "alice-session", 100)
    seed.submit_closeout_report(
        run_id,
        "bob",
        worker.worker_instance_id,
        "worker",
        {
            "summary": "private retrospective contents",
            "outstanding_items": [],
            "lessons": [],
            "claims": [],
        },
    )
    if finalized:
        finish_run(seed, "Done", actor="alice", session="alice-session")
    process = start(root, env)
    try:
        await_hub(root, process)
        result = _inproc_cli(monkeypatch, capsys, root, env, "status")
        assert result.returncode == 0, result.stderr
        assert f"Closeout: {'finalized' if finalized else 'collecting'} (1/2)" in result.stdout
        assert "Submitted: bob (collected_before_closeout)" in result.stdout
        missing_reason = "run_finalized" if finalized else "awaiting_orchestrator_report"
        assert f"Missing: alice ({missing_reason})" in result.stdout
        assert "Deadline:" in result.stdout
        as_json = _inproc_cli(monkeypatch, capsys, root, env, "status", "--json")
        assert as_json.returncode == 0, as_json.stderr
        metadata = json.loads(as_json.stdout)["closeout"]
        assert metadata["expected_count"] == 2 and metadata["submitted_count"] == 1
        assert metadata["submitted"] == [{"author": "bob", "timing": "collected_before_closeout"}]
        assert "private retrospective contents" not in result.stdout + as_json.stdout
    finally:
        stop(root, env, process)


def test_status_retains_export_failure_from_previous_queued_run(
    repository: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, env = repository
    directory = root / ".robomate"
    directory.mkdir()
    initialize_database(directory / "hub.db")
    seed = HubStore(directory / "hub.db")
    seed.start_workflow("First run")
    failed_run = seed.get_state()["workflow"]["run_id"]
    seed.request_closeout_reports(failed_run, "alice", "alice-session", 100)
    seed.start_workflow("Queued run")
    # Persist an obstruction so the startup retry also fails in the test hub.
    (directory / "runs" / failed_run / "closeout").write_text("blocked", encoding="utf-8")
    finish_run(seed, "Done", actor="alice", session="alice-session")
    process = start(root, env)
    try:
        await_hub(root, process)
        result = _inproc_cli(monkeypatch, capsys, root, env, "status")
        assert result.returncode == 0, result.stderr
        assert f"Closeout export error: {failed_run} FileExistsError" in result.stdout
        as_json = _inproc_cli(monkeypatch, capsys, root, env, "status", "--json")
        assert as_json.returncode == 0, as_json.stderr
        status = json.loads(as_json.stdout)
        assert status["run_id"] != failed_run
        assert status["closeout"]["export_error"] is None
        assert status["closeout_export_errors"] == [
            {"run_id": failed_run, "error": "FileExistsError"}
        ]
    finally:
        stop(root, env, process)


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--hub-url", "http://$HUB_IP:8420"),
        ("--hub-url", "%HUB%"),
        ("--hub-url", "<addr>"),
        ("--hub-url", "{x}"),
        ("--clone", "/srv/$WORKSPACE/bob"),
        ("--token-file", "%TOKEN_FILE%"),
    ],
)
def test_remote_workspace_rejects_placeholders_before_writing(
    tmp_path: Path, flag: str, value: str
) -> None:
    destination = tmp_path / "not-created" / "bob"
    arguments = {
        "--clone": str(destination),
        "--hub-url": "http://127.0.0.1:1",
        "--token-file": str(tmp_path / "missing-token"),
    }
    arguments[flag] = value
    result = _cli(
        tmp_path,
        dict(os.environ),
        "workspace",
        "bob",
        *[item for pair in arguments.items() for item in pair],
    )
    assert result.returncode == 1
    assert flag in result.stderr and "concrete" in result.stderr
    assert not destination.parent.exists()


def test_remote_workspace_probe_failures_write_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "not-created" / "bob"
    token = tmp_path / "token"
    token.write_text("test-token", encoding="utf-8")
    token.chmod(0o600)
    requests: list[str] = []

    def unreachable(request: urllib.request.Request, **kwargs: Any) -> Any:
        raise OSError("unreachable")

    monkeypatch.setattr(urllib.request, "urlopen", unreachable)
    with pytest.raises(RuntimeError, match="--hub-url probe /healthz failed"):
        cli._remote_workspace("bob", str(destination), "http://hub", str(token))
    assert not destination.parent.exists()

    def mismatched_card(request: urllib.request.Request, **kwargs: Any) -> Any:
        requests.append(request.full_url)
        value = (
            {"status": "ok"}
            if request.full_url.endswith("/healthz")
            else {"url": "http://different/a2a"}
        )
        return io.BytesIO(json.dumps(value).encode())

    monkeypatch.setattr(urllib.request, "urlopen", mismatched_card)
    with pytest.raises(RuntimeError, match="--hub-url agent card URL"):
        cli._remote_workspace("bob", str(destination), "http://hub", str(token))
    assert requests == ["http://hub/healthz", "http://hub/.well-known/agent-card.json"]
    assert not destination.parent.exists()


def test_remote_workspace_clones_hub_origin(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    from agent_hub_common.workspace import read_identity

    root, env = repository
    # The disposable hub advertises an accessible local origin; no forge access.
    subprocess.run(["git", "remote", "set-url", "origin", str(root)], cwd=root, check=True)
    process = start(root, env)
    try:
        info = await_hub(root, process)
        destination = tmp_path / "remote-agent" / "bob"
        arguments = (
            "workspace",
            "bob",
            "--clone",
            str(destination),
            "--hub-url",
            str(info["url"]),
            "--token-file",
            str(hub_token(root)),
        )
        result = _cli(tmp_path, env, *arguments)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(destination)
        identity = read_identity(destination, "bob")
        assert identity["repository"] == str(root)
        assert set(identity) == {"agent", "path", "repository", "workspace_id"}
        again = _cli(tmp_path, env, *arguments)
        assert again.returncode == 0, again.stderr
        assert read_identity(destination, "bob") == identity
        (destination / "keep-work").write_text("uncommitted", encoding="utf-8")
        dirty = _cli(tmp_path, env, *arguments)
        assert dirty.returncode == 1 and "dirty" in dirty.stderr
        assert (destination / "keep-work").read_text() == "uncommitted"
    finally:
        if process.poll() is None:
            stop(root, env, process)


async def test_status_renders_repeated_assignment_without_changing_stall_state(
    store: HubStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    agent = store.register_worker("bob")
    task = store.assign_task("bob", "implementer", "Fix", "Secret instructions")
    await store.await_assignment(agent.context_id, 0)
    await store.await_assignment(agent.context_id, 0)
    await store.await_assignment(agent.context_id, 0)
    status = store.status_summary() | {
        "repo_root": str(store.path.parent),
        "url": "http://hub.test",
        "origin": "o/r",
        "forge": "github",
        "default_branch": "main",
        "orchestrator": None,
    }
    monkeypatch.setattr(
        cli, "find_hub", lambda *args, **kwargs: HubEndpoint("http://hub.test", "t")
    )
    monkeypatch.setattr(cli, "_rpc", lambda *args, **kwargs: status)
    cli._status(False, None)
    output = capsys.readouterr().out
    assert "bob:" in output
    assert f"repeated assignment: task {task.id} redelivered 2 times" in output
    assert "STALLED" not in output and "Secret instructions" not in output
    store.cancel_task(task.id)
    status.update(store.status_summary())
    cli._status(False, None)
    assert "repeated assignment" not in capsys.readouterr().out


def test_status_renders_only_current_local_permission_observation(
    store: HubStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_hub_common.launcher_observations import write_observation

    store.register_worker("bob", AgentProfile(harness="opencode"))
    status = store.status_summary() | {
        "repo_root": str(tmp_path),
        "url": "http://hub.test",
        "origin": "o/r",
        "forge": "github",
        "default_branch": "main",
        "orchestrator": None,
        "hub_id": "hub",
        "workflow": {"id": "wf", "status": "active", "headline": "work"},
    }
    status["agents"][0]["stalled"] = True
    status["agents"][0]["activity"] = {}
    monkeypatch.setattr(cli, "find_hub", lambda *a, **kw: HubEndpoint("http://hub.test", "t"))
    monkeypatch.setattr(cli, "_rpc", lambda *a, **kw: status)
    monkeypatch.setattr(cli, "_hub_location", lambda *a: (tmp_path, tmp_path / "token"))
    observation: dict[str, Any] = {
        "hub_id": "hub",
        "workflow_id": "wf",
        "launch_id": "launch",
        "session": "session",
        "pending": [
            {"session": "session", "permission": "external_directory", "patterns": ["/path/*"]}
        ],
    }
    journal = tmp_path / "journal.jsonl"
    journal.write_text(json.dumps({"event": "start", "launch_id": "launch"}) + "\n")
    observation["journal"] = str(journal)
    observation["pid"] = os.getpid()
    journal.write_text(
        journal.read_text()
        + json.dumps(
            {
                "event": "permission_observation",
                "launch_id": "launch",
                "pending": observation["pending"],
            }
        )
        + "\n"
    )
    write_observation(tmp_path / "sessions", "bob", observation)
    cli._status(False, None)
    assert (
        "STALLED — opencode permission ask pending: external_directory /path/*"
        in capsys.readouterr().out
    )
    original_journal = journal.read_text()
    journal.write_text(
        original_journal
        + json.dumps(
            {
                "event": "permission_observation",
                "launch_id": "launch",
                "pending": [],
            }
        )
        + "\n"
    )
    # A failed projection replacement can leave the old snapshot behind. The
    # journal's matching reply must invalidate that snapshot immediately.
    cli._status(False, None)
    assert "permission ask pending" not in capsys.readouterr().out
    journal.write_text(original_journal)
    write_observation(tmp_path / "sessions", "bob", observation | {"pending": []})
    cli._status(False, None)
    assert "permission ask pending" not in capsys.readouterr().out
    write_observation(tmp_path / "sessions", "bob", observation | {"workflow_id": "old"})
    cli._status(False, None)
    assert "permission ask pending" not in capsys.readouterr().out
    write_observation(tmp_path / "sessions", "bob", observation)
    journal.write_text(json.dumps({"event": "start", "launch_id": "replacement"}) + "\n")
    cli._status(False, None)
    assert "permission ask pending" not in capsys.readouterr().out
    journal.write_text(json.dumps({"event": "exit", "launch_id": "launch"}) + "\n")
    cli._status(False, None)
    assert "permission ask pending" not in capsys.readouterr().out
    monkeypatch.setattr(cli, "_hub_location", lambda *a: None)
    cli._status(False, None)
    assert "permission ask pending" not in capsys.readouterr().out


def _status_gate_report(pr_url: str, head: str) -> Any:
    from agent_hub.merge_gate import Check, CiStatus, GateReport, Mergeable, PrState

    return GateReport(
        pr_url=pr_url,
        pr_state=PrState.OPEN,
        expected_head_sha=head,
        current_head_sha=head,
        head_matches=True,
        ci=CiStatus.PENDING,
        checks=[Check("test", "pending", ""), Check("windows", "pending", "")],
        base_ref="main",
        base_sha="b" * 40,
        main_sha="c" * 40,
        base_behind_main=False,
        mergeable=Mergeable.CLEAN,
        merge_state_status="CLEAN",
    )


def _status_hub(
    tmp_path: Path, frozen_clock: FrozenClock, statement: str | None = None
) -> HubStore:
    database_path = tmp_path / "hub.db"
    initialize_database(database_path)
    hub_store = HubStore(database_path)
    frozen_clock.install(hub_store)
    if statement is None:
        hub_store.start_workflow("Build issue #653")
    else:
        hub_store.start_workflow(statement, source="submit:stdin")
    return hub_store


def _status_hub_with_run_branch(
    tmp_path: Path, frozen_clock: FrozenClock, issue: str = "671"
) -> HubStore:
    """A hub with a repository context, so its first implementer task names a branch."""

    hub_store = _status_hub(
        tmp_path,
        frozen_clock,
        statement=f"Address issue `RoboNater/robomate#{issue}` and deliver it.",
    )
    hub_store.hub_name = "hub"
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    hub_store.assign_task("bob", "implementer", "IMPLEMENT", "Do it")
    return hub_store


def _patch_status_hub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hub_store: HubStore,
    *,
    questions: list[dict[str, Any]] | None = None,
    token: str = "status-token",
) -> dict[str, Any]:
    identity: dict[str, Any] = {
        "repo_root": str(tmp_path),
        "url": "http://hub.test",
        "origin": "git@github.com:RoboNater/robomate.git",
        "forge": "github",
        "default_branch": "main",
        "hub_id": "hub",
        "orchestrator": None,
    }

    def rpc(_url: str, _token: str, method: str) -> dict[str, Any]:
        if method == "hub.questions":
            result: dict[str, Any] = {"questions": questions or []}
            notices = hub_store.open_operator_notices()
            if notices:
                result["notices"] = notices
            return result
        assert method == "hub.status"
        # Re-project on every read so frozen-clock advances show in the output.
        return hub_store.status_summary() | identity

    monkeypatch.setattr(
        cli, "find_hub", lambda *args, **kwargs: HubEndpoint("http://hub.test", token)
    )
    monkeypatch.setattr(cli, "_rpc", rpc)
    monkeypatch.setattr(cli, "_hub_location", lambda *args: (tmp_path, tmp_path / "token"))
    return identity


def test_status_headline_is_first_and_brief_prints_only_it(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#653: the headline is the first block; --brief keeps only it."""

    hub_store = _status_hub(
        tmp_path,
        frozen_clock,
        statement="Address issue `RoboNater/robomate#653` and deliver it.",
    )
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    hub_store.assign_task("bob", "implementer", "IMPLEMENT", "secret instructions")
    _patch_status_hub(tmp_path, monkeypatch, hub_store)

    cli._status(False, None)
    out = capsys.readouterr().out
    assert out.startswith("── RUN ")
    lines = out.splitlines()
    assert lines[1] == "State:     ACTIVE"
    assert lines[2] == "Questions: 0 open operator questions"
    assert lines[3].startswith("Step:      IMPLEMENTER (bob)")
    assert "PR:        none yet   for #653   started " in out
    assert "Gate:      no gate reading yet" in out
    assert "Retrospectives: collection not requested" in out
    assert out.index("State:     ACTIVE") < out.index("Hub: ")
    assert "secret instructions" not in out

    cli._status(False, None, brief=True)
    brief = capsys.readouterr().out
    assert brief.startswith("── RUN ")
    assert brief.rstrip().endswith("─" * cli._STATUS_RULE_WIDTH)
    assert "Hub: " not in brief and "Open tasks:" not in brief and "Run ID:" not in brief


def test_status_state_and_questions_are_their_own_lines_and_inbox_is_opt_in(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#653: ESCALATED is scannable alone, and question text needs --inbox."""

    hub_store = _status_hub(tmp_path, frozen_clock)
    question = hub_store.ask_user(
        "Merge or wait?\x1b[2J", ["merge", "wait"], actor="alice", session=None
    )
    questions = hub_store.open_operator_questions()
    assert question is not None
    _patch_status_hub(tmp_path, monkeypatch, hub_store, questions=questions)

    cli._status(False, None)
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines[1] == "State:     ESCALATED"
    assert lines[2].startswith("Questions: 1 open operator question")
    assert "(see robomate inbox)" in lines[2]
    assert "Merge or wait?" not in out and "\x1b" not in out

    cli._status(False, None, inbox=True)
    inbox = capsys.readouterr().out
    assert "Merge or wait?" in inbox
    assert "\\x1b[2J" in inbox
    assert "\x1b" not in inbox
    assert "--option 1: merge" in inbox
    # The inbox sits below the headline, before the detail.
    assert inbox.index("Questions:") < inbox.index("Merge or wait?") < inbox.index("Hub: ")

    # --brief still prints the inbox it was asked for.
    cli._status(False, None, brief=True, inbox=True)
    assert "Merge or wait?" in capsys.readouterr().out


def test_inbox_and_brief_status_show_worker_return(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub_store = _status_hub(tmp_path, frozen_clock)
    profile = AgentProfile(workspace_id="workspace")
    hub_store.register_worker("bob", profile)
    frozen_clock.advance(60)
    hub_store.sweep(60)
    question = hub_store.ask_user(
        "Wait for Bob?", None, actor="alice", session="s1", waiting_on_agent="bob"
    )
    _patch_status_hub(tmp_path, monkeypatch, hub_store)
    cli._status(False, None, brief=True)
    assert "rejoined at" not in capsys.readouterr().out

    hub_store.register_worker("bob", profile)
    _patch_status_hub(
        tmp_path, monkeypatch, hub_store, questions=hub_store.open_operator_questions()
    )
    notice = f"bob rejoined at {to_iso(frozen_clock())}"
    cli._status(False, None, brief=True)
    assert f"[{question}] {notice}" in capsys.readouterr().out
    cli._inbox(False, None)
    assert f"    {notice}\n" in capsys.readouterr().out


def test_status_and_inbox_show_one_operator_notice_until_recovery(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#1160: status and inbox show the single fast-exit notice with all its fields."""

    hub_store = _status_hub(tmp_path, frozen_clock)
    workflow_id = hub_store.get_state()["workflow"]["id"]
    hub_store.raise_operator_notice(
        workflow_id,
        "bob",
        "fast_exit",
        exit_code=1,
        last_harness_error="You've hit your session limit",
        attempts=2,
        next_retry_at="2026-09-11T12:30:00+00:00",
    )
    _patch_status_hub(tmp_path, monkeypatch, hub_store)
    cli._status(False, None)
    status = capsys.readouterr().out
    assert "bob fast-exit loop" in status
    assert "exit code 1" in status and "attempts 2" in status
    assert "next retry at 2026-09-11T12:30:00+00:00" in status
    assert "last harness error: You've hit your session limit" in status
    assert status.count("fast-exit loop") == 1
    assert hub_store.get_state()["workflow"]["status"] == "active"

    cli._inbox(False, None)
    inbox = capsys.readouterr().out
    assert "Operator notices:" in inbox
    assert "bob fast-exit loop" in inbox and "exit code 1" in inbox
    assert "last harness error: You've hit your session limit" in inbox
    # r1-5: --json keeps the stable open-question list shape with a notice active.
    cli._inbox(True, None)
    assert json.loads(capsys.readouterr().out) == []

    hub_store.raise_operator_notice(
        workflow_id,
        "bob",
        "fast_exit",
        exit_code=1,
        last_harness_error="still limited",
        attempts=3,
        next_retry_at="2026-09-11T12:35:00+00:00",
    )
    cli._status(False, None, brief=True)
    updated = capsys.readouterr().out
    assert updated.count("fast-exit loop") == 1
    assert "attempts 3" in updated and "still limited" in updated

    # --inbox prints the notice in the status view too.
    cli._status(False, None, brief=True, inbox=True)
    assert "Operator notices:" in capsys.readouterr().out

    hub_store.clear_operator_notice(workflow_id, "bob", "fast_exit")
    cli._status(False, None)
    assert "fast-exit loop" not in capsys.readouterr().out
    cli._inbox(False, None)
    assert capsys.readouterr().out == "No open questions.\n"


def test_status_findings_count_clears_only_specific_fixes_and_dispositions(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#1067: status counts specific fixes and operator dispositions, not blanket approval."""

    hub_store = _status_hub(tmp_path, frozen_clock)
    hub_store.register_worker("bob")
    hub_store.register_worker("charlie")
    review = hub_store.assign_task("charlie", "reviewer", "Review", "", pr_head_sha="a" * 40)
    hub_store.submit_result(
        review.id,
        "charlie",
        {
            "verdict": "changes_requested",
            "pr_url": PR,
            "reviewed_head_sha": "a" * 40,
            "blocking_findings": [
                {"id": "r1-1", "text": "Fix this"},
                {"id": "r1-2", "text": "Leave this open unless dispositioned"},
            ],
            "summary": "Changes requested",
        },
    )
    work = hub_store.assign_task("bob", "implementer", "ADDRESS", "")
    hub_store.submit_result(
        work.id,
        "bob",
        {
            "outcome": "completed",
            "pr_url": PR,
            "head_sha": HEAD,
            "resolved_finding_ids": ["r1-1"],
            "summary": "Fixed r1-1",
        },
    )
    second = hub_store.assign_task("charlie", "reviewer", "Re-review", "", pr_head_sha=HEAD)
    hub_store.submit_result(
        second.id,
        "charlie",
        {
            "verdict": "approved",
            "pr_url": PR,
            "reviewed_head_sha": HEAD,
            "summary": "Approved",
        },
    )
    _patch_status_hub(tmp_path, monkeypatch, hub_store)
    cli._status(False, None, brief=True)
    out = capsys.readouterr().out
    assert re.search(r"^Findings: +1 unresolved$", out, re.MULTILINE), out

    question_id = hub_store.ask_user(
        "Disposition for r1-2 while r1-1 stays fixed?",
        ["Accept r1-2", "Fix r1-2"],
        actor="alice",
        session=None,
    )
    hub_store.answer_operator_question(question_id, "Accept r1-2.")
    hub_store.set_workflow_status(WorkflowStatus.ACTIVE, "Continue", actor="alice", session=None)
    cli._status(False, None, brief=True)
    out = capsys.readouterr().out
    assert re.search(r"^Findings: +0 unresolved$", out, re.MULTILINE), out


def test_status_step_pr_and_stored_gate_describe_the_run(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#653: PR number, short head, issue, start and age, plus the stored gate."""

    # Anchor to a fixed midday so the 42-minute advance never crosses 00:00 UTC;
    # the same-day time-only and later different-day full-date stamps are then
    # deterministic (#669). Ages still roll to hours and days below.
    clock = FrozenClock(datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC))
    hub_store = _status_hub(
        tmp_path,
        clock,
        statement="Address issue `RoboNater/robomate#653` and deliver it.",
    )
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    hub_store.assign_task("bob", "implementer", "IMPLEMENT", "Do it")
    head = "a" * 40
    pr = "https://github.com/RoboNater/robomate/pull/653"
    report = _status_gate_report(pr, head)
    hub_store.record_gate_reading(pr, head, report=report, elapsed_s=0)
    clock.advance(2520)
    _patch_status_hub(tmp_path, monkeypatch, hub_store)

    cli._status(False, None)
    out = capsys.readouterr().out
    assert "Step:      IMPLEMENTER (bob)   approved: no" in out
    assert f"PR:        #653 @ {head[:7]}   for #653   started " in out
    assert re.search(r"started \d\d:\d\d:\d\d \(42 m ago\)", out), out
    assert "Gate:      " in out and "CI pending (test, windows)" in out
    assert "(42 m ago)" in out and "head matches: yes" in out and "base behind: no" in out
    assert "mergeable: clean (CLEAN)" in out

    clock.advance(4000)
    cli._status(False, None, brief=True)
    assert "(1 h ago)" in capsys.readouterr().out
    clock.advance(3 * 86400)
    cli._status(False, None, brief=True)
    later = capsys.readouterr().out
    assert re.search(r"started \d{4}-\d\d-\d\d \d\d:\d\d:\d\d \(3 d ago\)", later), later


def test_status_shows_live_gate_ci_names_and_falls_back_without_writing(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#653: --live labels one forge read, writes nothing, and never fails status."""

    from types import SimpleNamespace

    from agent_hub.merge_gate import Check, CiStatus, Mergeable, PrState

    hub_store = _status_hub(
        tmp_path,
        frozen_clock,
        statement="Address issue `RoboNater/robomate#653` and deliver it.",
    )
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    hub_store.assign_task("bob", "implementer", "IMPLEMENT", "Do it")
    head = "a" * 40
    pr = "https://github.com/RoboNater/robomate/pull/653"
    hub_store.record_gate_reading(pr, head, error_code=-32004, elapsed_s=0)
    _patch_status_hub(tmp_path, monkeypatch, hub_store)

    def reading_count() -> int:
        with database(hub_store.path) as connection:
            return int(connection.execute("SELECT COUNT(*) FROM gate_reading").fetchone()[0])

    calls: list[tuple[str, str]] = []

    async def live_gate(status: dict[str, Any], url: str, expected: str) -> Any:
        calls.append((url, expected))
        return SimpleNamespace(
            pr_state=PrState.OPEN,
            ci=CiStatus.PASS,
            checks=[Check("test", "pass", ""), Check("windows", "pass", "")],
            head_matches=True,
            base_behind_main=False,
            mergeable=Mergeable.CLEAN,
            merge_state_status="CLEAN",
            expected_head_sha=expected,
            current_head_sha=expected,
        )

    monkeypatch.setattr(cli, "_live_gate", live_gate)
    before = reading_count()
    cli._status(False, None, live=True)
    out = capsys.readouterr().out
    assert calls == [(pr, head)]
    assert "Gate:      live " in out and "CI pass" in out
    assert "head matches: yes" in out and "mergeable: clean (CLEAN)" in out
    assert reading_count() == before

    async def failing_gate(status: dict[str, Any], url: str, expected: str) -> Any:
        raise RuntimeError("forge unavailable")

    monkeypatch.setattr(cli, "_live_gate", failing_gate)
    cli._status(False, None, live=True)
    fallback = capsys.readouterr().out
    assert "Gate:      live failed: forge unavailable" in fallback
    assert "error (code -32004)" in fallback
    assert reading_count() == before


def test_status_default_view_shows_the_run_branch_before_a_pr_is_recorded(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#671: the hub-named branch stands in for a PR not recorded yet."""

    hub_store = _status_hub_with_run_branch(tmp_path, frozen_clock)
    _patch_status_hub(tmp_path, monkeypatch, hub_store)

    cli._status(False, None)
    out = capsys.readouterr().out
    assert "PR:        none recorded (branch robomate/hub/bob/671)   for #671   started " in out
    assert "none yet" not in out

    cli._status(True, None)
    payload = json.loads(capsys.readouterr().out)
    assert payload["run"].get("branch") == "robomate/hub/bob/671"
    assert payload["run"]["pr_url"] is None


def test_status_live_finds_the_open_pr_by_run_branch(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#671: exactly one open PR on the run branch is used and labelled."""

    hub_store = _status_hub_with_run_branch(tmp_path, frozen_clock)
    _patch_status_hub(tmp_path, monkeypatch, hub_store)
    branch = "robomate/hub/bob/671"
    head = "a" * 40
    pr = "https://github.com/RoboNater/robomate/pull/671"
    queries: list[str] = []

    def branch_prs(_status: dict[str, Any], requested: str) -> list[tuple[str, str]]:
        queries.append(requested)
        return [(pr, head)]

    monkeypatch.setattr(cli, "_live_branch_prs", branch_prs)
    calls: list[tuple[str, str]] = []

    async def live_gate(_status: dict[str, Any], url: str, expected: str) -> Any:
        calls.append((url, expected))
        return _status_gate_report(url, expected)

    monkeypatch.setattr(cli, "_live_gate", live_gate)

    cli._status(False, None, live=True)
    out = capsys.readouterr().out
    assert queries == [branch]
    assert calls == [(pr, head)]
    assert f"PR:        #671 @ {head[:7]}   found by branch" in out
    assert "Gate:      live " in out and "CI pending (test, windows)" in out
    # The lookup is read-only: nothing is bound back to the run.
    assert hub_store.status_summary()["run"]["pr_url"] is None


@pytest.mark.parametrize(
    ("matches", "reason"),
    [
        ([], "no open PR for branch robomate/hub/bob/671"),
        (
            [
                ("https://github.com/RoboNater/robomate/pull/671", "a" * 40),
                ("https://github.com/RoboNater/robomate/pull/672", "b" * 40),
            ],
            "2 open PRs match branch robomate/hub/bob/671",
        ),
    ],
)
def test_status_live_shows_none_when_branch_lookup_is_not_exactly_one(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    matches: list[tuple[str, str]],
    reason: str,
) -> None:
    """#671: zero or several branch matches show none and say why."""

    hub_store = _status_hub_with_run_branch(tmp_path, frozen_clock)
    _patch_status_hub(tmp_path, monkeypatch, hub_store)
    monkeypatch.setattr(cli, "_live_branch_prs", lambda _status, _branch: matches)
    calls: list[tuple[str, str]] = []

    async def live_gate(_status: dict[str, Any], url: str, expected: str) -> Any:
        calls.append((url, expected))
        raise AssertionError("no gate read without exactly one PR")

    monkeypatch.setattr(cli, "_live_gate", live_gate)

    cli._status(False, None, live=True)
    out = capsys.readouterr().out
    assert "PR:        none recorded (branch robomate/hub/bob/671)" in out
    assert f"Gate:      live none found: {reason}" in out
    assert calls == []


def test_status_live_uses_a_recorded_pr_without_a_branch_query(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#671: a recorded PR is used as before, with no branch lookup."""

    hub_store = _status_hub_with_run_branch(tmp_path, frozen_clock)
    head = "a" * 40
    pr = "https://github.com/RoboNater/robomate/pull/671"
    hub_store.record_gate_reading(pr, head, report=_status_gate_report(pr, head), elapsed_s=0)
    _patch_status_hub(tmp_path, monkeypatch, hub_store)

    def no_lookup(_status: dict[str, Any], _branch: str) -> list[tuple[str, str]]:
        raise AssertionError("recorded PR must not trigger a branch query")

    monkeypatch.setattr(cli, "_live_branch_prs", no_lookup)
    calls: list[tuple[str, str]] = []

    async def live_gate(_status: dict[str, Any], url: str, expected: str) -> Any:
        calls.append((url, expected))
        return _status_gate_report(url, expected)

    monkeypatch.setattr(cli, "_live_gate", live_gate)

    cli._status(False, None, live=True)
    out = capsys.readouterr().out
    assert calls == [(pr, head)]
    assert f"PR:        #671 @ {head[:7]}   for #671" in out
    assert "found by branch" not in out


def test_status_live_labels_a_branch_lookup_failure(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#671: a failed branch lookup is labelled and never fails status."""

    hub_store = _status_hub_with_run_branch(tmp_path, frozen_clock)
    _patch_status_hub(tmp_path, monkeypatch, hub_store)

    def failing_lookup(_status: dict[str, Any], _branch: str) -> list[tuple[str, str]]:
        raise RuntimeError("gh pr list failed: HTTP 500")

    monkeypatch.setattr(cli, "_live_branch_prs", failing_lookup)

    cli._status(False, None, live=True)
    out = capsys.readouterr().out
    assert "PR:        none recorded (branch robomate/hub/bob/671)" in out
    assert "Gate:      live failed: gh pr list failed: HTTP 500" in out


def test_live_branch_lookup_queries_only_this_github_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#671: the GitHub lookup is pinned to the hub's own repo and head branch."""

    from agent_hub import merge_gate

    head = "a" * 40
    pr = "https://github.com/RoboNater/robomate/pull/671"
    calls: list[list[str]] = []

    async def fake_gh(args: Any) -> Any:
        calls.append(list(args))
        return merge_gate.GhResult(0, json.dumps([{"url": pr, "headRefOid": head}]), "")

    monkeypatch.setattr(merge_gate, "run_gh", fake_gh)
    status = {"forge": "github", "origin": "git@github.com:RoboNater/robomate.git"}

    assert cli._live_branch_prs(status, "robomate/hub/bob/671") == [(pr, head)]
    assert calls == [
        [
            "pr",
            "list",
            "--repo",
            "github.com/RoboNater/robomate",
            "--head",
            "robomate/hub/bob/671",
            "--state",
            "open",
            "--json",
            "url,headRefOid",
            "--limit",
            "2",
        ]
    ]

    foreign = "https://github.com/Other/Repo/pull/1"

    async def foreign_gh(_args: Any) -> Any:
        return merge_gate.GhResult(0, json.dumps([{"url": foreign, "headRefOid": head}]), "")

    monkeypatch.setattr(merge_gate, "run_gh", foreign_gh)
    with pytest.raises(merge_gate.MergeGateError):
        cli._live_branch_prs(status, "robomate/hub/bob/671")


def test_live_branch_lookup_queries_gitlab_merge_requests_for_the_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#671: the GitLab lookup asks this project for opened MRs of the branch."""

    from agent_hub import gitlab_gate

    head = "d" * 40
    mr = "https://gitlab.com/group/project/-/merge_requests/7"
    calls: list[list[str]] = []

    async def fake_glab(args: Any) -> Any:
        calls.append(list(args))
        return gitlab_gate.GlabResult(0, json.dumps([{"web_url": mr, "sha": head}]), "")

    monkeypatch.setattr(gitlab_gate, "run_glab", fake_glab)
    status = {"forge": "gitlab", "origin": "git@gitlab.com:group/project.git"}

    assert cli._live_branch_prs(status, "robomate/hub/bob/671") == [(mr, head)]
    assert calls == [
        [
            "api",
            "projects/group%2Fproject/merge_requests?state=opened"
            "&source_branch=robomate%2Fhub%2Fbob%2F671",
            "--hostname=gitlab.com",
        ]
    ]


def test_status_notes_escape_truncate_and_expand_only_in_the_detail(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#653: agent text is inert, one escaped line by default, full under --notes."""

    hub_store = _status_hub(tmp_path, frozen_clock)
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    task = hub_store.assign_task("bob", "implementer", "IMPLEMENT", "Do it")
    note = "\x1b[2J line one\nline two " + "z" * 400
    hub_store.record_progress(task.id, "bob", note)
    _patch_status_hub(tmp_path, monkeypatch, hub_store)

    cli._status(False, None)
    out = capsys.readouterr().out
    assert "\\u001b[2J" in out and "\\u000a" in out
    assert "\x1b" not in out
    assert "z" * 400 not in out
    assert "..." in out
    assert "last progress " in out and "log -" in out

    cli._status(False, None, notes=True)
    full = capsys.readouterr().out
    assert "z" * 400 in full
    assert "line two" in full and "\\u001b" in full and "\x1b" not in full

    cli._status(False, None, brief=True)
    brief = capsys.readouterr().out
    assert "line one" not in brief and "z" * 20 not in brief


def test_status_activity_is_one_line_per_agent_without_payload_text(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#653: --activity condenses the agents, orchestrator included, into the headline."""

    hub_store = _status_hub(tmp_path, frozen_clock)
    bob = hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    task = hub_store.assign_task("bob", "implementer", "IMPLEMENT", "Do it")
    hub_store.record_progress(task.id, "bob", "payload text stays out")
    hub_store.note_worker_call("bob", bob.worker_instance_id, "await_assignment")
    hub_store.note_orchestrator_session("alice", "s-1")
    with hub_store.orchestrator_call("s-1", "log_decision", 5):
        pass
    frozen_clock.advance(60)
    _patch_status_hub(tmp_path, monkeypatch, hub_store)

    cli._status(False, None, activity=True)
    out = capsys.readouterr().out
    headline = out.split("\n" + "─" * cli._STATUS_RULE_WIDTH + "\n")[0]
    agent_lines = [
        line
        for line in headline.splitlines()
        if line.startswith("  alice") or line.startswith("  bob")
    ]
    assert len(agent_lines) == 2, headline
    alice_line = next(line for line in agent_lines if line.startswith("  alice"))
    bob_line = next(line for line in agent_lines if line.startswith("  bob"))
    assert "log_decision" in alice_line and "(1 m ago)" in alice_line
    assert "await_assignment" in bob_line and "(1 m ago)" in bob_line
    assert f"task {task.id[:7]}" in bob_line
    assert "payload text" not in headline
    assert "Hub: " in out  # detail still follows without --brief

    cli._status(False, None, brief=True, activity=True)
    brief = capsys.readouterr().out
    assert "  alice" in brief and "  bob" in brief and "Hub: " not in brief


@pytest.mark.hub_settings(guides_dir=Path(__file__).resolve().parents[1] / "guides")
async def test_status_activity_is_one_line_for_an_orchestrator_joined_through_the_real_join_path(
    app: Any,
    client: httpx.AsyncClient,
    hub_store: HubStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#786: the real join writes her agent row too, so the naive loop lists her twice."""

    # The /rpc join path a real bridge takes: it writes the agent row with
    # standing_role='orchestrator' and accepts the session the activity reads.
    app.state.rpc.hub_info = {
        "repo_root": str(tmp_path),
        "origin": "git@github.com:RoboNater/robomate.git",
        "forge": "github",
        "url": "http://hub.test",
        "default_branch": "main",
    }
    joined = await client.post("/rpc", json=conftest.rpc("join", {"name": "alice"}))
    assert joined.status_code == 200 and "result" in joined.json()
    # One real orchestrator call, so her line keeps the orchestrator_activity detail.
    state = await client.post("/rpc", json=conftest.rpc("get_state", {}))
    assert state.status_code == 200 and "result" in state.json()
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    reported = await client.post("/rpc", json=conftest.rpc("hub.status", {}))
    assert reported.status_code == 200
    status = reported.json()["result"]
    assert status["orchestrator"]["name"] == "alice"

    monkeypatch.setattr(
        cli, "find_hub", lambda *args, **kwargs: HubEndpoint("http://hub.test", "t")
    )
    monkeypatch.setattr(cli, "_rpc", lambda *args, **kwargs: status)
    monkeypatch.setattr(cli, "_hub_location", lambda *a: (tmp_path, tmp_path / "token"))

    cli._status(False, None, activity=True)
    out = capsys.readouterr().out
    headline = out.split("\n" + "─" * cli._STATUS_RULE_WIDTH + "\n")[0]
    lines = headline.splitlines()
    alice_lines = [line for line in lines if line.startswith("  alice")]
    bob_lines = [line for line in lines if line.startswith("  bob")]
    assert len(alice_lines) == 1, headline
    assert len(bob_lines) == 1, headline
    assert "get_state" in alice_lines[0]


def test_status_not_listening_appears_only_after_the_idle_threshold(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#660: a live, taskless worker past the hub's idle threshold gets the nudge hint."""

    hub_store = _status_hub(tmp_path, frozen_clock)
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    _patch_status_hub(tmp_path, monkeypatch, hub_store)
    # The first read starts the hub's in-memory silence clock.
    hub_store.status_summary()

    frozen_clock.advance(119)
    cli._status(False, None)
    before = capsys.readouterr().out
    assert "not listening" not in before

    frozen_clock.advance(2)
    cli._status(False, None)
    after = capsys.readouterr().out
    assert "not listening: no hub call seen; no task or hold" in after
    assert 'nudge its live session with "Continue."' in after
    assert "agent-launcher.py resume bob" in after
    assert "never --last or --continue" in after


def test_status_keeps_a_healthy_hold_distinct_from_a_stalled_task(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#660: a held wait reads 'listening'; a task with stale progress reads STALLED."""

    hub_store = _status_hub(tmp_path, frozen_clock)
    bob = hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    _patch_status_hub(tmp_path, monkeypatch, hub_store)

    with hub_store.worker_hold("bob", str(bob.worker_instance_id), "await_assignment", 100):
        cli._status(False, None)
        held = capsys.readouterr().out
    assert "listening: holding await_assignment; no nudge needed" in held
    assert "not listening" not in held

    task = hub_store.assign_task("bob", "implementer", "IMPLEMENT", "Do it")
    frozen_clock.advance(21 * 60)
    cli._status(False, None)
    stalled = capsys.readouterr().out
    assert f"bob: codex / gpt-6-sol  STALLED  task {task.id}" in stalled
    assert f"task {task.id} no progress for" in stalled
    assert "not listening" not in stalled


def test_status_settles_released_lost_and_done_without_a_nudge(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#660: lifecycle and terminal cases are their own output, never 'not listening'."""

    database_path = tmp_path / "hub.db"
    initialize_database(database_path)
    hub_store = HubStore(database_path)
    frozen_clock.install(hub_store)
    hub_store.start_workflow("Build issue #660", {"on_done": "standby"})
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    hub_store.register_worker("erin", AgentProfile(harness="codex", model="gpt-6-sol"))
    hub_store.release_agent("erin")
    _patch_status_hub(tmp_path, monkeypatch, hub_store)

    cli._status(False, None)
    released = capsys.readouterr().out
    assert "erin: codex / gpt-6-sol  released" in released
    assert "not listening" not in released

    # Finish the run with standby: bob's row stays joined, but supervision for
    # that workflow is over, so the hint names a fresh launcher.
    finish_run(hub_store, "Done", actor="operator", session=None)
    cli._status(False, None)
    done = capsys.readouterr().out
    assert "bob: codex / gpt-6-sol  alive" in done
    assert "erin: codex / gpt-6-sol  released" in done
    assert (
        "workflow done: supervision is per workflow; if a launcher is still attached, "
        "stop it, then start a fresh launcher for the next queued or new run" in done
    )
    assert "not listening" not in done


def test_status_after_a_restart_does_not_count_unheard_agents_alive(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#785: headline, agent lines and --json show the restart gap until contact."""

    database_path = tmp_path / "hub.db"
    initialize_database(database_path)
    first = HubStore(database_path)
    frozen_clock.install(first)
    first.start_workflow("Build issue #785")
    bob = first.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    task = first.assign_task("bob", "implementer", "IMPLEMENT", "Do it")
    first.join_orchestrator("alice", "s-1", AgentProfile(harness="claude-code", model="opus"))
    first.note_orchestrator_session("alice", "s-1")
    with first.orchestrator_call("s-1", "get_state", 75):
        pass
    first.status_summary()
    frozen_clock.advance(600)

    restarted = HubStore(database_path)
    frozen_clock.install(restarted)
    restarted.activity.mark_started(frozen_clock())
    _patch_status_hub(tmp_path, monkeypatch, restarted)

    cli._status(False, None)
    out = capsys.readouterr().out
    assert "0 alive · 0 stalled · 0 lost · 2 not heard from since restart" in out
    assert f"bob: codex / gpt-6-sol  not heard from since restart  task {task.id}" in out
    assert "alice: claude-code / opus  not heard from since restart" in out
    assert "bridge not seen by this hub" in out

    payload = json.loads(_inproc_cli(monkeypatch, capsys, tmp_path, {}, "status", "--json").stdout)
    agents = {agent["name"]: agent for agent in payload["agents"]}
    assert agents["bob"]["alive"] is True and agents["bob"].get("heard_since_start") is False
    assert agents["alice"]["alive"] is True and agents["alice"].get("heard_since_start") is False

    # Right after the restart, before any session is accepted, --activity must
    # not present Alice as plainly alive either (r1-2).
    cli._status(False, None, activity=True)
    out = capsys.readouterr().out
    alice_line = next(line for line in out.splitlines() if line.startswith("  alice"))
    assert "not heard from since restart" in alice_line

    # Her session is accepted but no heartbeat has reached this process: a
    # disconnected bridge is still not plainly alive.
    restarted.note_orchestrator_session("alice", "s-1")
    cli._status(False, None, activity=True)
    out = capsys.readouterr().out
    assert "0 alive · 0 stalled · 0 lost · 2 not heard from since restart" in out
    assert "bridge disconnected" in out
    alice_line = next(line for line in out.splitlines() if line.startswith("  alice"))
    assert "not heard from since restart" in alice_line

    assert restarted.heartbeat("bob", bob.worker_instance_id, None)
    restarted.note_orchestrator_heartbeat("s-1")
    cli._status(False, None)
    out = capsys.readouterr().out
    assert "2 alive · 0 stalled · 0 lost" in out
    assert f"bob: codex / gpt-6-sol  alive  task {task.id}" in out
    assert "alice: claude-code / opus  alive" in out


def test_status_shows_a_lost_bridge_without_a_nudge(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#660: a lost bridge keeps its lifecycle output; the exact-session remedy is manual."""

    hub_store = _status_hub(tmp_path, frozen_clock)
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    _patch_status_hub(tmp_path, monkeypatch, hub_store)
    hub_store.status_summary()
    frozen_clock.advance(200)
    hub_store.sweep(lost_after_s=180)

    cli._status(False, None)
    out = capsys.readouterr().out
    assert "bob: codex / gpt-6-sol  lost" in out
    assert "not listening" not in out
    # The derivation itself is part of the fix; a lost bridge is its own state.
    status = hub_store.status_summary()
    bob = next(agent for agent in status["agents"] if agent["name"] == "bob")
    assert cli._listening_state(status, bob) == "lost"


def test_status_orchestrator_idle_with_no_open_work_gets_the_same_nudge(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#660: Alice's own idle state carries the nudge only with no open work."""

    hub_store = _status_hub(tmp_path, frozen_clock)
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    hub_store.note_orchestrator_session("alice", "s-1")
    _patch_status_hub(tmp_path, monkeypatch, hub_store)
    frozen_clock.advance(121)
    hub_store.note_orchestrator_heartbeat("s-1")

    cli._status(False, None)
    out = capsys.readouterr().out
    assert '  not listening: nudge alice\'s live session with "Continue."' in out

    hub_store.assign_task("bob", "implementer", "IMPLEMENT", "Do it")
    cli._status(False, None)
    with_task = capsys.readouterr().out
    assert "not listening" not in with_task


@pytest.mark.parametrize("state", ["paused", "escalated"])
def test_status_paused_and_escalated_hints_keep_the_exact_conversation(state: str) -> None:
    """r1-1 on #660: these remedies must not send the operator to a fresh conversation."""

    agent = {
        "name": "bob",
        "status": "idle",
        "alive": True,
        "current_task": None,
        "activity": {"silence_s": 0, "holding": None},
    }
    text = "\n".join(
        cli._listening_lines({"workflow": {"status": state}, "idle_after_s": 120.0}, agent)
    )
    assert "no nudge" in text
    assert "fresh launcher" not in text
    if state == "paused":
        assert "agent-launcher.py resume bob" in text
        assert "if its launcher stopped" in text
    else:
        assert "keeps supervising" in text
        assert "resume" not in text


def test_status_holding_precedes_no_workflow_and_terminal_hints() -> None:
    """r1-2 on #660: a healthy hold is never hidden by a run-state remedy."""

    agent = {
        "name": "bob",
        "status": "idle",
        "alive": True,
        "current_task": None,
        "activity": {"silence_s": 600, "holding": "await_assignment", "hold_age_s": 30},
    }
    for workflow in (
        None,
        {"status": "active"},
        {"status": "paused"},
        {"status": "queued"},
    ):
        assert cli._listening_lines({"workflow": workflow, "idle_after_s": 120.0}, agent) == [
            "    listening: holding await_assignment for 30s; no nudge needed"
        ]
    # A done run keeps the hold line first, then the per-workflow next-run step.
    done = cli._listening_lines({"workflow": {"status": "done"}, "idle_after_s": 120.0}, agent)
    assert done[0] == "    listening: holding await_assignment for 30s; no nudge needed"
    assert "stop this launcher, then start a fresh launcher" in done[1]


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ({}, "not listening: no hub call seen; no task, hold or workflow"),
        (
            {
                "last_call": "join",
                "last_call_at": "2026-11-26T12:00:00+00:00",
                "last_call_age_s": 600,
            },
            "not listening: last hub call join 12:00:00 (10 m ago); no task, hold or workflow",
        ),
    ],
)
def test_status_not_listening_before_a_workflow_offers_a_fresh_start(
    call: dict[str, Any], expected: str
) -> None:
    """r1-2/r2-1 on #660: no workflow means no resume, and the last call is still shown."""

    agent = {
        "name": "bob",
        "status": "idle",
        "alive": True,
        "current_task": None,
        "activity": {"silence_s": 600, "holding": None} | call,
    }
    text = "\n".join(cli._listening_lines({"workflow": None, "idle_after_s": 120.0}, agent))
    assert expected in text
    assert "start a fresh launcher (agent-launcher.py start bob)" in text
    assert "there is no workflow to resume yet" in text
    assert "agent-launcher.py resume" not in text


def test_status_json_is_an_additive_superset(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#653: --json adds the headline facts without renaming existing keys."""

    hub_store = _status_hub(
        tmp_path,
        frozen_clock,
        statement="Address issue `RoboNater/robomate#653` and deliver it.",
    )
    hub_store.register_worker("bob", AgentProfile(harness="codex", model="gpt-6-sol"))
    task = hub_store.assign_task("bob", "implementer", "IMPLEMENT", "Do it")
    hub_store.record_progress(task.id, "bob", "a note")
    head = "a" * 40
    pr = "https://github.com/RoboNater/robomate/pull/653"
    hub_store.record_gate_reading(pr, head, error_code=-32004, elapsed_s=0)
    _patch_status_hub(tmp_path, monkeypatch, hub_store)

    cli._status(True, None)
    payload = json.loads(capsys.readouterr().out)
    current = hub_store.status_summary()
    assert set(current) <= set(payload)
    assert payload["run"]["issue"] == "653"
    assert payload["run"]["current_task"]["id"] == task.id
    assert payload["gate"]["error_code"] == -32004
    bob = next(agent for agent in payload["agents"] if agent["name"] == "bob")
    assert bob["latest_note"] == "a note"
    assert bob["latest_note_escaped"] == "a note"
    # #660: the idle threshold for the "not listening" hint is additive.
    assert payload["idle_after_s"] == 120.0
    assert payload["state_dir"] == str(tmp_path) and payload["token_file"].endswith("token")


def test_status_prints_an_older_hub_response_and_never_the_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#653: fields absent from an older hub read "not reported", and no mode leaks the token."""

    token = "super-secret-token"
    legacy: dict[str, Any] = {
        "repo_root": str(tmp_path),
        "url": "http://hub.test",
        "origin": "git@github.com:RoboNater/robomate.git",
        "forge": "github",
        "default_branch": "main",
        "workflow": {"status": "active", "headline": "Legacy run", "run_id": "r-1"},
        "orchestrator": None,
        "agents": [],
        "tasks": [],
        "pending_questions": 0,
        "operator_questions": 0,
    }
    monkeypatch.setattr(
        cli, "find_hub", lambda *args, **kwargs: HubEndpoint("http://hub.test", token)
    )
    monkeypatch.setattr(cli, "_rpc", lambda *args, **kwargs: legacy)
    monkeypatch.setattr(cli, "_hub_location", lambda *args: None)

    for kwargs in ({}, {"brief": True}, {"activity": True}, {"inbox": True}, {"notes": True}):
        cli._status(False, None, **kwargs)
        out = capsys.readouterr().out
        assert "State:     ACTIVE" in out
        assert "Step:      not reported by this hub" in out
        assert "PR:        not reported by this hub" in out
        assert "Gate:      not reported by this hub" in out
        assert "Hub: " in out or kwargs.get("brief")
        assert token not in out

    cli._status(True, None)
    payload = capsys.readouterr().out
    assert token not in payload
    assert json.loads(payload)["workflow"]["run_id"] == "r-1"

    # A current hub with no workflow reports the projection as empty, not missing.
    monkeypatch.setattr(
        cli,
        "_rpc",
        lambda *args, **kwargs: legacy | {"run": None, "gate": None, "workflow": None},
    )
    cli._status(False, None, brief=True)
    empty = capsys.readouterr().out
    assert "State:     NONE" in empty
    assert "Step:      none" in empty
    assert "PR:        none yet" in empty
    assert "Gate:      no gate reading yet" in empty


def test_status_headline_escapes_legacy_names_ids_and_state() -> None:
    """#653 r1-1: legacy rows cannot write escape sequences into the headline."""

    status: dict[str, Any] = {
        "workflow": {"status": "active\x1b[2J", "run_id": "r\x1b[31m"},
        "run": {
            "created": "2026-11-23T00:00:00Z",
            "age_s": 0,
            "pr_url": None,
            "head_sha": None,
            "approved_sha": None,
            "current_task": {
                "role": "reviewer",
                "assignee": "eve\x1b[2J",
                "head_sha": None,
                "review_round": 1,
            },
            "last_task": None,
        },
        "gate": None,
        "agents": [
            {
                "name": "bo\x1bb",
                "alive": True,
                "status": "busy",
                "stalled": False,
                "current_task": None,
                "activity": {"last_call": "await_assignment", "last_call_age_s": None},
            }
        ],
        "operator_questions": 0,
        "queue_length": 0,
    }

    text = "\n".join(cli._headline_lines(status, activity=True))

    assert "\x1b" not in text
    assert "\\x1b" in text
    assert "State:     ACTIVE" in text
    assert "Step:      REVIEWER r1 (eve" in text


def test_status_surfaces_sandbox_preflight_override_from_session_log(
    store: HubStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#554: robomate status shows when a local agent launched with sandbox preflight overridden."""

    store.register_worker("bob", AgentProfile(harness="claude-code"))
    store.register_worker("charlie", AgentProfile(harness="codex"))
    status = store.status_summary() | {
        "repo_root": str(tmp_path),
        "url": "http://hub.test",
        "origin": "o/r",
        "forge": "github",
        "default_branch": "main",
        "orchestrator": None,
        "hub_id": "hub-1",
        "workflow": {"id": "wf-1", "status": "active", "headline": "work"},
    }
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "charlie.jsonl").write_text(
        json.dumps(
            {
                "event": "start",
                "agent": "charlie",
                "hub_id": "hub-1",
                "workflow_id": "wf-1",
                "sandbox_check": "overridden",
                "sandbox_check_failure": "Sandbox check failed: nested user namespace",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (sessions / "bob.jsonl").write_text(
        json.dumps(
            {
                "event": "start",
                "agent": "bob",
                "hub_id": "hub-1",
                "workflow_id": "wf-1",
                "sandbox_check": "passed",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "find_hub", lambda *a, **kw: HubEndpoint("http://hub.test", "t"))
    monkeypatch.setattr(cli, "_rpc", lambda *a, **kw: status)
    monkeypatch.setattr(cli, "_hub_location", lambda *a: (tmp_path, tmp_path / "token"))

    cli._status(False, None)
    output = capsys.readouterr().out
    assert "WARNING: sandbox preflight overridden (running without proper sandboxing)" in output
    assert "nested user namespace" in output
    assert output.count("sandbox preflight overridden") == 1

    # Orchestrator override is surfaced too.
    status["orchestrator"] = {"name": "alice", "session": "s1", "alive": True}
    (sessions / "alice.jsonl").write_text(
        json.dumps(
            {
                "event": "start",
                "agent": "alice",
                "hub_id": "hub-1",
                "workflow_id": "wf-1",
                "sandbox_check": "overridden",
                "sandbox_check_failure": "bwrap missing",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    cli._status(False, None)
    orch_out = capsys.readouterr().out
    assert "bwrap missing" in orch_out
    assert orch_out.count("sandbox preflight overridden") == 2


def _wait_status(
    tmp_path: Path, hub_store: HubStore, harness: str = "claude-code"
) -> dict[str, Any]:
    """A hub.status reading with bob registered and room to inject his wait profile."""

    hub_store.register_worker("bob", AgentProfile(harness=harness, model="m"))
    return hub_store.status_summary() | {
        "repo_root": str(tmp_path),
        "url": "http://hub.test",
        "origin": "git@github.com:RoboNater/robomate.git",
        "forge": "github",
        "default_branch": "main",
        "hub_id": "hub-1",
        "orchestrator": None,
    }


@pytest.mark.parametrize(
    ("profile", "warned"),
    [
        (
            {
                "harness": "claude-code",
                "mode": "fallback",
                "max_hold_s": 100.0,
                "client_budget_s": None,
                "launch_mode": "print",
            },
            True,
        ),
        (
            {
                "harness": "codex",
                "mode": "headless",
                "max_hold_s": 285.0,
                "client_budget_s": 1900.0,
                "launch_mode": "headless",
            },
            True,
        ),
        (
            {
                "harness": "claude-code",
                "mode": "print",
                "max_hold_s": 1780.0,
                "client_budget_s": 1900.0,
                "launch_mode": "print",
            },
            False,
        ),
        (
            {
                "harness": "claude-code",
                "mode": "fallback",
                "max_hold_s": 100.0,
                "client_budget_s": None,
                "launch_mode": "interactive",
            },
            False,
        ),
        (
            {
                "harness": "claude-code",
                "mode": "fallback",
                "max_hold_s": 100.0,
                "client_budget_s": None,
            },
            False,
        ),
    ],
    ids=["print-fallback", "headless-short", "print-full", "interactive-fallback", "manual"],
)
def test_status_warns_only_when_a_launched_agents_hold_is_below_its_profile(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    profile: dict[str, Any],
    warned: bool,
) -> None:
    """#775: status names a fallback or short hold, and stays silent at the full profile."""

    hub_store = _status_hub(tmp_path, frozen_clock)
    status = _wait_status(tmp_path, hub_store, harness=str(profile["harness"]))
    next(agent for agent in status["agents"] if agent["name"] == "bob")["wait_profile"] = profile
    monkeypatch.setattr(cli, "find_hub", lambda *a, **kw: HubEndpoint("http://hub.test", "t"))
    monkeypatch.setattr(cli, "_rpc", lambda *a, **kw: status)
    monkeypatch.setattr(cli, "_hub_location", lambda *a: (tmp_path, tmp_path / "token"))

    cli._status(False, None)
    output = capsys.readouterr().out
    if not warned:
        assert "WARNING:" not in output
        return
    assert "WARNING:" in output
    hold = profile["max_hold_s"]
    assert f"negotiated a {hold:g} s hold" in output
    if profile["mode"] == "fallback":
        assert "(fallback)" in output
    assert f"below the {profile['launch_mode']} profile's" in output
    assert "HUB_MCP_TIMEOUT_S" in output and "HUB_MAX_WAIT_S" in output
    assert f"robomate install {profile['harness']}" in output


def test_status_warns_when_the_orchestrator_fell_back_from_her_profile(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#775: Alice's own negotiated profile is visible, including a fallback."""

    hub_store = _status_hub(tmp_path, frozen_clock)
    status = _wait_status(tmp_path, hub_store)
    status["orchestrator"] = {
        "name": "alice",
        "session": "s1",
        "last_seen": "2026-12-06T00:00:00+00:00",
        "wait_profile": {
            "harness": "claude-code",
            "mode": "fallback",
            "max_hold_s": 100.0,
            "client_budget_s": None,
            "launch_mode": "print",
        },
    }
    monkeypatch.setattr(cli, "find_hub", lambda *a, **kw: HubEndpoint("http://hub.test", "t"))
    monkeypatch.setattr(cli, "_rpc", lambda *a, **kw: status)
    monkeypatch.setattr(cli, "_hub_location", lambda *a: (tmp_path, tmp_path / "token"))

    cli._status(False, None)
    output = capsys.readouterr().out
    assert (
        "  WARNING: headless claude-code launch negotiated a 100 s hold (fallback),"
        " below the print profile's 1780 s"
    ) in output


def test_status_warns_for_a_known_mode_below_profile_without_a_launch_mode(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#852 r1-1: a known negotiated mode is compared even without a launch mode."""

    hub_store = _status_hub(tmp_path, frozen_clock)
    status = _wait_status(tmp_path, hub_store, harness="codex")
    next(agent for agent in status["agents"] if agent["name"] == "bob")["wait_profile"] = {
        "harness": "codex",
        "mode": "headless",
        "max_hold_s": 285.0,
        "client_budget_s": 300.0,
    }
    monkeypatch.setattr(cli, "find_hub", lambda *a, **kw: HubEndpoint("http://hub.test", "t"))
    monkeypatch.setattr(cli, "_rpc", lambda *a, **kw: status)
    monkeypatch.setattr(cli, "_hub_location", lambda *a: (tmp_path, tmp_path / "token"))

    cli._status(False, None)
    output = capsys.readouterr().out
    assert (
        "    WARNING: headless codex launch negotiated a 285 s hold, below the"
        " headless profile's 1800 s"
    ) in output
    assert "robomate install codex" in output


@pytest.mark.parametrize(
    ("profile", "noted"),
    [
        (
            {
                "harness": "claude-code",
                "mode": "fallback",
                "max_hold_s": 100.0,
                "client_budget_s": None,
            },
            True,
        ),
        (
            {
                "harness": "claude-code",
                "mode": "fallback",
                "max_hold_s": 100.0,
                "client_budget_s": None,
                "launch_mode": "unknown",
            },
            True,
        ),
        (
            {
                "harness": "codex",
                "mode": "headless",
                "max_hold_s": 1800.0,
                "client_budget_s": 1900.0,
            },
            False,
        ),
    ],
    ids=["manual", "unknown-launch-mode", "known-mode-full"],
)
def test_status_names_an_unjudged_fallback_without_a_warning(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    profile: dict[str, Any],
    noted: bool,
) -> None:
    """#852 r1-2: an unknown launch mode makes the fallback visible, not silent."""

    hub_store = _status_hub(tmp_path, frozen_clock)
    status = _wait_status(tmp_path, hub_store, harness=str(profile["harness"]))
    next(agent for agent in status["agents"] if agent["name"] == "bob")["wait_profile"] = profile
    monkeypatch.setattr(cli, "find_hub", lambda *a, **kw: HubEndpoint("http://hub.test", "t"))
    monkeypatch.setattr(cli, "_rpc", lambda *a, **kw: status)
    monkeypatch.setattr(cli, "_hub_location", lambda *a: (tmp_path, tmp_path / "token"))

    cli._status(False, None)
    output = capsys.readouterr().out
    assert "WARNING:" not in output
    line = "    wait profile: launch mode unknown, 100 s hold (fallback)"
    assert (line in output) is noted


def test_workspace_versions_match() -> None:
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    for pattern in project["tool"]["uv"]["workspace"]["members"]:
        for member in root.glob(pattern):
            metadata = tomllib.loads((member / "pyproject.toml").read_text(encoding="utf-8"))
            assert metadata["project"]["version"] == project["project"]["version"], member


def test_version_outside_checkout(tmp_path: Path) -> None:
    result = _run_cli([CLI, "--version"], cwd=tmp_path, capture_output=True)
    assert result.returncode == 0, result.stderr
    expected = f"robomate {version('robomate-cli')}"
    root = Path(__file__).resolve().parents[1]
    if (root / ".git").exists():
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, encoding="utf-8")
        expected += f" ({sha.strip()})"
    assert result.stdout.strip() == expected


def test_join_grant_cli_single_hub_auto_select_and_unbound_mcp_join(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """#809: single live hub auto-selects from outside checkout, mints <=6-char code & phrase."""

    root, env = repository
    outside = tmp_path / "outside"
    outside.mkdir()
    hub = start(root, env, "--name", "alpha")
    try:
        info = await_hub(root, hub)
        await_registry(env, lambda found: any(e.get("hub_id") == info["hub_id"] for e in found))

        # 1. Operator credential is required to mint.
        no_op_env = env | {"ROBOMATE_OPERATOR_TOKEN_FILE": str(tmp_path / "missing-op-token")}
        refused_op = _run_cli(
            [CLI, "grant", "--name", "bob", "--role", "implementer"],
            cwd=outside,
            env=no_op_env,
            capture_output=True,
        )
        assert refused_op.returncode != 0

        # 2. Single live hub resolves automatically from an unrelated directory without --hub.
        minted = _run_cli(
            [CLI, "grant", "--name", "bob", "--role", "implementer"],
            cwd=outside,
            env=env,
            capture_output=True,
        )
        assert minted.returncode == 0, minted.stderr
        assert "Hub: alpha" in minted.stdout
        assert "join robomate with grant " in minted.stdout
        assert " as bob, implementer" in minted.stdout

        # Mint another grant in JSON mode to inspect exact code & phrase, list, status, revoke.
        minted_json = _run_cli(
            [CLI, "grant", "--name", "bob", "--role", "implementer", "--json"],
            cwd=outside,
            env=env,
            capture_output=True,
        )
        assert minted_json.returncode == 0, minted_json.stderr
        payload = json.loads(minted_json.stdout)
        code = payload["grant"]
        assert len(code) <= 6 and code.isalnum()
        assert payload["join_phrase"] == f"join robomate with grant {code} as bob, implementer"

        listed = _run_cli(
            [CLI, "grant", "--list", "--json"], cwd=outside, env=env, capture_output=True
        )
        assert listed.returncode == 0, listed.stderr
        active = json.loads(listed.stdout)
        assert any(item["grant_id"] == payload["grant_id"] for item in active)
        assert code not in listed.stdout  # secrets are never listed

        status_out = _run_cli(
            [CLI, "status", "--hub", "alpha"], cwd=outside, env=env, capture_output=True
        )
        assert status_out.returncode == 0, status_out.stderr
        assert "Active join grants:" in status_out.stdout

        # Revoke a separate grant and verify it is refused on join.
        to_revoke = json.loads(
            _run_cli(
                [CLI, "grant", "--name", "eve", "--role", "reviewer", "--json"],
                cwd=outside,
                env=env,
                capture_output=True,
            ).stdout
        )
        revoked = _run_cli(
            [CLI, "grant", "--revoke", to_revoke["grant_id"]],
            cwd=outside,
            env=env,
            capture_output=True,
        )
        assert revoked.returncode == 0, revoked.stderr
        assert "Revoked join grant" in revoked.stdout

        # 3. Unbound robomate mcp bridge (no --allow-hub-selection, no pin) joins with grant.
        worker_env = {
            key: value
            for key, value in env.items()
            if not key.startswith(("ROBOMATE_HUB_", "ROBOMATE_TOKEN"))
            and key not in ("AGENT_NAME", "ROBOMATE_OPERATOR_TOKEN_FILE")
        }
        with _mcp_worker_bridge(outside, worker_env) as call:
            # Revoked grant is refused.
            bad = call(
                "join",
                {"name": "eve", "role": "reviewer", "join_grant": to_revoke["grant"]},
            )
            assert bad.get("isError") is True
            assert "revoked" in bad["content"][0]["text"].lower()

            # Valid short grant succeeds and binds only to alpha without exposing bearer token.
            joined = call(
                "join",
                {"name": "bob", "role": "implementer", "join_grant": code},
            )
            assert not joined.get("isError"), joined
            joined_body = json.loads(joined["content"][0]["text"])
            assert joined_body["status"] == "registered"
            assert joined_body["join_route"] == "grant"
            assert joined_body["hub"]["name"] == "alpha"

            who = call("whoami", {})
            assert not who.get("isError"), who
            who_body = json.loads(who["content"][0]["text"])
            assert who_body["joined"] is True
            assert who_body["join_route"] == "grant"
            assert who_body["token_file"] is None

        # 4. Reusing the consumed grant on a fresh unbound bridge is refused, and
        #    join(hub=...) without a grant stays refused (#526).
        with _mcp_worker_bridge(outside, worker_env) as call:
            reused = call(
                "join",
                {"name": "bob", "role": "implementer", "join_grant": code},
            )
            assert reused.get("isError") is True
            assert "already been redeemed" in reused["content"][0]["text"].lower()

            no_grant = call("join", {"name": "bob", "role": "implementer", "hub": "alpha"})
            assert no_grant.get("isError") is True
            assert "this robomate bridge has no hub" in no_grant["content"][0]["text"]

        stop(root, env, hub)
    finally:
        if hub.poll() is None:
            hub.terminate()
            hub.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_join_grant_cli_multiple_hubs_numbered_selection_and_secure_alias(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """#809: multiple live hubs print one-per-line numbered list; -n N and join-grant --secure."""

    root, env = repository
    wt_b = tmp_path / "wt-beta"
    wt_c = tmp_path / "wt-gamma"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(wt_b), "origin/main"], cwd=root, check=True
    )
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(wt_c), "origin/main"], cwd=root, check=True
    )
    outside = tmp_path / "outside"
    outside.mkdir()

    hub_a = start(root, env, "--name", "hub-alpha")
    hub_b = start(wt_b, env, "--name", "hub-beta")
    hub_c = start(wt_c, env, "--name", "hub-gamma")
    hubs = [(root, hub_a), (wt_b, hub_b), (wt_c, hub_c)]
    try:
        info_a = await_hub(root, hub_a)
        info_b = await_hub(wt_b, hub_b)
        info_c = await_hub(wt_c, hub_c)
        expected_ids = {info_a["hub_id"], info_b["hub_id"], info_c["hub_id"]}
        await_registry(
            env, lambda found: expected_ids <= {e.get("hub_id") for e in found if e.get("pid")}
        )

        # 1. Ambiguous bare `robomate grant` lists all 3 live hubs one per line with ls hint.
        ambiguous = _run_cli(
            [CLI, "grant", "--name", "bob", "--role", "implementer"],
            cwd=outside,
            env=env,
            capture_output=True,
        )
        assert ambiguous.returncode != 0
        lines = [line.strip() for line in ambiguous.stderr.splitlines() if line.strip()]
        assert "There are currently 3 live hubs:" in lines
        assert "1. hub-alpha" in lines
        assert "2. hub-beta" in lines
        assert "3. hub-gamma" in lines
        assert "Use 'robomate ls' for more details." in lines

        # 2. Numeric selection `-n 2` selects hub-beta without a hub ID.
        short_b = _run_cli(
            [CLI, "grant", "-n", "2", "--name", "bob", "--role", "implementer", "--json"],
            cwd=outside,
            env=env,
            capture_output=True,
        )
        assert short_b.returncode == 0, short_b.stderr
        short_payload = json.loads(short_b.stdout)
        assert short_payload["hub_id"] == info_b["hub_id"]
        assert short_payload["hub_name"] == "hub-beta"
        assert len(short_payload["grant"]) <= 6

        # 3. `robomate join-grant --secure -n 2` mints a self-locating UUID-style grant.
        secure_b = _run_cli(
            [
                CLI,
                "join-grant",
                "--secure",
                "-n",
                "2",
                "--name",
                "charlie",
                "--role",
                "reviewer",
                "--json",
            ],
            cwd=outside,
            env=env,
            capture_output=True,
        )
        assert secure_b.returncode == 0, secure_b.stderr
        secure_payload = json.loads(secure_b.stdout)
        assert secure_payload["token_kind"] == "secure"
        assert secure_payload["grant"].startswith(f"rbm-join:{info_b['hub_id']}:")
        assert len(secure_payload["grant"]) > 40

        # 4. Unbound MCP bridges join hub-beta via both the short code and secure token.
        worker_env = {
            key: value
            for key, value in env.items()
            if not key.startswith(("ROBOMATE_HUB_", "ROBOMATE_TOKEN"))
            and key not in ("AGENT_NAME", "ROBOMATE_OPERATOR_TOKEN_FILE")
        }
        with _mcp_worker_bridge(outside, worker_env) as call:
            joined_bob = call(
                "join",
                {"name": "bob", "role": "implementer", "join_grant": short_payload["grant"]},
            )
            assert not joined_bob.get("isError"), joined_bob
            assert json.loads(joined_bob["content"][0]["text"])["hub"]["name"] == "hub-beta"

        with _mcp_worker_bridge(outside, worker_env) as call:
            joined_charlie = call(
                "join",
                {"name": "charlie", "role": "reviewer", "join_grant": secure_payload["grant"]},
            )
            assert not joined_charlie.get("isError"), joined_charlie
            assert json.loads(joined_charlie["content"][0]["text"])["hub"]["name"] == "hub-beta"

        for checkout, proc in hubs:
            stop(checkout, env, proc)
    finally:
        for _checkout, proc in hubs:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def test_join_grant_cli_adopt_workspace_and_start_from_end_to_end(
    repository: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """#809: --adopt-workspace adopts live session checkout in place with uncommitted work."""

    root, env = repository
    proto_wt = tmp_path / "live-proto"
    subprocess.run(
        ["git", "worktree", "add", "-b", "proto/live", str(proto_wt), "origin/main"],
        cwd=root,
        check=True,
    )
    (proto_wt / "README.md").write_text("uncommitted prototype edit\n", encoding="utf-8")

    hub = start(root, env, "--name", "adopt-e2e")
    try:
        info = await_hub(root, hub)
        await_registry(env, lambda found: any(e.get("hub_id") == info["hub_id"] for e in found))

        minted = _run_cli(
            [
                CLI,
                "grant",
                "--name",
                "bob",
                "--role",
                "implementer",
                "--adopt-workspace",
                "--start-from",
                "proto/live",
                "--json",
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
        )
        assert minted.returncode == 0, minted.stderr
        payload = json.loads(minted.stdout)
        assert payload["adopt_workspace"] is True
        assert payload["start_from"] == "proto/live"

        worker_env = {
            key: value
            for key, value in env.items()
            if not key.startswith(("ROBOMATE_HUB_", "ROBOMATE_TOKEN"))
            and key not in ("AGENT_NAME", "ROBOMATE_OPERATOR_TOKEN_FILE")
        }
        with _mcp_worker_bridge(proto_wt, worker_env) as call:
            joined = call(
                "join",
                {"name": "bob", "role": "implementer", "join_grant": payload["grant"]},
            )
            assert not joined.get("isError"), joined
            body = json.loads(joined["content"][0]["text"])
            assert body["workspace_kind"] == "adopted"
            assert Path(body["workspace_path"]).resolve() == proto_wt.resolve()
            assert body["start_from"] == "proto/live"
            assert body["join_route"] == "grant"

        stop(root, env, hub)
    finally:
        if hub.poll() is None:
            hub.terminate()
            hub.wait(timeout=PROCESS_EXIT_TIMEOUT_S)
