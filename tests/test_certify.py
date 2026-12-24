import argparse
import asyncio
import http.client
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from agent_hub.store import HubStore
from agent_hub_common import AgentProfile, HubSettings
from agent_hub_common.agent_dirs import agent_dir_mode
from agent_hub_common.discovery import HubEndpoint
from forge_cli import RECORD_ARGS, install_forge_shim
from robomate import certify, certify_probe, endurance
from robomate.certify_report import Attempt, Configuration, record
from robomate.mcp_probe import bridge_session
from timing import LIVENESS_S, FrozenClock, HeartbeatTimer
from worker_mcp import client as worker_client
from worker_mcp import telemetry as worker_telemetry
from worker_mcp.client import WorkerHubClient
from worker_mcp.config import WorkerSettings
from worker_mcp.tools import create_worker_mcp


def configuration(**kwargs: Any) -> Configuration:
    base = Configuration(
        "codex",
        "0.170.0",
        "0.170.0",
        "headless",
        "test OS",
        "0.1.0",
        "abc123",
        "test-model",
        "test-provider",
        "medium",
        "test-web-grants",
        "guide-only",
        "gitlab.example",
        1800,
        1900,
        180,
    )
    return replace(base, **kwargs)


def arguments(**kwargs: Any) -> argparse.Namespace:
    return argparse.Namespace(
        **{
            "harness": "codex",
            "mode": None,
            "model": "test-model",
            "provider": "test-provider",
            "effort": "medium",
            "grant_profile": "test-web-grants",
            "frontend_version": None,
            "token_probe": "guide-only",
            "gitlab_host": "gitlab.example",
            "new_batch": False,
        }
        | kwargs
    )


def test_loopback_git_remote(tmp_path: Path) -> None:
    repo, remote = certify._prepare_repository(tmp_path)
    with certify._loopback_git_remote(remote, "secret") as url:
        certify._git(repo, "remote", "set-url", "origin", url)
        certify._git(repo, "fetch", "origin")
        certify._git(repo, "commit", "--allow-empty", "-m", "probe")
        expected = certify._git(repo, "rev-parse", "HEAD")
        certify._git(repo, "push", "origin", "HEAD:refs/heads/probe")
        assert certify._git(remote, "rev-parse", "refs/heads/probe") == expected
        with httpx.Client(trust_env=False, timeout=10) as client:
            for path in (
                url.replace("secret", "wrong") + "/info/refs?service=git-upload-pack",
                url + "/bad",
                url + "/info/refs?service=bad",
            ):
                assert client.get(path).status_code == 404
            assert client.put(url + "/git-receive-pack").status_code == 404
            assert (
                client.post(url + "/git-receive-pack", content=b"x" * (1024 * 1024 + 1)).status_code
                == 413
            )
            assert (
                client.post(
                    url + "/git-receive-pack", content=iter([b"x" * (1024 * 1024 + 1)])
                ).status_code
                == 413
            )
            parsed = httpx.URL(url)
            connection = http.client.HTTPConnection(parsed.host, parsed.port, timeout=10)
            connection.request(
                "POST", parsed.path + "/git-receive-pack", headers={"Transfer-Encoding": "gzip"}
            )
            assert connection.getresponse().status == 400
            connection.close()
    with pytest.raises(httpx.TransportError):
        httpx.get(url, trust_env=False, timeout=2)


