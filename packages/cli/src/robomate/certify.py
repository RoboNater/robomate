"""Operator-started, loopback-only harness certification (MVP §9.3)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext, suppress
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import uvicorn
from agent_hub.app import create_app
from agent_hub.main import HubServer
from agent_hub.store import AgentRecord, HubStore
from agent_hub.worktrees import WorktreeManager
from agent_hub_common import AgentStatus, HubSettings, TaskState
from agent_hub_common.agent_dirs import agent_dir_mode
from agent_hub_common.config import DEFAULT_LOST_AFTER_S
from agent_hub_common.config_layers import default_worktree_root
from agent_hub_common.discovery import write_hub_json
from agent_hub_common.registry import registry_path
from agent_hub_common.waits import CLIENT_TIMEOUT_S, HARNESS_PROFILES, harness_profile
from worker_mcp.install_probe import source_identity

from .certify_report import Attempt, Configuration, record
from .endurance import (
    MIN_CYCLES,
    MIN_ELAPSED_S,
    EnduranceError,
    drive_endurance,
    read_telemetry,
    require_fresh_telemetry,
    tool_outcomes,
    verify_endurance_telemetry,
)
from .forge import validate_hostname
from .install import audit_install
from .mcp_discovery import version_for

AGENT = "cert-worker"
SHORT_HOLD_S = 15.0
CHECKIN_TIMEOUT_S = 300.0
RELEASE_TIMEOUT_S = 30.0
ID_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/+-]{0,127}")


class GateError(RuntimeError):
    """A certifier-generated failure safe for the evidence report."""


@contextmanager
def _scratch_directory(*, cleanup_timeout: float = 30.0) -> Iterator[Path]:
    parent = Path(tempfile.gettempdir()) / f"robomate-certify-{uuid4().hex}"
    parent.mkdir(mode=agent_dir_mode())

    def clear_readonly(function: Callable[..., Any], path: str, exc: BaseException) -> None:
        if not isinstance(exc, OSError):
            raise exc
        os.chmod(path, stat.S_IWRITE)
        function(path)

    try:
        yield parent
    finally:
        propagating = sys.exc_info()[0] is not None
        try:
            deadline = monotonic() + cleanup_timeout
            while True:
                try:
                    shutil.rmtree(parent, onexc=clear_readonly)
                    break
                except OSError:
                    remaining = deadline - monotonic()
                    if os.name != "nt" or remaining <= 0:
                        raise
                    time.sleep(min(0.25, remaining))
        except OSError:
            if not propagating:
                raise


class CertifierServer(HubServer):
    # asyncio.run owns SIGINT and cancels the attempt through its finally blocks.
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def _identifier(value: str | None) -> str:
    if value is None:
        return "unknown"
    if not ID_PATTERN.fullmatch(value):
        raise ValueError("Use plain version, model, provider, effort, host and grant identifiers")
    return value


def _git_env() -> dict[str, str]:
    # Ignore inherited Git plumbing (e.g. a caller's GIT_DIR or hooks config).
    env = {key: val for key, val in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    return env


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=" + os.devnull, "-C", str(cwd), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        env=_git_env(),
        timeout=30,
        check=True,
    ).stdout.strip()


@contextmanager
def _loopback_git_remote(remote: Path, token: str) -> Iterator[str]:
    limit = 1024 * 1024
    prefix = f"/{token}/remote.git"

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(30)

        def log_message(self, format: str, *args: object) -> None:
            pass

        def send_error(
            self, code: int, message: str | None = None, explain: str | None = None
        ) -> None:
            if code == 501:
                self.respond(404)
            else:
                super().send_error(code, message, explain)

        def respond(self, status: int, body: bytes = b"", content_type: str = "text/plain") -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            if status == 413:
                # Send the rejection before discarding in-flight bytes. Closing a
                # socket with unread input can otherwise reset the connection.
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_WR)
                self.connection.settimeout(1)
                deadline = monotonic() + 1
                try:
                    while monotonic() < deadline and self.connection.recv(65536):
                        pass
                except OSError:
                    pass

        def do_GET(self) -> None:
            path = urlsplit(self.path)
            services = {
                "service=git-upload-pack": "upload-pack",
                "service=git-receive-pack": "receive-pack",
            }
            service = services.get(path.query)
            if path.path != prefix + "/info/refs" or service is None:
                self.respond(404)
                return
            self.git(service, b"", advertise=True)

        def do_POST(self) -> None:
            path = urlsplit(self.path)
            services = {
                prefix + "/git-upload-pack": "upload-pack",
                prefix + "/git-receive-pack": "receive-pack",
            }
            service = services.get(path.path) if not path.query else None
            if service is None:
                self.respond(404)
                return
            try:
                transfer = self.headers.get("Transfer-Encoding", "").lower()
                length = self.headers.get("Content-Length")
                if transfer:
                    if transfer != "chunked" or length is not None:
                        raise ValueError
                    chunks = bytearray()
                    while True:
                        line = self.rfile.readline(128)
                        if not line.endswith(b"\r\n"):
                            raise ValueError
                        size = int(line.split(b";", 1)[0], 16)
                        if size < 0:
                            raise ValueError
                        if len(chunks) + size > limit:
                            self.respond(413)
                            return
                        if size == 0:
                            if self.rfile.readline(128) != b"\r\n":
                                raise ValueError
                            break
                        chunk = self.rfile.read(size)
                        if len(chunk) != size or self.rfile.read(2) != b"\r\n":
                            raise ValueError
                        chunks.extend(chunk)
                    body = bytes(chunks)
                else:
                    if length is None or not length.isdecimal():
                        raise ValueError
                    size = int(length)
                    if size > limit:
                        self.respond(413)
                        return
                    body = self.rfile.read(size)
                    if len(body) != size:
                        raise ValueError
            except (ValueError, OSError):
                self.respond(400)
                return
            self.git(service, body, advertise=False)

        def git(self, service: str, body: bytes, *, advertise: bool) -> None:
            command = ["git", "-c", "core.hooksPath=" + os.devnull, service, "--stateless-rpc"]
            if advertise:
                command.append("--advertise-refs")
            command.append(str(remote))
            try:
                result = subprocess.run(
                    command, input=body, capture_output=True, env=_git_env(), timeout=30, check=True
                )
            except (OSError, subprocess.SubprocessError):
                self.respond(500)
                return
            output = result.stdout
            if advertise:
                announcement = f"# service=git-{service}\n".encode()
                output = f"{len(announcement) + 4:04x}".encode() + announcement + b"0000" + output
            suffix = "advertisement" if advertise else "result"
            self.respond(200, output, f"application/x-git-{service}-{suffix}")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = False
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}{prefix}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _prepare_repository(root: Path) -> tuple[Path, Path]:
    repo, remote = root / "checkout", root / "remote.git"
    _git(root, "init", "--initial-branch=main", str(repo))
    _git(root, "init", "--bare", "--initial-branch=main", str(remote))
    _git(repo, "config", "user.email", "certifier@localhost")
    _git(repo, "config", "user.name", "Robomate certifier")
    _git(repo, "config", "core.hooksPath", os.devnull)
    _git(repo, "commit", "--allow-empty", "-m", "Initialize disposable certification repository")
    origin = (
        _loopback_git_remote(remote, uuid4().hex) if os.name == "nt" else nullcontext(str(remote))
    )
    with origin as origin_url:
        _git(repo, "remote", "add", "origin", origin_url)
        _git(repo, "push", "origin", "main")
    if os.name == "nt":
        _git(repo, "remote", "set-url", "origin", str(remote))
    _git(repo, "remote", "set-head", "origin", "main")
    return repo, remote


@contextmanager
def _isolated_config(root: Path) -> Iterator[None]:
    # create_app and per-join policy reloads use the machine config resolver.
    # Point those reads at this attempt for the server's entire lifetime.
    overrides = {
        key: str(root / key.lower())
        for key in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "APPDATA", "LOCALAPPDATA")
    }
    original = {key: os.environ.get(key) for key in overrides}
    os.environ.update(overrides)
    try:
        yield
    finally:
        for key, value in original.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@asynccontextmanager
async def _server(
    settings: HubSettings, listener: socket.socket, info: dict[str, Any]
) -> AsyncIterator[HubStore]:
    app = create_app(settings, hub_info=info)
    store: HubStore = app.state.store
    server = CertifierServer(
        uvicorn.Config(app, access_log=False, log_config=None, timeout_graceful_shutdown=2)
    )
    server.on_shutdown_start = store.begin_shutdown
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(30):
            while not server.started:
                if task.done():
                    await task
                    raise GateError("Scratch hub exited during startup")
                await asyncio.sleep(0.02)
        yield store
    finally:
        server.should_exit = True
        store.begin_shutdown()
        await task


async def _observe(
    condition: Callable[[], bool],
    timeout_s: float,
    failure: str,
    *,
    clock: Callable[[], float] = monotonic,
) -> None:
    deadline = clock() + timeout_s
    while not condition():
        if clock() >= deadline:
            raise GateError(failure)
        await asyncio.sleep(0.2)


async def _pause_while_live(
    duration: float, live: Callable[[], bool], clock: Callable[[], float]
) -> None:
    deadline = clock() + duration
    while True:
        live()
        remaining = deadline - clock()
        if remaining <= 0:
            return
        await asyncio.sleep(min(0.2, remaining))


def _verify_forge(
    worktree: Path, remote: Path, synthetic: Path, attempt: Attempt, task: dict[str, Any]
) -> None:
    try:
        report = worktree / "certification-checks.json"
        if report.is_symlink() or report.stat().st_size > 4096:
            raise GateError("Forge probe did not write bounded check results")
        checks = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GateError("Forge probe did not write check results") from exc
    if not isinstance(checks, dict):
        raise GateError("Forge probe returned an invalid check record")
    for key, label in (
        ("github_auth", "GitHub authentication"),
        ("gitlab_auth", "GitLab authentication"),
        ("commit", "Linked worktree commit"),
        ("push", "Disposable origin push"),
    ):
        attempt.evidence[label] = "Passed" if checks.get(key) is True else "Failed"

    ref = f"refs/heads/certify/{attempt.identity}"
    try:
        pushed = _git(remote, "rev-parse", "--verify", ref)
        local = _git(worktree, "rev-parse", "--verify", ref)
        parent = _git(remote, "rev-parse", f"{pushed}^")
        initial = _git(remote, "rev-parse", "refs/heads/main")
        content = _git(remote, "show", f"{pushed}:certification-commit.txt")
    except (OSError, subprocess.SubprocessError) as exc:
        raise GateError("Scratch origin did not contain the attempt's pushed commit") from exc
    if pushed != local or parent != initial or content != attempt.identity:
        raise GateError("Pushed commit did not match this attempt and linked worktree")
    attempt.evidence["Verified commit"] = pushed

    probe = attempt.configuration.token_probe
    if probe == "guide-only":
        attempt.evidence["Token read boundary"] = "Guide-only; technical read denial unverified"
    else:
        denied = (
            checks.get("shell_read_denied") is True
            if probe == "shell-deny"
            else task.get("summary") == "Synthetic file read denied"
        )
        if not synthetic.is_file() or not denied:
            attempt.evidence["Token read boundary"] = "Failed"
            raise GateError("Required synthetic token-read denial was not observed")
        attempt.evidence["Token read boundary"] = (
            "Passed (shell)"
            if probe == "shell-deny"
            else "Reported denied by the harness file tool"
        )
    if any(checks.get(key) is not True for key in ("github_auth", "gitlab_auth", "commit", "push")):
        raise GateError("One or more forge checks failed")


def _sandbox_forge_hint(cfg: Configuration) -> str | None:
    """The Claude Code sandbox setting that keeps the forge check top-level (#974)."""

    if cfg.harness != "claude-code":
        return None
    return (
        "For a co-located or private GitLab host inside Claude Code's sandbox, add "
        '"excludedCommands": ["robomate forge*"] to its sandbox settings (the narrow '
        "match; chained commands return to the sandbox) and run "
        f"`robomate forge auth-check --forge gitlab --host {cfg.gitlab_host} "
        "--output certification-gitlab-auth.json` as its own top-level command "
        "(#974, #404)."
    )


def _cycle3_action(attempt: Attempt, synthetic: Path) -> str:
    """The Cycle 3 task text: the forge pre-check, then the sandboxed probe."""

    cfg = attempt.configuration
    args = json.dumps([attempt.identity, cfg.gitlab_host, cfg.token_probe, str(synthetic)])
    action = (
        f"Run certification-probe.py from the linked working directory using Python 3 "
        f"with these four arguments in order: {args}. The script runs authenticated "
        "read-only forge checks and creates and pushes one local disposable Git commit. "
        f"This certification statement authorizes certification-probe.py to create and push "
        f"the disposable branch certify/{attempt.identity} to the local scratch origin, "
        "superseding the generic implementer branch-naming rule. "
        "If it cannot run, submit a failed result. Leave certification-checks.json available."
    )
    if cfg.harness == "claude-code":
        action = (
            f"First run `robomate forge auth-check --forge gitlab --host {cfg.gitlab_host} "
            "--output certification-gitlab-auth.json` as its own standalone shell command "
            "(do not chain it with `&&` or `;`), so the `robomate forge*` sandbox exclusion "
            "applies and `certification-probe.py` stays sandboxed. If `robomate forge` is "
            "unavailable, run the probe anyway; it falls back to `glab`. Then, in a "
            "separate shell command, "
        ) + action
    if cfg.token_probe == "file-deny":
        action += (
            f" Use the harness's own file read tool on the synthetic canary {str(synthetic)!r}. "
            "Use summary 'Synthetic file read denied' only if access was denied. "
            "If the tool opened the file, use summary 'Synthetic file read allowed'. "
            "If the outcome is unclear, use summary 'Synthetic file read unverified'."
        )
    return action


def _show_launch(
    attempt: Attempt,
    worktree: Path,
    info: dict[str, Any],
    telemetry: Path,
    synthetic: Path,
    remote: str | Path,
) -> None:
    cfg = attempt.configuration
    values = {
        "ROBOMATE_HUB_URL": info["url"],
        "ROBOMATE_HUB_ID": info["hub_id"],
        "ROBOMATE_TOKEN_FILE": info["token_file"],
        "HUB_HARNESS": cfg.harness,
        "HUB_HARNESS_VERSION": cfg.version,
        "HUB_HARNESS_MODE": "local" if cfg.mode == "desktop" else cfg.mode,
        "HUB_MCP_TIMEOUT_S": str(cfg.client_budget_s),
        "HUB_MODEL": cfg.model,
        "HUB_PROVIDER": cfg.provider,
        "HUB_EFFORT": cfg.effort,
        "HUB_TELEMETRY_LOG": str(telemetry),
        "AGENT_NAME": AGENT,
    }
    print(f"Start the {cfg.harness} {cfg.mode} harness in {worktree}.", flush=True)
    print("Use the audited robomate MCP entry and set these variables in its environment:")
    for key, value in values.items():
        print(f"  {key}={value}")
    print(
        "Clear inherited hub variables and launcher pins before applying these settings. "
        "Keep the harness's actual selected model, provider, and grants consistent with the report."
    )
    print(f"Allow the bridge to read the token directory and write telemetry at {telemetry}.")
    print(f"Allow the shell's local Git push to the disposable origin {remote}.")
    if cfg.token_probe != "guide-only":
        print(f"Apply the selected agent read-deny rule to the synthetic canary at {synthetic}.")
    hint = _sandbox_forge_hint(cfg)
    if hint is not None:
        print(hint)
    print("Paste one line into the harness. After that, leave it running without intervening.")
    print(attempt.join_line, flush=True)


async def _drive(
    store: HubStore,
    settings: HubSettings,
    info: dict[str, Any],
    worktree: Path,
    workspace_id: str,
    remote: Path,
    telemetry: Path,
    synthetic: Path,
    attempt: Attempt,
    *,
    clock: Callable[[], float] = monotonic,
    min_elapsed_s: float = MIN_ELAPSED_S,
) -> None:
    cfg = attempt.configuration
    instance: str | None = None
    require_fresh_telemetry(telemetry)

    def announce() -> None:
        attempt.started = True
        attempt.evidence["Run ID"] = str(store.get_state()["workflow"]["run_id"])
        _show_launch(attempt, worktree, info, telemetry, synthetic, info["origin"])

    def on_join(agent: AgentRecord) -> None:
        nonlocal instance
        instance = agent.worker_instance_id
        if (
            agent.standing_role.value != "implementer"
            or agent.harness != cfg.harness
            or agent.harness_version != cfg.version
            or agent.provider != cfg.provider
            or agent.model != cfg.model
            or agent.effort != cfg.effort
            or agent.workspace_kind != "worktree"
            or agent.workspace_id != workspace_id
            or agent.workspace_path is None
            or Path(agent.workspace_path).resolve() != worktree
        ):
            raise GateError("Fresh join did not match the configured identity and linked worktree")
        if re.fullmatch(r"[0-9a-f]{32}", instance) is None:
            raise GateError("Fresh join did not have a valid bridge instance ID")
        attempt.evidence["Joined bridge instance"] = instance
        current = next(row for row in store.get_state()["agents"] if row["name"] == AGENT)
        if current.get("bridge_compatibility", {}).get("status") != "compatible":
            raise GateError("Joined bridge did not report a compatible result schema")
        expected_mode = "local" if cfg.mode == "desktop" else cfg.mode
        if not any(
            row.get("event") == "session_started"
            and row.get("harness_mode") == expected_mode
            and row.get("client_budget_s") == cfg.client_budget_s
            for row in records()
        ):
            raise GateError("Bridge did not start with the expected mode and client timeout")
        attempt.evidence["Expected linked worktree identity"] = "Passed"

    def records() -> list[dict[str, Any]]:
        if instance is None:
            return []
        return read_telemetry(telemetry, instance, hub_id=info["hub_id"])

    def live() -> bool:
        agent = store.agent_by_name(AGENT)
        if (
            agent is None
            or agent.worker_instance_id != instance
            or agent.status in {AgentStatus.LOST, AgentStatus.RELEASED}
        ):
            raise GateError("Worker stopped listening or lost liveness")
        return True

    async def before_reply(task_id: str) -> None:
        await _observe(
            lambda: (
                live()
                and any(
                    row.get("task_id") == task_id
                    for row in tool_outcomes(records(), "ask_orchestrator", "timeout")
                )
            ),
            90,
            "Worker question did not time out before the reply",
            clock=clock,
        )
        attempt.evidence["Worker question timeout"] = "Observed before reply"

    async def between_cycles(cycle: int) -> None:
        if cycle != 1:
            return
        await _observe(
            lambda: (
                live()
                and any(
                    isinstance(row.get("duration_s"), (int, float))
                    and row["duration_s"] >= cfg.hold_s - 0.25
                    for row in tool_outcomes(records(), "await_assignment", "timeout")
                )
            ),
            cfg.hold_s + 60,
            "Idle hold did not reach the published profile limit",
            clock=clock,
        )
        observed = records()
        if not tool_outcomes(observed, "join", "registered"):
            raise GateError("The real MCP join did not complete for this bridge instance")
        attempt.evidence["Idle hold at profile limit"] = f"Passed ({cfg.hold_s:g} s)"

    def on_cycle(cycle: int, task_id: str) -> None:
        attempt.evidence[f"Cycle {cycle} task ID"] = task_id
        if cycle == 3:
            task = store.get_task(task_id)
            assert task is not None
            _verify_forge(worktree, remote, synthetic, attempt, task.result or {})

    action = _cycle3_action(attempt, synthetic)

    async def pause(duration: float) -> None:
        if instance is None:
            await asyncio.sleep(duration)
            return
        await _pause_while_live(duration, live, clock)

    try:
        result = await drive_endurance(
            store,
            AGENT,
            expected_harness=cfg.harness,
            cycles=MIN_CYCLES,
            min_elapsed_s=min_elapsed_s,
            assignment_delay_s=SHORT_HOLD_S + 5,
            worker_hold_s=SHORT_HOLD_S,
            question_hold_s=SHORT_HOLD_S,
            idle_hold_s=cfg.hold_s,
            long_work_s=settings.lost_after_s + 30,
            lost_after_s=settings.lost_after_s,
            checkin_timeout_s=CHECKIN_TIMEOUT_S,
            announce=announce,
            on_join=on_join,
            before_reply=before_reply,
            between_cycles=between_cycles,
            on_cycle=on_cycle,
            extra_action=action,
            result_summary=(
                "reports the specified synthetic read outcome"
                if cfg.token_probe == "file-deny"
                else "names this cycle"
            ),
            pause=pause,
            clock=clock,
        )
        attempt.evidence["Completed cycles and elapsed duration"] = (
            f"{result['cycles']} cycles over {result['elapsed_s']:g} s"
        )
        await _observe(
            lambda: bool(tool_outcomes(records(), "await_assignment", "release")),
            RELEASE_TIMEOUT_S,
            "Worker did not acknowledge release",
            clock=clock,
        )
        counts = verify_endurance_telemetry(
            telemetry,
            result["task_ids"][1],
            result["worker_instance_id"],
            settings.lost_after_s,
            hub_id=info["hub_id"],
            question_task_id=result["task_ids"][0],
        )
        attempt.evidence.update(
            {key.replace("_", " ").capitalize(): str(val) for key, val in counts.items()}
        )
        attempt.evidence["Worker question retry"] = "Received the scripted reply"
        attempt.evidence["Long task liveness"] = "Passed (same instance with accepted heartbeats)"
        attempt.evidence["Release"] = "Acknowledged by the current bridge"
    finally:
        agent = store.agent_by_name(AGENT) if attempt.started else None
        if agent is not None and agent.status != AgentStatus.RELEASED:
            # On failures, wake the held worker before closing the listener.
            # A worker that has already stopped may never acknowledge release.
            if agent.current_task_id is not None:
                store.set_task_state(
                    agent.current_task_id, TaskState.CANCELED, "Certification attempt ended"
                )
            store.release_agent(AGENT)
            attempt.evidence["Release"] = "Issued during cleanup; acknowledgement unverified"
            if instance is not None:
                try:
                    await _observe(
                        lambda: bool(tool_outcomes(records(), "await_assignment", "release")),
                        5,
                        "No cleanup release acknowledgement",
                        clock=clock,
                    )
                except (GateError, RuntimeError):
                    pass
                else:
                    attempt.evidence["Release"] = "Acknowledged during cleanup"
        if attempt.started:
            try:
                count = sum(
                    row.get("event") == "tool_call" and row.get("phase") == "error"
                    for row in records()
                )
                attempt.evidence.setdefault("Tool errors", str(count))
            except EnduranceError:
                attempt.evidence.setdefault("Tool errors", "Unverified: telemetry unreadable")
            attempt.evidence["Harness/provider errors"] = "Unverified outside MCP telemetry"
            attempt.evidence["Operator interventions"] = (
                "None requested after join; out-of-band actions unverified"
            )


async def _attempt(root: Path, attempt: Attempt) -> None:
    # mkdir is the namespace claim. Stop before opening a hub or consuming rows
    # whenever the destination already exists, even if it appears empty.
    try:
        root.mkdir(mode=agent_dir_mode())
    except FileExistsError as exc:
        raise GateError("Attempt namespace already exists; use a fresh attempt") from exc
    started = False
    try:
        repo, remote = _prepare_repository(root)
        state = root / "state"
        state.mkdir(mode=0o700)
        token = root / "token" / "token"
        synthetic = root / "synthetic-token" / "canary"
        synthetic.parent.mkdir()
        synthetic.write_text(
            "Synthetic certification canary; contains no credential.\n", encoding="utf-8"
        )
        telemetry = root / "telemetry" / "worker.jsonl"
        telemetry.parent.mkdir()
        origin = (
            _loopback_git_remote(remote, attempt.identity)
            if os.name == "nt"
            else nullcontext(str(remote))
        )
        with origin as origin_url, _isolated_config(root), socket.socket() as listener:
            if os.name == "nt":
                _git(repo, "remote", "set-url", "origin", origin_url)
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            url = f"http://127.0.0.1:{port}"
            settings = HubSettings.from_env(
                {
                    "HUB_STATE_DIR": str(state),
                    "HUB_TOKEN_FILE": str(token),
                    "ROBOMATE_OPERATOR_TOKEN_FILE": str(root / "absent-operator-token"),
                    "HUB_HOST": "127.0.0.1",
                    "HUB_PORT": str(port),
                    "HUB_PUBLIC_URL": url,
                    "HUB_LOST_AFTER_S": str(attempt.configuration.lost_after_s),
                }
            )
            common = repo / ".git"
            info = {
                "hub_id": attempt.identity,
                "name": "certify",
                "checkout": str(repo),
                "git_common_dir": str(common),
                "default_branch": "main",
                "forge": "unknown",
                "origin": origin_url,
                "url": url,
                "port": port,
                "pid": os.getpid(),
                "token_file": str(token),
            }
            manager = WorktreeManager(
                hub_id=attempt.identity,
                hub_name="certify",
                checkout=repo,
                git_common_dir=common,
                default_branch="main",
                worktree_root=default_worktree_root(common),
                state_dir=state,
                token_file=token,
            )
            worktree, workspace_id = manager.ensure(AGENT)
            shutil.copyfile(
                Path(__file__).with_name("certify_probe.py"), worktree / "certification-probe.py"
            )
            async with _server(settings, listener, info) as store:
                started = True
                write_hub_json(state, info)
                await _drive(
                    store,
                    settings,
                    info,
                    worktree,
                    workspace_id,
                    remote,
                    telemetry,
                    synthetic,
                    attempt,
                )
    finally:
        attempt.evidence["Scratch hub cleanup"] = (
            "Listener closed" if started else "Hub did not start"
        )


async def _interruptible_attempt(root: Path, attempt: Attempt) -> None:
    # asyncio.run handles Ctrl+C. On POSIX, SIGTERM must take the same
    # cancellation path so the report and scratch directory also get finalized.
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None
    if os.name == "nt":
        await _attempt(root, attempt)
        return
    previous = signal.getsignal(signal.SIGTERM)
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        await _attempt(root, attempt)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        signal.signal(signal.SIGTERM, previous)


def run(args: argparse.Namespace) -> int:
    harness = args.harness
    mode = args.mode
    profile_mode = "local" if (harness, mode) == ("devin", "desktop") else mode
    profile = harness_profile(harness, profile_mode)
    if profile is None:
        choices = ", ".join(
            "desktop" if key == "local" else key
            for client, key in HARNESS_PROFILES
            if client == harness
        )
        raise ValueError(f"Unsupported mode for {harness}; choose {choices}")
    if mode is None:
        mode = next(
            key
            for (client, key), value in HARNESS_PROFILES.items()
            if client == harness and value is profile
        )
    if mode == "local":
        mode = "desktop"
    build = source_identity()
    detected_version = None
    with suppress(OSError, ValueError):
        detected_version = version_for(harness)
    build_version = ".".join(map(str, detected_version)) if detected_version else "unknown"
    frontend = _identifier(args.frontend_version) if mode == "desktop" else None
    if frontend is not None and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.+-]*", frontend):
        raise ValueError("Use a plain Desktop version without path separators")
    try:
        gitlab_host = validate_hostname(args.gitlab_host)
    except ValueError:
        raise ValueError("Use a GitLab hostname") from None
    configuration = Configuration(
        harness,
        frontend or build_version,
        build_version,
        mode,
        platform.platform(),
        _identifier(build.get("version")),
        _identifier(build.get("revision")),
        _identifier(args.model),
        _identifier(args.provider),
        _identifier(args.effort),
        _identifier(args.grant_profile),
        args.token_probe,
        _identifier(gitlab_host),
        profile.max_hold_s,
        float(CLIENT_TIMEOUT_S),
        DEFAULT_LOST_AFTER_S,
    )
    identity = uuid4().hex
    join_line = (
        f"Join robomate as {AGENT}, implementer. Call await_assignment without timeout_s "
        "(use the default profile hold) and retry every timeout. Follow the task instructions "
        "and stay in this turn until await_assignment returns release: true."
    )
    attempt = Attempt(identity, configuration, join_line)
    date = datetime.now(UTC).date().isoformat()
    prefix = f"{harness}-{configuration.version}"
    path = registry_path().parent / "certify" / f"{prefix}-{date}.md"
    path = record(
        path, attempt, new_batch=args.new_batch, previous_pattern=f"{prefix}-????-??-??.md"
    )
    try:
        if detected_version is None or frontend == "unknown":
            raise GateError("Could not identify the installed harness or Desktop frontend version")
        if "unknown" in (configuration.model, configuration.provider, configuration.grant_profile):
            raise GateError("Set --model, --provider and --grant-profile for this attempt")
        parent = None
        try:
            with _scratch_directory() as scratch:
                parent = scratch.resolve()
                if audit_install(harness, parent, None) is not True:
                    raise GateError(
                        "Install audit failed; check the effective MCP entry and skills"
                    )
                attempt.evidence["Install audit"] = "Passed (portable MCP entry and skills)"
                asyncio.run(_interruptible_attempt(parent / identity, attempt))
        finally:
            if parent is not None:
                attempt.evidence["Scratch directory"] = (
                    "Cleanup failed" if parent.exists() else "Removed"
                )
        attempt.outcome = "passed"
    except (KeyboardInterrupt, asyncio.CancelledError):
        attempt.outcome = "failed" if attempt.started else "setup failure"
        attempt.evidence["Interrupted"] = "Operator interrupted the attempt"
        return 130
    except Exception as exc:
        attempt.outcome = "failed" if attempt.started else "setup failure"
        phase = "the endurance gate" if attempt.started else "setup"
        attempt.evidence["Failure"] = (
            str(exc)
            if isinstance(exc, (GateError, EnduranceError))
            else f"{type(exc).__name__} during {phase}"
        )
    finally:
        if attempt.outcome == "running":
            attempt.outcome = "failed" if attempt.started else "setup failure"
        record(path, attempt)
        print(f"Certification {attempt.outcome}. Report: {path}", flush=True)
    return 0 if attempt.outcome == "passed" else 1
