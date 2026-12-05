import argparse
import asyncio
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from agent_hub.store import HubStore
from agent_hub_common import AgentProfile
from robomate import certify, certify_probe, endurance
from robomate.certify_report import Attempt, Configuration, record
from robomate.mcp_probe import bridge_session
from timing import LIVENESS_S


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
        _remote: Path,
    ) -> None:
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
            env = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith(("HUB_", "ROBOMATE_")) and key != "AGENT_NAME"
            } | {
                "ROBOMATE_HUB_URL": info["url"],
                "ROBOMATE_HUB_ID": info["hub_id"],
                "ROBOMATE_TOKEN_FILE": info["token_file"],
                "HUB_HARNESS_VERSION": "0.170.0",
                "HUB_HARNESS": "codex",
                "HUB_HARNESS_MODE": "interactive" if finish == "wrong mode" else "headless",
                "HUB_MCP_TIMEOUT_S": "1900",
                "HUB_MODEL": "incorrect-model" if finish == "wrong model" else "test-model",
                "HUB_PROVIDER": "test-provider",
                "HUB_EFFORT": "medium",
                "HUB_TELEMETRY_LOG": str(launch["telemetry"]),
                "AGENT_NAME": certify.AGENT,
            }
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