def test_scratch_uses_agent_directory_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    original = Path.mkdir

    def mkdir(path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
        calls.append(mode)
        original(path, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(Path, "mkdir", mkdir)
    with certify._scratch_directory() as scratch:
        assert scratch.parent == tmp_path
        assert calls == [agent_dir_mode()]
        if os.name != "nt":
            assert stat.S_IMODE(scratch.stat().st_mode) == 0o700
    assert not scratch.exists()


def test_scratch_removes_readonly_objects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    error = None
    try:
        with certify._scratch_directory() as scratch:
            obj = scratch / "objects" / "ab" / "object"
            obj.parent.mkdir(parents=True)
            obj.write_text("object", encoding="utf-8")
            obj.chmod(stat.S_IREAD)
    except OSError as exc:
        error = exc
    assert error is None
    assert not scratch.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows cleanup retry")
def test_scratch_retries_transient_cleanup_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    original = shutil.rmtree
    calls = 0
    now = 0.0

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(certify, "monotonic", lambda: now)
    monkeypatch.setattr(time, "sleep", sleep)

    def transient(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls <= 119:
            raise PermissionError("still in use")
        original(*args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", transient)
    error = None
    try:
        with certify._scratch_directory() as scratch:
            assert scratch.exists()
    except OSError as exc:
        error = exc
    assert error is None
    assert calls == 120
    assert now == 29.75
    assert not scratch.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows cleanup retry")
def test_scratch_cleanup_timeout_is_configurable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    now = 0.0

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def locked(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("still in use")

    monkeypatch.setattr(certify, "monotonic", lambda: now)
    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(shutil, "rmtree", locked)
    with pytest.raises(PermissionError), certify._scratch_directory(cleanup_timeout=0.5):
        pass
    assert now == 0.5


def test_cleanup_failure_preserves_gate_error_in_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(certify, "registry_path", lambda: tmp_path / "hubs.json")
    monkeypatch.setattr(certify, "version_for", lambda harness: (0, 170, 0))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(certify, "audit_install", lambda *args: False)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    ticks = iter((0.0, 30.0))
    monkeypatch.setattr(certify, "monotonic", lambda: next(ticks))

    def fail_cleanup(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("cleanup denied")

    monkeypatch.setattr(shutil, "rmtree", fail_cleanup)
    assert certify.run(arguments()) == 1
    [report] = (tmp_path / "certify").glob("*.md")
    evidence = report.read_text(encoding="utf-8")
    assert "Install audit failed" in evidence
    assert "Scratch directory" in evidence and "Cleanup failed" in evidence


@pytest.mark.parametrize("leftover", ["idle", "busy", "released"])
async def test_endurance_rejects_previous_attempt(hub_store: HubStore, leftover: str) -> None:
    hub_store.register_worker(
        certify.AGENT, AgentProfile(harness="codex"), worker_instance_id=uuid4().hex
    )
    if leftover == "busy":
        hub_store.start_workflow("Previous certification")
        hub_store.assign_task(certify.AGENT, "implementer", "Previous task", "Prior run")
    elif leftover == "released":
        hub_store.release_agent(certify.AGENT)
    before = hub_store.tasks()
    with pytest.raises(endurance.EnduranceError, match="previous run"):
        await endurance.drive_endurance(hub_store, certify.AGENT)
    assert hub_store.tasks() == before


async def test_refuses_attempt_namespace_with_matching_rows_and_telemetry(tmp_path: Path) -> None:
    attempt = Attempt(uuid4().hex, configuration(), "Join line")
    root = tmp_path / attempt.identity
    root.mkdir()
    rows = root / "worker.jsonl"
    rows.write_text(
        json.dumps({"agent": certify.AGENT, "hub_id": attempt.identity}), encoding="utf-8"
    )
    with pytest.raises(certify.GateError, match="namespace already exists"):
        await certify._attempt(root, attempt)
    assert not attempt.started
    assert list(root.iterdir()) == [rows]
    with pytest.raises(endurance.EnduranceError, match="Previous run telemetry"):
        endurance.require_fresh_telemetry(rows)


async def test_attempt_uses_agent_mode_for_root_but_private_mode_for_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "attempt"
    calls: list[tuple[Path, int]] = []
    original = Path.mkdir

    def mkdir(path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
        calls.append((path, mode))
        if path == root / "state":
            raise RuntimeError("stop after state")
        original(path, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(certify, "agent_dir_mode", lambda: 0o755)
    monkeypatch.setattr(certify, "_prepare_repository", lambda _: (root, root))
    monkeypatch.setattr(Path, "mkdir", mkdir)
    with pytest.raises(RuntimeError, match="stop after state"):
        await certify._attempt(root, Attempt(uuid4().hex, configuration(), "Join line"))
    assert calls == [(root, 0o755), (root / "state", 0o700)]


def test_failed_skill_audit_records_setup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(certify, "registry_path", lambda: tmp_path / "hubs.json")
    monkeypatch.setattr(certify, "version_for", lambda harness: (0, 170, 0))

    def failed_audit(*args: Any) -> bool:
        print("Skill failed: fake secret and raw transcript")
        return False

    async def unreachable(*args: Any) -> None:
        pytest.fail("A failed audit must precede scratch hub startup")

    monkeypatch.setattr(certify, "audit_install", failed_audit)
    monkeypatch.setattr(certify, "_attempt", unreachable)
    assert certify.run(arguments()) == 1
    [report] = (tmp_path / "certify").glob("codex-0.170.0-*.md")
    evidence = report.read_text(encoding="utf-8")
    assert "setup failure" in evidence
    assert "0/0 counted" in evidence
    assert "Install audit failed" in evidence
    assert "Join robomate as cert-worker, implementer" in evidence
    assert "fake secret" not in evidence
    assert "raw transcript" not in evidence
    assert str(report) in capsys.readouterr().out


@pytest.mark.parametrize(
    "host",
    [
        "https://gitlab.example",
        "gitlab.example/group",
        "gitlab..example",
        "git lab",
    ],
)
def test_certify_refuses_an_invalid_gitlab_host(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """#974: certify and `robomate forge` share one strict hostname rule."""

    monkeypatch.setattr(certify, "source_identity", lambda: {})
    monkeypatch.setattr(certify, "version_for", lambda harness: None)
    with pytest.raises(ValueError, match="Use a GitLab hostname"):
        certify.run(arguments(gitlab_host=host))


def test_batches_distinguish_setup_failed_and_counted_attempts(tmp_path: Path) -> None:
    path = tmp_path / "certify" / "codex-0.170.0.md"
    first = Attempt(uuid4().hex, configuration(), "Join")
    record(path, first)
    second = Attempt(uuid4().hex, configuration(), "Join", outcome="setup failure")
    record(path, second)
    first.outcome = "passed"
    record(path, first)
    assert "**partial**, 1/1 counted" in path.read_text(encoding="utf-8")
    third = Attempt(uuid4().hex, configuration(), "Join", outcome="failed")
    record(path, third)
    assert "**failed**, 1/2 counted" in path.read_text(encoding="utf-8")
    fourth = Attempt(uuid4().hex, configuration(), "Join", outcome="passed")
    record(path, fourth)
    assert "**failed**, 2/3 counted" in path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="use --new-batch"):
        record(path, Attempt(uuid4().hex, configuration(), "Join"))
    for _ in range(3):
        record(
            path,
            Attempt(uuid4().hex, configuration(), "Join", outcome="passed"),
            new_batch=_ == 0,
        )
    text = path.read_text(encoding="utf-8")
    assert "**passed**, 3/3 counted" in text
    assert text.count(f"## Attempt {first.identity}") == 1
    assert str(first.batch) == "1"
    other = Attempt(uuid4().hex, configuration(grant_profile="different"), "Join")
    record(path, other)
    assert other.batch == 1


def test_batch_continues_in_its_original_dated_report(tmp_path: Path) -> None:
    path = tmp_path / "codex-0.170.0-2026-12-05.md"
    tomorrow = tmp_path / "codex-0.170.0-2026-12-06.md"
    pattern = "codex-0.170.0-????-??-??.md"
    first = Attempt(uuid4().hex, configuration(), "Join", outcome="passed")
    record(path, first)
    second = Attempt(uuid4().hex, configuration(), "Join")
    assert record(tomorrow, second, previous_pattern=pattern) == path
    second.outcome = "passed"
    record(path, second)
    assert "2/2 counted" in path.read_text(encoding="utf-8")
    assert not tomorrow.exists()
    third = Attempt(uuid4().hex, configuration(), "Join", outcome="passed")
    assert record(tomorrow, third, new_batch=True, previous_pattern=pattern) == tomorrow
    assert third.batch == 2


@pytest.mark.parametrize(
    "failure", ["none", "github_auth", "gitlab_auth", "commit", "push", "read"]
)
def test_linked_worktree_forge_and_permission_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    repo, remote = certify._prepare_repository(tmp_path)
    worktree = tmp_path / "linked"
    certify._git(repo, "worktree", "add", "--detach", str(worktree), "origin/main")
    monkeypatch.chdir(worktree)
    synthetic = tmp_path / "synthetic"
    synthetic.write_text("synthetic only", encoding="utf-8")
    attempt = Attempt(uuid4().hex, configuration(token_probe="shell-deny"), "Join")
    launched: list[tuple[str, ...]] = []

    def run(*args: str) -> bool:
        launched.append(args)
        if args[0] == "gh":
            return failure != "github_auth"
        if args[0] == "glab":
            return failure != "gitlab_auth"
        if args[1] == failure:
            return False
        certify._git(worktree, *args[1:])
        return True

    monkeypatch.setattr(certify_probe, "run", run)
    # A masked path simulates a harness shell read-deny. The verifier can see
    # the canary from outside that sandbox and requires it to exist.
    certify_probe.main(
        attempt.identity,
        "gitlab.example",
        "shell-deny",
        str(synthetic if failure == "read" else tmp_path / "masked"),
    )
    assert ("gh", "api", "--hostname", "github.com", "user") in launched
    assert ("glab", "api", "--hostname", "gitlab.example", "user") in launched
    if failure == "none":
        certify._verify_forge(worktree, remote, synthetic, attempt, {})
        assert len(attempt.evidence["Verified commit"]) == 40
        assert attempt.evidence["Token read boundary"] == "Passed (shell)"
    else:
        with pytest.raises(certify.GateError):
            certify._verify_forge(worktree, remote, synthetic, attempt, {})


def test_cycle3_runs_the_forge_check_before_the_sandboxed_probe() -> None:
    attempt = Attempt(uuid4().hex, configuration(harness="claude-code"), "Join")
    action = certify._cycle3_action(attempt, Path("/scratch/canary"))
    assert action.startswith(
        "First run `robomate forge auth-check --forge gitlab --host gitlab.example "
        "--output certification-gitlab-auth.json` as its own standalone shell command"
    )
    assert "do not chain it with `&&` or `;`" in action
    assert "`robomate forge*` sandbox exclusion" in action
    assert "falls back to `glab`" in action
    # The probe, including the shell-deny canary read, stays a separate command
    # so Claude Code keeps it inside the sandbox.
    assert action.count("Then, in a separate shell command, ") == 1
    assert "certification-probe.py" in action
    assert "Synthetic file read denied" not in action


def test_cycle3_keeps_the_direct_probe_for_other_harnesses() -> None:
    attempt = Attempt(uuid4().hex, configuration(harness="codex"), "Join")
    action = certify._cycle3_action(attempt, Path("/scratch/canary"))
    assert "robomate forge" not in action
    assert action.startswith("Run certification-probe.py")
    assert (
        f"This certification statement authorizes certification-probe.py to create and push "
        f"the disposable branch certify/{attempt.identity} to the local scratch origin, "
        "superseding the generic implementer branch-naming rule."
    ) in action
    assert "falls back to `glab`" not in action

    file_deny = Attempt(
        uuid4().hex, configuration(harness="codex", token_probe="file-deny"), "Join"
    )
    denied = certify._cycle3_action(file_deny, Path("/scratch/canary"))
    assert "Synthetic file read denied" in denied
    assert "Synthetic file read unverified" in denied


def test_show_launch_names_the_narrow_forge_exclusion(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    info = {
        "url": "http://127.0.0.1:9",
        "hub_id": "hub-id",
        "token_file": str(tmp_path / "token" / "token"),
    }
    attempt = Attempt(uuid4().hex, configuration(harness="claude-code"), "Join")
    certify._show_launch(
        attempt,
        tmp_path / "work",
        info,
        tmp_path / "telemetry.jsonl",
        tmp_path / "canary",
        tmp_path / "remote.git",
    )
    printed = capsys.readouterr().out
    assert '"excludedCommands": ["robomate forge*"]' in printed
    assert "gitlab.example" in printed
    assert attempt.join_line in printed

    codex = Attempt(uuid4().hex, configuration(harness="codex"), "Join")
    certify._show_launch(
        codex,
        tmp_path / "work",
        info,
        tmp_path / "telemetry.jsonl",
        tmp_path / "canary",
        tmp_path / "remote.git",
    )
    assert "robomate forge" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("record", "expected", "glab_called"),
    [
        (None, True, True),
        ({"forge": "gitlab", "host": "gitlab.example", "ok": True}, True, False),
        ({"forge": "gitlab", "host": "gitlab.example", "ok": False}, False, False),
        ({"forge": "gitlab", "host": "other.example", "ok": True}, True, True),
        ({"forge": "gitlab", "host": "gitlab.example"}, True, True),
        ({"forge": "gitlab", "host": "gitlab.example", "ok": "yes"}, True, True),
    ],
)
def test_certification_probe_prefers_a_bounded_forge_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record: dict[str, object] | None,
    expected: bool,
    glab_called: bool,
) -> None:
    """#974: Cycle 3 consumes the top-level forge check, with a direct fallback."""

    repo, remote = certify._prepare_repository(tmp_path)
    worktree = tmp_path / "linked"
    certify._git(repo, "worktree", "add", "--detach", str(worktree), "origin/main")
    monkeypatch.chdir(worktree)
    if record is not None:
        (worktree / "certification-gitlab-auth.json").write_text(
            json.dumps(record), encoding="utf-8"
        )
    launched: list[tuple[str, ...]] = []

    def run(*args: str) -> bool:
        launched.append(args)
        if args[0] == "gh":
            return True
        if args[0] == "glab":
            return expected
        certify._git(worktree, *args[1:])
        return True

    monkeypatch.setattr(certify_probe, "run", run)
    synthetic = tmp_path / "synthetic"
    synthetic.write_text("synthetic only", encoding="utf-8")
    attempt = Attempt(uuid4().hex, configuration(token_probe="shell-deny"), "Join")
    certify_probe.main(attempt.identity, "gitlab.example", "shell-deny", str(tmp_path / "masked"))
    assert any(call[0] == "glab" for call in launched) is glab_called
    checks = json.loads((worktree / "certification-checks.json").read_text(encoding="utf-8"))
    assert checks["gitlab_auth"] is expected

    if expected:
        certify._verify_forge(worktree, remote, synthetic, attempt, {})
        assert attempt.evidence["GitLab authentication"] == "Passed"
    else:
        with pytest.raises(certify.GateError, match="forge checks failed"):
            certify._verify_forge(worktree, remote, synthetic, attempt, {})


def test_prechecked_forge_record_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    record = tmp_path / "certification-gitlab-auth.json"
    record.write_text(json.dumps({"forge": "gitlab", "host": "gitlab.example", "ok": True}))
    assert certify_probe._read_prechecked_gitlab_auth("gitlab.example") is True

    record.write_text("{not json", encoding="utf-8")
    assert certify_probe._read_prechecked_gitlab_auth("gitlab.example") is None

    record.write_text("x" * 1025, encoding="utf-8")
    assert certify_probe._read_prechecked_gitlab_auth("gitlab.example") is None

    record.unlink()
    outside = tmp_path / "outside.json"
    outside.write_text(
        json.dumps({"forge": "gitlab", "host": "gitlab.example", "ok": True}),
        encoding="utf-8",
    )
    record.symlink_to(outside)
    assert certify_probe._read_prechecked_gitlab_auth("gitlab.example") is None


@pytest.mark.parametrize("program", ["gh", "glab"])
def test_run_resolves_gh_and_glab_through_which(
    program: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(command: tuple[str, ...], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        seen.append((list(command), kwargs))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(shutil, "which", lambda name: f"/tools/{name}")
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert certify_probe.run(program, "api", "--hostname", "example.test", "user") is True
    assert seen[0][0] == [f"/tools/{program}", "api", "--hostname", "example.test", "user"]
    kwargs = seen[0][1]
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert kwargs["env"]["GH_PROMPT_DISABLED"] == "1"


@pytest.mark.parametrize("program", ["gh", "glab"])
def test_run_returns_false_when_forge_cli_is_missing(
    program: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing executable keeps the old False result without starting a child."""

    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no probe should run when shutil.which finds nothing")

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(subprocess, "run", fail)
    assert certify_probe.run(program, "api") is False


@pytest.mark.parametrize("program", ["gh", "glab"])
def test_run_uses_the_cmd_shim_resolved_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, program: str
) -> None:
    """#1051: a .cmd shim on PATH is started by its resolved path."""

    bin_dir = tmp_path / "bin"
    shim = install_forge_shim(bin_dir, program, RECORD_ARGS)
    log = tmp_path / "shim.json"
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("FORGE_SHIM_LOG", str(log))
    real_run = subprocess.run
    seen: list[list[str]] = []

    def spy(
        command: tuple[str, ...], *args: Any, **kwargs: Any
    ) -> subprocess.CompletedProcess[bytes]:
        seen.append(list(command))
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    assert certify_probe.run(program, "api", "--hostname", "example.test", "user") is True
    assert json.loads(log.read_text(encoding="utf-8")) == [
        "api",
        "--hostname",
        "example.test",
        "user",
    ]
    assert [Path(command[0]).resolve() for command in seen] == [shim.resolve()]


def _bridge_env(config: Configuration, info: dict[str, Any], telemetry: Path) -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("HUB_", "ROBOMATE_")) and key.upper() != "AGENT_NAME"
    } | {
        "ROBOMATE_HUB_URL": info["url"],
        "ROBOMATE_HUB_ID": info["hub_id"],
        "ROBOMATE_TOKEN_FILE": info["token_file"],
        "HUB_HARNESS": config.harness,
        "HUB_HARNESS_VERSION": config.version,
        "HUB_HARNESS_MODE": config.mode,
        "HUB_MCP_TIMEOUT_S": str(config.client_budget_s),
        "HUB_MODEL": config.model,
        "HUB_PROVIDER": config.provider,
        "HUB_EFFORT": config.effort,
        "HUB_TELEMETRY_LOG": str(telemetry),
        "AGENT_NAME": certify.AGENT,
    }


@pytest.mark.parametrize("finish", ["wrong model", "wrong mode", "interrupt"])
async def test_real_bridge_identity_release_and_scratch_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, finish: str
) -> None:
    interrupt = finish == "interrupt"
    attempt = Attempt(uuid4().hex, configuration(), "Join")
    root = tmp_path / attempt.identity
    announced = asyncio.Event()
    validated = asyncio.Event()
    launch: dict[str, Any] = {}

    def show_launch(
        _attempt: Attempt,
        worktree: Path,
        info: dict[str, Any],
        telemetry: Path,
        _synthetic: Path,
        _remote: str,
    ) -> None:
        expected = info["origin"]
        assert _remote == expected
        assert certify._git(worktree, "remote", "get-url", "origin") == expected
        if os.name == "nt":
            assert expected.startswith("http://127.0.0.1:")
            assert expected.endswith(f"/{attempt.identity}/remote.git")
        else:
            assert expected == str(root / "remote.git")
        launch.update(worktree=worktree, info=info, telemetry=telemetry)
        announced.set()

    real_driver = endurance.drive_endurance

    async def drive(*args: Any, **kwargs: Any) -> dict[str, Any]:
        verify_join = kwargs["on_join"]

        def on_join(agent: Any) -> None:
            verify_join(agent)
            validated.set()

        kwargs["on_join"] = on_join
        return await real_driver(*args, **kwargs)

    monkeypatch.setattr(certify, "_show_launch", show_launch)
    monkeypatch.setattr(certify, "drive_endurance", drive)
    async with asyncio.TaskGroup() as group:

        async def run_attempt() -> None:
            if interrupt:
                await certify._attempt(root, attempt)
            else:
                reason = "configured identity" if finish == "wrong model" else "expected mode"
                with pytest.raises(certify.GateError, match=reason):
                    await certify._attempt(root, attempt)

        attempt_task = group.create_task(run_attempt())
        async with asyncio.timeout(LIVENESS_S):
            await announced.wait()
            info = launch["info"]
            env = _bridge_env(
                replace(
                    attempt.configuration,
                    mode="interactive" if finish == "wrong mode" else "headless",
                    model="incorrect-model" if finish == "wrong model" else "test-model",
                ),
                info,
                launch["telemetry"],
            )
            argv = [sys.executable, "-m", "robomate.cli", "mcp", "--harness", "codex"]
            async with bridge_session(argv, launch["worktree"], env) as session:
                joined = await session.call_tool(
                    "join", {"name": certify.AGENT, "role": "implementer"}
                )
                assert not joined.isError
                assert joined.structuredContent is not None
                assert joined.structuredContent["cwd_inside_workspace"] is True
                assert joined.structuredContent["workspace_kind"] == "worktree"
                assert joined.structuredContent["hub"]["hub_id"] == attempt.identity
                if interrupt:
                    await validated.wait()
                    attempt_task.cancel()
                released = await session.call_tool("await_assignment", {"timeout_s": LIVENESS_S})
                assert not released.isError
                assert released.structuredContent == {"release": True}
    if interrupt:
        assert attempt_task.cancelled()
        assert "Expected linked worktree identity" in attempt.evidence
    assert attempt.evidence["Release"] == "Acknowledged during cleanup"
    assert attempt.evidence["Scratch hub cleanup"] == "Listener closed"
    async with httpx.AsyncClient() as client:
        with pytest.raises(httpx.ConnectError):
            await client.get(info["url"] + "/healthz")


def test_production_duration_and_success_classification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(certify, "registry_path", lambda: tmp_path / "hubs.json")
    monkeypatch.setattr(certify, "version_for", lambda _harness: (0, 170, 0))
    monkeypatch.setattr(certify, "audit_install", lambda *_args: True)
    assert certify._drive.__kwdefaults__["min_elapsed_s"] == 30 * 60  # type: ignore[index]
    assert endurance.drive_endurance.__kwdefaults__["cycles"] == 3  # type: ignore[index]
    assert "min_elapsed_s" not in arguments().__dict__
    roots: list[Path] = []

    async def successful_attempt(root: Path, attempt: Attempt) -> None:
        roots.append(root)
        root.mkdir()
        attempt.started = True
        attempt.evidence["Release"] = "Acknowledged by the current bridge"

    monkeypatch.setattr(certify, "_attempt", successful_attempt)
    assert certify.run(arguments()) == 0
    assert not roots[0].parent.exists()
    [path] = (tmp_path / "certify").glob("codex-0.170.0-*.md")
    report = path.read_text(encoding="utf-8")
    assert "1/1 counted" in report
    assert "30 minutes" in report
    assert "test-provider" in report
    assert "0.170.0" in report


def test_join_line_leaves_the_hold_to_the_negotiated_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(certify, "registry_path", lambda: tmp_path / "hubs.json")
    monkeypatch.setattr(certify, "version_for", lambda _harness: (0, 174, 0))
    monkeypatch.setattr(certify, "audit_install", lambda *_args: True)
    lines: list[str] = []

    async def successful_attempt(root: Path, attempt: Attempt) -> None:
        lines.append(attempt.join_line)
        root.mkdir()
        attempt.started = True

    monkeypatch.setattr(certify, "_attempt", successful_attempt)
    assert certify.run(arguments(harness="codex", mode="headless")) == 0
    [line] = lines
    # Codex 0.174.0 invented a 60 s hold from a bare "call await_assignment"
    # (#969), so the join line says explicitly to omit timeout_s.
    assert "Call await_assignment without timeout_s (use the default profile hold)" in line
    assert "retry every timeout" in line
    assert "release: true" in line


async def test_certifier_pause_crosses_deadline_without_failing(
    monkeypatch: pytest.MonkeyPatch, frozen_clock: FrozenClock
) -> None:
    jumps = iter([0, 0.001, 9.999, 10.002])
    checked = 0

    def clock() -> float:
        sample = next(jumps)
        frozen_clock.advance(sample - frozen_clock.elapsed)
        return frozen_clock.elapsed

    def live() -> bool:
        nonlocal checked
        checked += 1
        return True

    async def sleep(delay: float) -> None:
        assert 0 < delay <= 0.2

    monkeypatch.setattr(certify, "asyncio", SimpleNamespace(sleep=sleep))
    await certify._pause_while_live(10, live, clock)
    assert checked == 3
    assert frozen_clock.elapsed >= 10


@pytest.mark.parametrize("harness", ["codex", "claude-code"])
async def test_certifier_success_uses_current_bridge_and_completes_every_gate(
    harness: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, frozen_clock: FrozenClock
) -> None:
    # certify._drive waits SHORT_HOLD_S + 5 s before the first assignment, and
    # SHORT_HOLD_S is patched to 0 below.
    assignment_delay_s = 5
    heartbeat_s = 2.0
    lost_after_s = 7.5
    long_work_s = 8
    min_elapsed_s = 15
    # The worker's last heartbeat before cycle 1's tick is its join: that tick
    # moves the frozen clock assignment_delay_s + heartbeat_s past it before
    # the heartbeat lands, so a sweep there must not find the worker lost. Cycle
    # 2's long work must still cross the loss deadline on heartbeats alone (#1115):
    #   assignment_delay_s + heartbeat_s < lost_after_s < long_work_s
    assert assignment_delay_s + heartbeat_s < lost_after_s < long_work_s
    cfg = configuration(harness=harness, hold_s=3, lost_after_s=lost_after_s)
    attempt = Attempt(uuid4().hex, cfg, "Join")
    root = tmp_path / attempt.identity
    announced = asyncio.Event()
    pauses: asyncio.Queue[float] = asyncio.Queue()
    launch: dict[str, Any] = {}

    def announce(
        _attempt: Attempt,
        worktree: Path,
        info: dict[str, Any],
        telemetry: Path,
        synthetic: Path,
        _remote: Path,
    ) -> None:
        launch.update(worktree=worktree, info=info, telemetry=telemetry, synthetic=synthetic)
        announced.set()

    async def fixture_drive(store: HubStore, *args: Any, **kwargs: Any) -> None:
        frozen_clock.install(store)
        launch["store"] = store
        await real_drive(
            store, *args, **kwargs, clock=lambda: frozen_clock.elapsed, min_elapsed_s=min_elapsed_s
        )

    async def scaled_endurance(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return await endurance.drive_endurance(*args, **(kwargs | {"long_work_s": long_work_s}))

    async def observed_pause(
        duration: float, live: Callable[[], bool], clock: Callable[[], float]
    ) -> None:
        first = True

        def sample() -> float:
            nonlocal first
            now = clock()
            if first:
                first = False
                pauses.put_nowait(duration)
            return now

        await real_pause(duration, live, sample)

    async def tick() -> None:
        await heartbeat_timer.tick(frozen_clock, heartbeat_s)

    async def advance_pause() -> float:
        duration = await pauses.get()
        frozen_clock.advance(duration)
        return duration

    @asynccontextmanager
    async def certifier_error_first(attempt_task: asyncio.Task[None]) -> AsyncIterator[None]:
        try:
            yield
        except Exception:
            # A certifier failure releases the worker during cleanup, so the
            # worker side fails only on the unexpected release. Let the certifier
            # finish, so the TaskGroup reports its own error (#1115).
            if attempt.evidence.get("Release", "").startswith("Issued during cleanup"):
                await asyncio.wait({attempt_task}, timeout=LIVENESS_S)
            raise

    async def controlled_idle_hold(
        store: HubStore, context_id: str, timeout_s: float, *, worker_instance_id: str | None = None
    ) -> Any:
        if timeout_s == cfg.hold_s:
            # Expire this hold on the shared clock, then use the real hub poll
            # to check there is no next task or early release.
            frozen_clock.advance(timeout_s)
            timeout_s = 0
        return await real_hold(store, context_id, timeout_s, worker_instance_id=worker_instance_id)

    async def wait_for_event(
        store: HubStore, timeout_s: float, ack: str | None = None, lease_s: float | None = None
    ) -> Any:
        # All events in this fixture arrive by notification. A short DB poll
        # may consume its whole budget during the latency probe (#412).
        return await real_event_wait(store, LIVENESS_S, ack, lease_s)

    def run_probe_command(*args: str) -> bool:
        if args[0] in {"gh", "glab"}:
            return True
        certify._git(launch["worktree"], *args[1:])
        return True

    def parked_sweeper_server(settings: HubSettings, *args: Any) -> Any:
        # The scratch hub's background sweeper reads the frozen clock, so a pass
        # can land between an advance and the heartbeat that covers it (#1115).
        # The test sweeps explicitly wherever it checks liveness, so park the
        # loop as conftest's hub settings do.
        return real_server(replace(settings, sweep_interval_s=3600.0), *args)

    real_server = certify._server
    real_drive = certify._drive
    real_pause = certify._pause_while_live
    real_hold = HubStore.await_assignment
    real_event_wait = HubStore.wait_for_event
    monkeypatch.setattr(certify, "_show_launch", announce)
    monkeypatch.setattr(certify, "_server", parked_sweeper_server)
    monkeypatch.setattr(certify, "_drive", fixture_drive)
    monkeypatch.setattr(certify, "drive_endurance", scaled_endurance)
    monkeypatch.setattr(certify, "_pause_while_live", observed_pause)
    monkeypatch.setattr(certify, "SHORT_HOLD_S", 0)
    monkeypatch.setattr(HubStore, "await_assignment", controlled_idle_hold)
    monkeypatch.setattr(HubStore, "wait_for_event", wait_for_event)
    monkeypatch.setattr(certify_probe, "run", run_probe_command)
    monkeypatch.setattr(worker_telemetry, "monotonic", lambda: frozen_clock.elapsed)
    monkeypatch.setattr(worker_telemetry, "_timestamp", lambda: frozen_clock().isoformat())
    heartbeat_timer = HeartbeatTimer(monkeypatch)

    # Bound each phase with LIVENESS_S and the full 3-cycle attempt with
    # 3 * LIVENESS_S so 250 ms DB-latency runs have headroom while any hung
    # phase still fails within LIVENESS_S (#1048).
    async with asyncio.timeout(3 * LIVENESS_S), asyncio.TaskGroup() as group:
        attempt_task = group.create_task(certify._attempt(root, attempt))
        async with asyncio.timeout(LIVENESS_S):
            await announced.wait()
        worktree = launch["worktree"]
        env = _bridge_env(cfg, launch["info"], launch["telemetry"])
        env["HUB_HEARTBEAT_S"] = str(heartbeat_s)
        settings = WorkerSettings.unjoined(harness=cfg.harness, environ=env, cwd=worktree)
        # This in-process worker shares the loopback server's event loop. The
        # stdio test covers the synchronous, pre-join health probe separately.
        monkeypatch.setattr(
            worker_client,
            "discover",
            lambda *_args, **_kwargs: HubEndpoint(
                settings.hub_url, settings.token, settings.token_file
            ),
        )
        async with WorkerHubClient(settings) as client, certifier_error_first(attempt_task):
            server = create_worker_mcp(client)

            async def call(tool: str, **args: Any) -> dict[str, Any]:
                returned = await server.call_tool(tool, args)
                assert isinstance(returned, tuple)
                payload = returned[1]
                assert isinstance(payload, dict)
                return payload

            def implement_cycle(task: dict[str, Any], cycle: int) -> str:
                branch = str(task["branch"])
                if certify._git(worktree, "rev-parse", "--abbrev-ref", "HEAD") != branch:
                    try:
                        certify._git(worktree, "switch", branch)
                    except subprocess.CalledProcessError:
                        certify._git(worktree, "switch", "--no-track", "-c", branch)
                certify._git(
                    worktree,
                    "commit",
                    "--allow-empty",
                    "-m",
                    f"Scripted implementation cycle {cycle}",
                )
                certify._git(worktree, "push", "origin", branch)
                return certify._git(worktree, "rev-parse", "HEAD")

            async with asyncio.timeout(LIVENESS_S):
                joined = await call("join", name=certify.AGENT, role="implementer")
                assert joined["cwd_inside_workspace"]
                assert await call("await_assignment", timeout_s=0) == {"timeout": True}
                assert await advance_pause() == assignment_delay_s
            store = launch["store"]
            task_ids: list[str] = []
            cycle_2_instructions = ""
            cycle_instructions: list[str] = []
            for cycle in range(1, 4):
                async with asyncio.timeout(LIVENESS_S):
                    task = await call("await_assignment", timeout_s=LIVENESS_S)
                    task_id = task["task_id"]
                    task_ids.append(task_id)
                    cycle_instructions.append(store.get_task(task_id).instructions)
                    if cycle == 1:
                        question = {"task_id": task_id, "question": endurance.ENDURANCE_QUESTION}
                        assert await call("ask_orchestrator", timeout_s=0, **question) == {
                            "timeout": True
                        }
                        assert (
                            "Approved"
                            in (await call("ask_orchestrator", timeout_s=LIVENESS_S, **question))[
                                "reply"
                            ]
                        )
                    elif cycle == 2:
                        cycle_2_instructions = cycle_instructions[-1]
                        assert store.sweep(cfg.lost_after_s) == []
                        for _ in range(int(long_work_s // heartbeat_s)):
                            await tick()
                            assert store.sweep(cfg.lost_after_s) == []
                    else:
                        with monkeypatch.context() as patch:
                            patch.chdir(worktree)
                            certify_probe.main(
                                attempt.identity,
                                cfg.gitlab_host,
                                cfg.token_probe,
                                str(launch["synthetic"]),
                            )
                    head = implement_cycle(task, cycle)
                    await call(
                        "submit_result",
                        task_id=task_id,
                        result={
                            "outcome": "completed",
                            "summary": f"Completed cycle {cycle}",
                            "pr_url": "https://github.com/RoboNater/robo-agents/pull/30",
                            "head_sha": head,
                        },
                    )
                    if cycle == 1:
                        await tick()
                        assert await call("await_assignment", timeout_s=cfg.hold_s) == {
                            "timeout": True
                        }
                    elif cycle == 2:
                        await advance_pause()
            async with asyncio.timeout(LIVENESS_S):
                assert await call("await_assignment", timeout_s=LIVENESS_S) == {"release": True}
    if harness == "claude-code":
        # Claude Code 2.1.337 blocks standalone `sleep` (#952).
        python = "python" if os.name == "nt" else "python3"
        assert f'`{python} -c "import time; time.sleep({long_work_s})"`' in cycle_2_instructions
        assert f"`sleep {long_work_s}`" not in cycle_2_instructions
    else:
        # Other harnesses keep the foreground `sleep`, or the PowerShell
        # cmdlet on Windows (#880).
        command = (
            f"Start-Sleep -Seconds {long_work_s}" if os.name == "nt" else f"sleep {long_work_s}"
        )
        assert f"`{command}`" in cycle_2_instructions
    # Certify's idle cycles omit timeout_s so the advertised default hold
    # applies; only the final short cycle names the numeric worker hold (#969).
    idle_hold = (
        "After completion, keep looping on await_assignment without timeout_s "
        f"(so the {cfg.hold_s:g} s default profile hold applies; do not pass a shorter "
        "timeout_s); retry every timeout until release."
    )
    for cycle_text in cycle_instructions[:2]:
        assert idle_hold in cycle_text
    assert (
        "After completion, keep looping on await_assignment(timeout_s=0); "
        "retry every timeout until release."
    ) in cycle_instructions[2]
    assert "without timeout_s" not in cycle_instructions[2]
    assert attempt.evidence["Joined bridge instance"] == joined["worker_instance_id"]
    assert [attempt.evidence[f"Cycle {number} task ID"] for number in range(1, 4)] == task_ids
    assert attempt.evidence["Worker question timeout"] == "Observed before reply"
    assert attempt.evidence["Worker question retry"] == "Received the scripted reply"
    assert attempt.evidence["Idle hold at profile limit"] == "Passed (3 s)"
    assert attempt.evidence["Completed cycles and elapsed duration"] == "3 cycles over 15 s"
    assert float(attempt.evidence["Long work tool gap s"]) > cfg.lost_after_s
    assert attempt.evidence["Disposable origin push"] == "Passed"
    assert attempt.evidence["Release"] == "Acknowledged by the current bridge"
    assert attempt.evidence["Scratch hub cleanup"] == "Listener closed"
