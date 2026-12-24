import asyncio
import hashlib
import json
import subprocess
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from agent_hub.store import HubStore
from agent_hub_common import (
    AgentProfile,
    EventKind,
    HubSettings,
    ImplementerOutcome,
    ImplementerResult,
    MetaKeys,
    ModelSource,
    RebaseResult,
    ReviewerResult,
    ReviewerVerdict,
    TaskState,
)
from agent_hub_common.discovery import (
    Binding,
    DiscoveryError,
    checkout_git_dir,
    write_binding,
    write_hub_json,
)
from agent_hub_common.registry import register
from conftest import BASE_URL, TOKEN, closed_port_url
from timing import LIVENESS_S, FrozenClock, wait_until
from worker_mcp.client import WorkerHubClient, WorkerProtocolError
from worker_mcp.config import WorkerSettings

# #264 r1-1: allow timer/request/telemetry scheduling on a loaded host;
# each wait returns as soon as a heartbeat is observed.
HEARTBEAT_WAIT_TIMEOUT_S = 10.0


@pytest.fixture(autouse=True)
def worker_guide(settings: HubSettings) -> None:
    guide = settings.guides_dir / "worker.md"
    if not guide.is_file():
        settings.guides_dir.mkdir(parents=True, exist_ok=True)
        guide.write_text("# Worker Guide\n", encoding="utf-8")
        forge = settings.guides_dir / "forge"
        forge.mkdir(exist_ok=True)
        (forge / "github.md").write_text("# Forge appendix\n", encoding="utf-8")


@pytest.fixture
def worker_settings() -> WorkerSettings:
    return WorkerSettings(
        hub_url=BASE_URL,
        token=TOKEN,
        agent_name="bob",
        profile=AgentProfile(harness="claude-code"),
        default_wait_s=0.2,
        max_retries=2,
        backoff_factor_s=0.01,
    )


async def test_worker_join_worker_and_state(
    client: httpx.AsyncClient, worker_settings: WorkerSettings, hub_store: HubStore
) -> None:
    worker = WorkerHubClient(worker_settings, http_client=client)
    res = await worker.join(
        worker.settings.agent_name, "worker", capabilities=["python", "testing"]
    )

    assert res["status"] == "registered"
    assert res["agent"] == "bob"
    assert worker.context_id is not None
    assert hub_store.agent_by_name("bob") is not None


@pytest.mark.parametrize("entry_point", ["join", "join"])
@pytest.mark.parametrize("case", ["version", "revision", "fingerprint", "legacy"])
async def test_worker_registration_checks_bridge_compatibility(
    entry_point: str,
    case: str,
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    settings: HubSettings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _join_guides(settings)
    worker = WorkerHubClient(worker_settings, http_client=client)
    post = worker._post_rpc

    async def report_skew(method: str, params: dict[str, Any]) -> Any:
        meta = params["message"]["metadata"]
        if case == "version":
            meta["hub.bridge_version"] = "999.0"
        elif case == "revision":
            meta["hub.bridge_source"] = {"revision": "b" * 40}
        elif case == "fingerprint":
            meta["hub.result_schema_sha256"] = "0" * 64
        else:
            meta.pop("hub.bridge_version", None)
            meta.pop("hub.result_schema_sha256", None)
        return await post(method, params)

    monkeypatch.setattr("agent_hub.protocol._robomate_revision", lambda: "a" * 40)
    monkeypatch.setattr(worker, "_post_rpc", report_skew)

    async def register() -> dict[str, Any]:
        if entry_point == "join":
            return await worker.join("bob", "implementer")
        return await worker.join(worker.settings.agent_name, "worker")

    if case == "fingerprint":
        with pytest.raises(WorkerProtocolError, match="result schema fingerprint mismatch"):
            await register()
        assert hub_store.agent_by_name("bob") is None
        assert not worker.is_joined
        assert hub_store.next_event() is None
        assert "result schema fingerprint mismatch" in caplog.text
        return

    joined = await register()
    compatibility = joined.get("bridge_compatibility")
    assert compatibility is not None
    event = hub_store.next_event()
    assert event is not None and event.kind is EventKind.AGENT_CHECKED_IN
    assert event.payload["bridge_compatibility"] == compatibility
    assert hub_store.ack_event(event.delivery_id)
    state = hub_store.get_state()
    assert state["agents"][0]["bridge_compatibility"] == compatibility
    assert state["tasks"] == []
    if case == "version":
        assert compatibility["status"] == "compatible"
        assert compatibility["bridge_version"] == "999.0"
        assert compatibility["result_schema_sha256"] == compatibility["hub_result_schema_sha256"]
        assert "bridge version mismatch" in compatibility["warning"]
        assert "bridge version mismatch" in caplog.text
    elif case == "revision":
        assert compatibility["status"] == "compatible"
        assert compatibility["result_schema_sha256"] == compatibility["hub_result_schema_sha256"]
        assert "bridge revision mismatch" in compatibility["warning"]
        assert "bridge revision mismatch" in caplog.text
    else:
        assert compatibility["status"] == "unverified"
        assert compatibility["result_schema_sha256"] is None
        assert "did not report a result schema fingerprint" in caplog.text


async def test_worker_join_reports_the_launch_mode_for_status(
    app: Any, client: httpx.AsyncClient, worker_settings: WorkerSettings
) -> None:
    """#775: the launch mode travels with the join so status can judge a fallback."""

    app.state.rpc.hub_info = {
        "repo_root": "/repo",
        "origin": "git@github.com:example/repo.git",
        "forge": "github",
        "url": "http://hub.test",
        "default_branch": "main",
    }
    configured = replace(worker_settings, environ={"HUB_HARNESS_MODE": "print"})
    worker = WorkerHubClient(configured, http_client=client)
    joined = await worker.join("bob", "implementer")
    assert joined["wait_profile"]["mode"] == "fallback"

    response = await client.post(
        "/rpc", json={"jsonrpc": "2.0", "id": 1, "method": "hub.status", "params": {}}
    )
    assert response.status_code == 200
    bob = next(agent for agent in response.json()["result"]["agents"] if agent["name"] == "bob")
    assert bob["wait_profile"]["launch_mode"] == "print"
    assert bob["wait_profile"]["mode"] == "fallback"


@pytest.mark.hub_settings(max_wait_s=1800)
@pytest.mark.parametrize(
    (
        "environ",
        "ad",
        "launch_mode",
        "mode",
        "max_hold_s",
        "client_budget_s",
        "degraded",
        "reason",
    ),
    [
        (
            {"HUB_HARNESS_MODE": "print"},
            {"mode": "print", "client_budget_s": 1900},
            "print",
            "print",
            1780.0,
            1900.0,
            False,
            None,
        ),
        (
            {"HUB_HARNESS_MODE": "print"},
            None,
            "print",
            "fallback",
            100.0,
            None,
            True,
            "fallback",
        ),
        (
            {},
            None,
            "unknown",
            "fallback",
            100.0,
            None,
            False,
            None,
        ),
        (
            {},
            {"mode": "print", "client_budget_s": 300},
            "unknown",
            "print",
            285.0,
            300.0,
            True,
            "below-profile",
        ),
    ],
    ids=["launched-full", "launched-fallback", "manual", "known-mode-below-profile"],
)
async def test_worker_join_records_the_negotiated_wait_profile(
    app: Any,
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    tmp_path: Path,
    environ: dict[str, str],
    ad: dict[str, Any] | None,
    launch_mode: str,
    mode: str,
    max_hold_s: float,
    client_budget_s: float | None,
    degraded: bool,
    reason: str | None,
) -> None:
    """#852: the join telemetry event carries the profile and its degradation."""

    from agent_hub_common.waits import WaitAdvertisement

    path = tmp_path / "bob.jsonl"
    configured = replace(
        worker_settings,
        environ=environ,
        telemetry_log=path,
        wait_advertisement=None if ad is None else WaitAdvertisement.from_wire(ad),
    )
    worker = WorkerHubClient(configured, http_client=client)
    await worker.join("bob", "implementer")

    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    events = [record for record in records if record["event"] == "join"]
    assert len(events) == 1
    join = events[0]
    assert join["launch_mode"] == launch_mode
    assert join["mode"] == mode
    assert join["max_hold_s"] == max_hold_s
    assert join["client_budget_s"] == client_budget_s
    assert join["degraded"] is degraded
    assert join["degraded_reason"] == reason


@pytest.mark.hub_settings(max_wait_s=1800)
async def test_orchestrator_join_records_the_negotiated_wait_profile(
    app: Any,
    client: httpx.AsyncClient,
    settings: HubSettings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#852: Alice's registration records the same durable profile fields."""

    app.state.rpc.hub_info = {
        "repo_root": "/repo",
        "origin": "git@github.com:example/repo.git",
        "forge": "github",
        "url": "http://hub.test",
        "default_branch": "main",
    }
    settings.guides_dir.mkdir(parents=True, exist_ok=True)
    (settings.guides_dir / "orchestrator.md").write_text("# Orchestrator\n", encoding="utf-8")
    (settings.guides_dir / "forge").mkdir(exist_ok=True)
    (settings.guides_dir / "forge" / "orchestrator-github.md").write_text(
        "# Forge appendix\n", encoding="utf-8"
    )
    path = tmp_path / "alice.jsonl"
    monkeypatch.setenv("HUB_TELEMETRY_LOG", str(path))
    monkeypatch.setenv("HUB_HARNESS_MODE", "print")
    declared = replace(
        WorkerSettings.unjoined(environ={}),
        agent_name="alice",
        environ={"HUB_HARNESS_MODE": "print"},
    )
    worker = WorkerHubClient(declared, http_client=client)
    await worker.join("alice", "orchestrator", harness="claude-code")

    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    events = [record for record in records if record["event"] == "join"]
    assert len(events) == 1
    join = events[0]
    assert join["launch_mode"] == "print"
    assert join["mode"] == "fallback"
    assert join["max_hold_s"] == 100.0
    assert join["client_budget_s"] is None
    assert join["degraded"] is True
    assert join["degraded_reason"] == "fallback"


def test_worker_instance_id_is_generated_once_per_client_startup(
    worker_settings: WorkerSettings,
) -> None:
    first = WorkerHubClient(worker_settings)
    second = WorkerHubClient(worker_settings)

    assert first.worker_instance_id
    assert second.worker_instance_id
    assert first.worker_instance_id != second.worker_instance_id


# #368: tests the client background timer advancing the hub store's heartbeat stamp
# across real time (asyncio.sleep).
@pytest.mark.real_clock
async def test_background_heartbeat_runs_without_llm_tool_calls(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    configured = replace(worker_settings, heartbeat_s=0.01)
    async with WorkerHubClient(configured, http_client=client) as worker:
        await worker.join(worker.settings.agent_name, "worker")
        task = hub_store.assign_task("bob", "implementer", "Long tests", "Run them")
        assignment = await worker.await_assignment(timeout_s=0.2)
        assert assignment["task_id"] == task.id
        before = hub_store.agent_by_name("bob")
        assert before is not None

        # #264 r1-1: wait for evidence, rather than a 40 ms scheduler window.
        async with asyncio.timeout(HEARTBEAT_WAIT_TIMEOUT_S):
            while True:
                after = hub_store.agent_by_name("bob")
                assert after is not None
                if after.last_heartbeat > before.last_heartbeat:
                    break
                await asyncio.sleep(0.01)

        after = hub_store.agent_by_name("bob")
        assert after is not None and after.last_heartbeat > before.last_heartbeat
        assert worker.current_task_id == task.id
        assert f"worker-heartbeat-{configured.agent_name}" in {
            running.get_name() for running in asyncio.all_tasks()
        }

    assert f"worker-heartbeat-{configured.agent_name}" not in {
        running.get_name() for running in asyncio.all_tasks()
    }


# #1068: a released interactive worker (terminal still open) kept sending
# heartbeats, logging ConnectErrors for hours after release/hub shutdown.
@pytest.mark.real_clock
async def test_released_worker_stops_heartbeating_until_it_rejoins(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    configured = replace(worker_settings, heartbeat_s=0.01)
    heartbeat_task_name = f"worker-heartbeat-{configured.agent_name}"

    async def stamp_advances_past(stamp: str) -> None:
        async with asyncio.timeout(HEARTBEAT_WAIT_TIMEOUT_S):
            while True:
                row = hub_store.agent_by_name("bob")
                assert row is not None
                if row.last_heartbeat > stamp:
                    break
                await asyncio.sleep(0.01)

    async with WorkerHubClient(configured, http_client=client) as worker:
        await worker.join(worker.settings.agent_name, "worker")
        joined = hub_store.agent_by_name("bob")
        assert joined is not None
        await stamp_advances_past(joined.last_heartbeat)

        hub_store.release_agent("bob")
        assert await worker.await_assignment(timeout_s=LIVENESS_S) == {"release": True}
        # The timer stops at release, not merely between ticks: no task
        # remains to send (or retry and log) another heartbeat.
        assert heartbeat_task_name not in {running.get_name() for running in asyncio.all_tasks()}
        released = hub_store.agent_by_name("bob")
        assert released is not None
        assert await worker.heartbeat() is False
        after_release = hub_store.agent_by_name("bob")
        assert after_release is not None
        assert after_release.last_heartbeat == released.last_heartbeat

        # A supported rejoin (fresh check-in, same name/role) resumes it.
        await worker.join("bob", "worker")
        rejoined = hub_store.agent_by_name("bob")
        assert rejoined is not None
        await stamp_advances_past(rejoined.last_heartbeat)
        assert heartbeat_task_name in {running.get_name() for running in asyncio.all_tasks()}

    assert heartbeat_task_name not in {running.get_name() for running in asyncio.all_tasks()}


async def test_telemetry_records_the_hub_url_at_startup_and_on_each_heartbeat(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    tmp_path: Path,
) -> None:
    """#126: the URL the worker dialed, to set beside the address the hub saw."""

    telemetry_path = tmp_path / "bob.jsonl"
    configured = replace(worker_settings, heartbeat_s=0.01, telemetry_log=telemetry_path)
    async with WorkerHubClient(configured, http_client=client) as worker:
        await worker.join(worker.settings.agent_name, "worker")
        # The same scheduler race as the background-heartbeat test (#264).
        # Observe the emitted record, so the request and telemetry write finish.
        async with asyncio.timeout(HEARTBEAT_WAIT_TIMEOUT_S):
            while True:
                records = [
                    json.loads(line)
                    for line in telemetry_path.read_text(encoding="utf-8").splitlines()
                ]
                if any(record.get("event") == "heartbeat" for record in records):
                    break
                await asyncio.sleep(0.01)

    records = [json.loads(line) for line in telemetry_path.read_text(encoding="utf-8").splitlines()]
    [started] = [record for record in records if record["event"] == "session_started"]
    heartbeats = [record for record in records if record["event"] == "heartbeat"]
    assert started["hub_url"] == BASE_URL
    assert heartbeats
    assert all(record["hub_url"] == BASE_URL for record in heartbeats)
    # The in-process transport reports a loopback peer, as a WSL worker would.
    bob = hub_store.agent_by_name("bob")
    assert bob is not None
    assert (bob.checkin_remote_addr, bob.last_remote_addr) == ("127.0.0.1", "127.0.0.1")


def test_bridge_telemetry_names_the_launchers_pinned_hub(tmp_path: Path) -> None:
    """#705: the release record a joined launcher accepts carries its hub pin."""

    telemetry_log = tmp_path / "bob.jsonl"
    configured = WorkerSettings(
        hub_url=BASE_URL,
        token=TOKEN,
        agent_name="bob",
        telemetry_log=telemetry_log,
        environ={"ROBOMATE_HUB_ID": "hub-a"},
    )
    worker = WorkerHubClient(configured)
    worker.telemetry.emit("tool_call", tool="await_assignment", phase="success", outcome="release")

    rows = [json.loads(line) for line in telemetry_log.read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["outcome"] == "release"
    assert [row["hub_id"] for row in rows] == ["hub-a", "hub-a"]


async def test_a_restarted_worker_checks_in_at_once_and_finishes_its_task(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    tmp_path: Path,
) -> None:
    """#115: a resumed headless harness starts a new worker-mcp mid-task."""

    telemetry_path = tmp_path / "bob.jsonl"
    configured = replace(worker_settings, telemetry_log=telemetry_path)
    async with WorkerHubClient(configured, http_client=client) as first:
        await first.join(first.settings.agent_name, "worker")
        task = hub_store.assign_task("bob", "implementer", "Task 1", "Do it")
        assert (await first.await_assignment(timeout_s=0.2))["task_id"] == task.id

    events = [
        json.loads(line)["event"]
        for line in telemetry_path.read_text(encoding="utf-8").splitlines()
    ]
    assert events[-2:] == ["detach", "session_stopped"]

    async with WorkerHubClient(configured, http_client=client) as second:
        assert (await second.join(second.settings.agent_name, "worker"))["status"] == "registered"
        res = await second.submit_result(
            task.id,
            ImplementerResult(
                outcome=ImplementerOutcome.COMPLETED,
                summary="Finished after a restart",
                pr_url="https://github.com/org/repo/pull/1",
                head_sha="0123456789abcdef0123456789abcdef01234567",
            ),
        )
    assert res["status"] == "completed"
    stored = hub_store.get_task(task.id)
    assert stored is not None and stored.state is TaskState.COMPLETED


async def test_join_worker_reports_the_launcher_profile_to_get_state(
    client: httpx.AsyncClient, worker_settings: WorkerSettings, hub_store: HubStore
) -> None:
    configured = AgentProfile(
        harness="codex",
        harness_version="0.154.0",
        provider="openai",
        model="example-codex-model",
        model_source=ModelSource.ENV,
        capabilities=("python",),
    )
    worker = WorkerHubClient(replace(worker_settings, profile=configured), http_client=client)

    # The launcher's model wins over the agent's own belief about itself, but
    # that belief is recorded beside it rather than discarded (#77).
    res = await worker.join(
        worker.settings.agent_name, "worker", capabilities=["gh", "python"], model="something-else"
    )

    expected = {
        "harness": "codex",
        "harness_source": "env",
        "harness_version": "0.154.0",
        "provider": "openai",
        "model": "example-codex-model",
        "model_source": "env",
        "effort": "unknown",
        "effort_source": "unknown",
        "capabilities": ["python", "gh"],
        "workspace_id": None,
        "declared_model": "something-else",
    }
    [agent] = hub_store.get_state()["agents"]
    assert {key: agent[key] for key in expected} == expected
    assert agent["model_mismatch"] is True
    assert res["profile"] == expected
    event = hub_store.next_event()
    assert event is not None and event.kind is EventKind.AGENT_CHECKED_IN
    assert event.payload["model"] == "example-codex-model"
    assert event.payload["declared_model"] == "something-else"
    assert event.payload["model_mismatch"] is True


@pytest.mark.parametrize(
    ("declared", "model", "source", "recorded"),
    [
        ("claude-opus-5", "claude-opus-5", "declared", "claude-opus-5"),
        (" ", "unknown", "unknown", "unknown"),
        ("unknown", "unknown", "unknown", "unknown"),
        (None, "unknown", "unknown", "unknown"),
    ],
)
async def test_a_declared_model_is_used_only_when_the_launcher_names_none(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    declared: str | None,
    model: str,
    source: str,
    recorded: str,
) -> None:
    worker = WorkerHubClient(worker_settings, http_client=client)

    await worker.join(worker.settings.agent_name, "worker", model=declared)

    [agent] = hub_store.get_state()["agents"]
    assert (agent["harness"], agent["model"], agent["model_source"]) == (
        "claude-code",
        model,
        source,
    )
    assert agent["provider"] == agent["harness_version"] == "unknown"
    # Unset HUB_MODEL: the declared model agrees with `model`; a runtime that
    # reported nothing stays `unknown`, never guessed.
    assert agent["declared_model"] == recorded
    assert agent["model_mismatch"] is False


async def test_get_role_guide_conditional_fetch(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    settings: HubSettings,
) -> None:
    """#22 Step 4: a repeat fetch is conditional; edits and force return full text."""
    settings.guides_dir.mkdir(parents=True, exist_ok=True)
    guide_file = settings.guides_dir / "implementer.md"
    guide_file.write_text("# Implementer Guide\nDo the work.", encoding="utf-8")
    (settings.guides_dir / "forge").mkdir(parents=True, exist_ok=True)
    (settings.guides_dir / "forge" / "github.md").write_text("# Appendix\n", encoding="utf-8")

    worker = WorkerHubClient(worker_settings, http_client=client)

    # Invalid slug rejection
    with pytest.raises(ValueError, match="use the role from the assignment"):
        await worker.get_role_guide("Implementer")
    with pytest.raises(ValueError, match="use the role from the assignment"):
        await worker.get_role_guide("../traversal")

    # Unknown guide -> 404 / FileNotFoundError
    with pytest.raises(FileNotFoundError, match="report the missing guide to the operator"):
        await worker.get_role_guide("reviewer")

    # Fetch guide: first delivery is the full composed text.
    content = await worker.get_role_guide("implementer")
    assert "Implementer Guide" in content
    assert "# Appendix" in content

    # An unchanged repeat fetch validates conditionally and returns the exact
    # compact text naming the composed guide's digest.
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    unchanged = await worker.get_role_guide("implementer")
    assert unchanged == (
        f"unchanged ({digest}): the copy you received earlier in this session "
        "still applies; call get_role_guide(role=implementer, force=True) "
        "if your context was compacted"
    )

    # force=True returns the full text even when unchanged.
    forced = await worker.get_role_guide("implementer", force=True)
    assert forced == content

    # Editing the file on disk changes the ETag: the next conditional fetch
    # delivers the full updated text, and the one after names the new digest.
    guide_file.write_text("# Updated Guide\nNew instructions.", encoding="utf-8")
    updated = await worker.get_role_guide("implementer")
    assert "# Updated Guide" in updated
    assert "New instructions." in updated
    updated_digest = hashlib.sha256(updated.encode("utf-8")).hexdigest()
    assert updated_digest != digest
    assert (await worker.get_role_guide("implementer")).startswith(f"unchanged ({updated_digest})")


async def test_await_assignment_and_release(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    worker = WorkerHubClient(worker_settings, http_client=client)

    # Calling before check-in raises error
    with pytest.raises(RuntimeError, match="call join first"):
        await worker.await_assignment()

    await worker.join(worker.settings.agent_name, "worker")

    # Timeout when no assignment pending
    timeout_res = await worker.await_assignment(timeout_s=0.05)
    assert timeout_res == {"timeout": True}

    # Assignment wake-up
    async def assign() -> None:
        await wait_until(
            lambda: bool(
                (w := hub_store.activity.worker("bob", worker.worker_instance_id)) and w.holds
            ),
            "worker to hold on await_assignment",
        )
        hub_store.assign_task("bob", "implementer", "Fix issue #42", "Write code and tests")

    assignment_task = asyncio.create_task(worker.await_assignment(timeout_s=LIVENESS_S))
    await asyncio.gather(assign(), assignment_task)

    assignment = assignment_task.result()
    assert assignment["role"] == "implementer"
    assert "Write code and tests" in assignment["instructions"]
    assert assignment["task_id"] != ""

    # Release
    hub_store.release_agent("bob")
    release_res = await worker.await_assignment(timeout_s=LIVENESS_S)
    assert release_res == {"release": True}


async def test_report_progress_and_submit_result(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    task = hub_store.assign_task("bob", "implementer", "Task 1", "Do it")

    # Progress
    prog_res = await worker.report_progress(task.id, "50% done")
    assert prog_res == {"ok": True, "note": "50% done"}
    event = hub_store.next_event()
    while event and event.payload.get("task_id") != task.id:
        event = hub_store.next_event()
    assert event is not None and event.payload.get("note") == "50% done"

    # Submit result
    with pytest.raises(ValueError, match="use the typed result object"):
        await worker.submit_result(task.id, "unknown", "bad status")

    res = await worker.submit_result(
        task.id,
        ImplementerResult(
            outcome=ImplementerOutcome.COMPLETED,
            summary="Finished successfully",
            pr_url="https://github.com/pr/1",
            head_sha="0123456789abcdef0123456789abcdef01234567",
        ),
        artifacts=[{"name": "pr", "url": "https://github.com/pr/1"}],
    )
    assert res["status"] == "completed"
    assert res["task_id"] == task.id
    stored_task = hub_store.get_task(task.id)
    assert stored_task is not None and stored_task.state == TaskState.COMPLETED


@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)
async def test_ask_orchestrator_reply_and_retry_correlation(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    task = hub_store.assign_task("bob", "implementer", "Task 1", "Instructions")
    while hub_store.next_event() is not None:
        pass

    # 1. Ask question with answer
    async def answer() -> None:
        await wait_until(
            lambda: (
                (t := hub_store.get_task(task.id)) is not None
                and t.state == TaskState.INPUT_REQUIRED
            ),
            "task to reach INPUT_REQUIRED",
        )
        event = hub_store.next_event()
        assert event is not None and event.kind is EventKind.WORKER_QUESTION
        hub_store.reply(
            task.id,
            "Use SQLite for persistence.",
            message_id=event.payload["message_id"],
        )

    ask_task = asyncio.create_task(
        worker.ask_orchestrator(task.id, "Which database?", timeout_s=LIVENESS_S)
    )
    await asyncio.gather(answer(), ask_task)
    reply = ask_task.result()
    assert reply == {"reply": "Use SQLite for persistence."}

    # 2. Ask question that times out
    timeout_res = await worker.ask_orchestrator(task.id, "Second question?", timeout_s=0.05)
    assert timeout_res == {"timeout": True}
    assert task.id in worker._pending_questions
    saved_msg_id = worker._pending_questions[task.id][1]
    assert saved_msg_id != ""

    # Alice answers while worker is retrying in the gap
    event = hub_store.next_event()
    assert event is not None and event.kind is EventKind.WORKER_QUESTION
    hub_store.reply(
        task.id,
        "The answer given in the gap.",
        message_id=event.payload["message_id"],
    )

    # 3. Retry uses the saved message_id and picks up the answer
    retry_res = await worker.ask_orchestrator(task.id, "Second question?", timeout_s=LIVENESS_S)
    assert retry_res == {"reply": "The answer given in the gap."}
    assert task.id not in worker._pending_questions

    # 4. Asking a different question after timeout generates a new message_id
    timeout_diff_1 = await worker.ask_orchestrator(task.id, "Question A?", timeout_s=0.05)
    assert timeout_diff_1 == {"timeout": True}
    msg_id_a = worker._pending_questions[task.id][1]

    timeout_diff_2 = await worker.ask_orchestrator(task.id, "Question B?", timeout_s=0.05)
    assert timeout_diff_2 == {"timeout": True}
    msg_id_b = worker._pending_questions[task.id][1]
    assert msg_id_b != msg_id_a


@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)
async def test_ask_orchestrator_manual_termination_override(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    task = hub_store.assign_task("bob", "implementer", "Task 1", "Instructions")

    async def cancel_task() -> None:
        await wait_until(
            lambda: (
                (t := hub_store.get_task(task.id)) is not None
                and t.state == TaskState.INPUT_REQUIRED
            ),
            "task to reach INPUT_REQUIRED",
        )
        hub_store.set_task_state(task.id, TaskState.CANCELED, "Task aborted by user")

    ask_task = asyncio.create_task(
        worker.ask_orchestrator(task.id, "How to proceed?", timeout_s=LIVENESS_S)
    )
    await asyncio.gather(cancel_task(), ask_task)

    res = ask_task.result()
    assert res.get("task_ended") is True
    assert res.get("state") == "canceled"
    assert "aborted" in str(res.get("note"))
    assert task.id not in worker._pending_questions


@pytest.mark.hub_settings(max_wait_s=LIVENESS_S)
async def test_ask_orchestrator_cancellation_without_result_summary(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    task = hub_store.assign_task("bob", "implementer", "Task 1", "Instructions")

    async def cancel_task() -> None:
        await wait_until(
            lambda: (
                (t := hub_store.get_task(task.id)) is not None
                and t.state == TaskState.INPUT_REQUIRED
            ),
            "task to reach INPUT_REQUIRED",
        )
        hub_store.cancel_task(task.id)

    ask_task = asyncio.create_task(
        worker.ask_orchestrator(task.id, "How to proceed?", timeout_s=LIVENESS_S)
    )
    await asyncio.gather(cancel_task(), ask_task)

    res = ask_task.result()
    assert res.get("task_ended") is True
    assert res.get("state") == "canceled"
    assert res.get("note") == "canceled"
    assert task.id not in worker._pending_questions


async def test_stream_rpc_json_error_raises_protocol_error(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    worker = WorkerHubClient(worker_settings, http_client=client)
    # 1. await_assignment with unknown contextId raises WorkerProtocolError
    worker.context_id = "invalid-context-id"
    with pytest.raises(WorkerProtocolError) as exc_info:
        await worker.await_assignment(timeout_s=0.5)
    assert "unknown context" in exc_info.value.message.lower()

    # 2. ask_orchestrator on a task not assigned to bob raises WorkerProtocolError
    worker.context_id = None
    await worker.join(worker.settings.agent_name, "worker")
    hub_store.register_worker("charlie")
    charlie_task = hub_store.assign_task("charlie", "implementer", "Task Charlie", "Inst")
    with pytest.raises(WorkerProtocolError) as exc_info:
        await worker.ask_orchestrator(charlie_task.id, "Question?", timeout_s=0.5)
    assert "not assigned to bob" in exc_info.value.message.lower()


@pytest.mark.parametrize(
    ("content_type", "body", "guidance"),
    [
        ("text/plain", "private body", "report the unexpected streaming response"),
        ("application/json", '{"private": "body"}', "report the protocol mismatch"),
        ("text/event-stream", 'data: ["private"]\n\n', "report the malformed stream"),
        ("text/event-stream", ": private\n\n", "retry the same wait"),
    ],
)
async def test_malformed_wait_response_points_to_recovery(
    worker_settings: WorkerSettings, content_type: str, body: str, guidance: str
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": content_type}, text=body)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url=BASE_URL
    ) as client:
        worker = WorkerHubClient(worker_settings, http_client=client)
        with pytest.raises(WorkerProtocolError, match=guidance) as error:
            await worker._stream_rpc("message/stream", {}, 1)
        assert "private" not in str(error.value)


async def test_worker_join_reports_how_to_correct_role_and_identity(
    client: httpx.AsyncClient, worker_settings: WorkerSettings
) -> None:
    worker = WorkerHubClient(worker_settings, http_client=client)
    with pytest.raises(ValueError, match="use the standing role assigned by the operator"):
        await worker.join("bob", "private-role")
    try:
        await worker.join("bob", "worker")
        with pytest.raises(ValueError, match="use whoami to check the session"):
            await worker.join("bob", "implementer")
    finally:
        await worker.close()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "error",
    [httpx.ReadError, httpx.ReadTimeout],
)
async def test_transport_failure_names_type_and_recovery(
    worker_settings: WorkerSettings, stream: bool, error: type[httpx.TransportError]
) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise error("private transport detail", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail), base_url=BASE_URL) as client:
        worker = WorkerHubClient(replace(worker_settings, max_retries=0), http_client=client)
        with pytest.raises(error) as exc:
            if stream:
                await worker._stream_rpc("test", {}, 1)
            else:
                await worker._request_with_retry("GET", "/")
        message = str(exc.value)
        assert error.__name__ in message and "check the session with whoami" in message
        assert "private transport detail" not in message


async def test_retry_on_503(worker_settings: WorkerSettings, tmp_path: Path) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(200, json={"status": "ok"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(
        transport=transport, base_url=worker_settings.hub_url
    ) as mock_client:
        telemetry_path = tmp_path / "retry.jsonl"
        configured = replace(worker_settings, telemetry_log=telemetry_path)
        worker = WorkerHubClient(configured, http_client=mock_client)
        resp = await worker._request_with_retry("GET", "/healthz")
        assert resp.status_code == 200
        assert attempts == 2
        records = [
            json.loads(line) for line in telemetry_path.read_text(encoding="utf-8").splitlines()
        ]
        retries = [record for record in records if record.get("event") == "retry"]
        assert len(retries) == 1
        assert retries[0]["attempt"] == 1
        assert retries[0]["reason"] == "http_503"


async def test_worker_submit_typed_implementer_result(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    task = hub_store.assign_task("bob", "implementer", "Task 1", "Do it")

    res = await worker.submit_result(
        task.id,
        ImplementerResult(
            outcome=ImplementerOutcome.COMPLETED,
            summary="All tests pass",
            pr_url="https://github.com/org/repo/pull/1",
            head_sha="0123456789abcdef0123456789abcdef01234567",
        ),
    )
    assert res["status"] == "completed"
    assert res["task_id"] == task.id
    assert res["result"]["pr_url"] == "https://github.com/org/repo/pull/1"

    stored_task = hub_store.get_task(task.id)
    assert stored_task is not None and stored_task.state == TaskState.COMPLETED
    assert stored_task.result is not None
    assert stored_task.result.get("pr_url") == "https://github.com/org/repo/pull/1"


async def test_worker_submit_typed_reviewer_result(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    task = hub_store.assign_task(
        "bob",
        "reviewer",
        "Review PR",
        "Review it",
        pr_head_sha="0123456789abcdef0123456789abcdef01234567",
    )

    res = await worker.submit_result(
        task.id,
        ReviewerResult(
            verdict=ReviewerVerdict.APPROVED,
            summary="Looks great!",
            reviewed_head_sha="0123456789abcdef0123456789abcdef01234567",
        ),
    )
    assert res["status"] == "completed"
    assert res["result"]["verdict"] == "approved"

    stored_task = hub_store.get_task(task.id)
    assert stored_task is not None and stored_task.state == TaskState.COMPLETED
    assert stored_task.result is not None
    assert stored_task.result.get("reviewed_head_sha") == (
        "0123456789abcdef0123456789abcdef01234567"
    )


async def test_worker_rebase_assignment_and_result(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    head = "0123456789abcdef0123456789abcdef01234567"
    rebased = "abcdef0123456789abcdef0123456789abcdef01"
    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    hub_store.assign_task("bob", "rebase", "Rebase #7", "Bring it up to date", pr_head_sha=head)

    assignment = await worker.await_assignment(timeout_s=1.0)
    res = await worker.submit_result(
        assignment["task_id"],
        RebaseResult(
            outcome=ImplementerOutcome.COMPLETED,
            head_sha=rebased,
            conflict_files=["README.md"],
            resolution_summary="Kept both paragraphs.",
            summary="Rebased onto main",
        ),
    )

    assert assignment["role"] == "rebase"
    assert assignment["pr_head_sha"] == head
    assert res["status"] == "completed"
    stored = hub_store.get_task(assignment["task_id"])
    assert stored is not None and stored.result is not None
    assert stored.result["head_sha"] == rebased
    assert stored.result["conflict_files"] == ["README.md"]


async def test_worker_submit_result_validation_failure_leaves_task_working(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    task = hub_store.assign_task("bob", "implementer", "Task 1", "Do it")
    assignment = await worker.await_assignment()
    assert assignment["task_id"] == task.id

    # Invalid result: outcome=completed but missing pr_url and head_sha
    invalid_payload = {
        "outcome": "completed",
        "summary": "Finished without PR",
    }

    with pytest.raises(WorkerProtocolError) as exc_info:
        await worker.submit_result(task.id, invalid_payload)

    assert "requires pr_url" in exc_info.value.message
    # Task remains in working state
    stored_task = hub_store.get_task(task.id)
    assert stored_task is not None and stored_task.state == TaskState.WORKING

    # Correct and retry: should succeed
    valid_payload = {
        "outcome": "completed",
        "summary": "Finished with PR",
        "pr_url": "https://github.com/org/repo/pull/42",
        "head_sha": "0123456789abcdef0123456789abcdef01234567",
    }
    res = await worker.submit_result(task.id, valid_payload)
    assert res["status"] == "completed"

    stored_task = hub_store.get_task(task.id)
    assert stored_task is not None and stored_task.state == TaskState.COMPLETED


async def test_worker_idempotent_submit_result_and_conflict(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    task = hub_store.assign_task("bob", "implementer", "Task 1", "Do it")

    result = {
        "outcome": "completed",
        "summary": "First try",
        "pr_url": "https://github.com/org/repo/pull/10",
        "head_sha": "0123456789abcdef0123456789abcdef01234567",
    }

    # First submission
    res1 = await worker.submit_result(task.id, result)
    assert res1["status"] == "completed"

    # Replay identical submission: should reuse operation_id and return cleanly
    res2 = await worker.submit_result(task.id, result)
    assert res2["status"] == "completed"

    # Conflicting submission with same operation_id explicitly passed
    pending_op_id = worker._pending_results[task.id][1]
    with pytest.raises(WorkerProtocolError) as exc_info:
        await worker.submit_result(
            task.id,
            {"outcome": "failed", "summary": "Changed my mind"},
            operation_id=pending_op_id,
        )
    assert exc_info.value.code == -32600
    msg = exc_info.value.message.lower()
    assert "conflict" in msg or "already executed" in msg


async def test_worker_join_whoami_and_takeover_over_a2a(
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
) -> None:
    settings.guides_dir.mkdir(parents=True, exist_ok=True)
    (settings.guides_dir / "worker.md").write_text("# Worker Guide\n", encoding="utf-8")
    (settings.guides_dir / "implementer.md").write_text("# Implementer Guide\n", encoding="utf-8")
    (settings.guides_dir / "forge").mkdir(parents=True, exist_ok=True)
    (settings.guides_dir / "forge" / "github.md").write_text("# Appendix\n", encoding="utf-8")

    unjoined = WorkerSettings.unjoined(
        profile=AgentProfile(harness="claude-code", harness_source=ModelSource.INSTALL),
        environ={"ROBOMATE_HUB_URL": BASE_URL, "ROBOMATE_TOKEN": TOKEN},
        default_wait_s=0.2,
    )
    async with WorkerHubClient(unjoined, http_client=client) as first:
        before = await first.whoami()
        assert before["joined"] is False
        assert before["hub"] is not None
        assert before["hub"]["name"] == "hub"
        assert before["hub"]["url"] == settings.public_url

        join_res = await first.join(
            role="implementer",
            name="bob",
            model="claude-opus-4-7",
            effort="xhigh",
            capabilities=["python", "git"],
        )
        assert join_res["status"] == "registered"
        assert join_res["agent"] == "bob"
        assert join_res["role"] == "implementer"
        assert join_res["hub"]["name"] == "hub"
        assert "workspace_path" in join_res
        assert join_res["cwd_inside_workspace"] is True
        assert join_res["profile"]["harness"] == "claude-code"
        assert join_res["profile"]["harness_source"] == "install"
        assert join_res["profile"]["model"] == "claude-opus-4-7"
        assert join_res["profile"]["model_source"] == "declared"
        assert join_res["profile"]["effort"] == "xhigh"
        assert join_res["profile"]["effort_source"] == "declared"

        task = hub_store.assign_task("bob", "implementer", "Fix #238", "Implement join")
        after = await first.whoami()
        assert after["joined"] is True
        assert after["name"] == "hub"
        assert after["agent_name"] == "bob"
        assert after["role"] == "implementer"
        assert after["hub"] == settings.public_url
        assert after["status"] == "active"
        assert after["current_task"] == {
            "task_id": task.id,
            "role": "implementer",
            "title": "Fix #238",
            "state": "submitted",
        }
        assert after["last_seen"] is not None

        # Without takeover=True, a second live session under the same name is refused
        async with WorkerHubClient(unjoined, http_client=client) as duplicate:
            with pytest.raises(WorkerProtocolError, match=r"(?i)takeover=true"):
                await duplicate.join(role="implementer", name="bob")

        # With takeover=True, the new session supersedes the first and reattaches the task
        async with WorkerHubClient(unjoined, http_client=client) as replacement:
            takeover_res = await replacement.join(
                role="implementer",
                name="bob",
                takeover=True,
            )
            assert takeover_res["reattached_task"] is not None
            assert takeover_res["reattached_task"]["task_id"] == task.id
            assert takeover_res["reattached_task"]["role"] == "implementer"
            assert takeover_res["reattached_task"]["title"] == "Fix #238"
            assert takeover_res["reattached_task"]["state"] == "working"
            assert replacement.current_task_id == task.id

            # Old session's await_assignment now fails with superseded instance error
            with pytest.raises(WorkerProtocolError, match="superseded"):
                await first.await_assignment(timeout_s=0.1)

            # Replacement can finish the task directly
            done = await replacement.submit_result(
                task.id,
                ImplementerResult(
                    outcome=ImplementerOutcome.COMPLETED,
                    summary="Finished after takeover",
                    pr_url="https://github.com/org/repo/pull/238",
                    head_sha="0123456789abcdef0123456789abcdef01234567",
                ),
            )
            assert done["status"] == "completed"


async def test_join_declared_model_no_mismatch(
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
) -> None:
    """#87: join with declared exact ID and no HUB_MODEL gives declared source and no mismatch."""
    settings.guides_dir.mkdir(parents=True, exist_ok=True)
    (settings.guides_dir / "worker.md").write_text("# Worker Guide\n", encoding="utf-8")
    (settings.guides_dir / "implementer.md").write_text("# Implementer Guide\n", encoding="utf-8")
    (settings.guides_dir / "forge").mkdir(parents=True, exist_ok=True)
    (settings.guides_dir / "forge" / "github.md").write_text("# Appendix\n", encoding="utf-8")

    unjoined = WorkerSettings.unjoined(
        profile=AgentProfile(harness="claude-code", harness_source=ModelSource.INSTALL),
        environ={"ROBOMATE_HUB_URL": BASE_URL, "ROBOMATE_TOKEN": TOKEN},
        default_wait_s=0.2,
    )
    async with WorkerHubClient(unjoined, http_client=client) as worker:
        res = await worker.join(
            role="implementer",
            name="bob",
            model="claude-opus-5-5",
        )
        assert res["profile"]["model"] == "claude-opus-5-5"
        assert res["profile"]["model_source"] == "declared"
        agent = hub_store.agent_by_name("bob")
        assert agent is not None
        assert agent.model == "claude-opus-5-5"
        assert agent.model_source == ModelSource.DECLARED
        assert agent.declared_model == "claude-opus-5-5"
        state = hub_store.get_state()
        agent_summary = next(a for a in state["agents"] if a["name"] == "bob")
        assert agent_summary["model_mismatch"] is False


async def test_await_assignment_redelivers_held_task_with_flag(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    """#326: second await_assignment returns the held task, flagged."""

    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    task = hub_store.assign_task("bob", "implementer", "Task 1", "Do it")

    first = await worker.await_assignment(timeout_s=1.0)
    assert first["task_id"] == task.id
    assert "already_held" not in first

    second = await worker.await_assignment(timeout_s=0.2)
    assert second["task_id"] == task.id
    assert second["already_held"] is True


async def test_finished_task_errors_name_held_task(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    """#326: progress/result on a finished task name the held open task."""

    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    first = hub_store.assign_task("bob", "implementer", "First", "Do first")
    first_claim = await worker.await_assignment(timeout_s=1.0)
    assert first_claim["task_id"] == first.id
    await worker.submit_result(
        first.id,
        {
            "outcome": "completed",
            "summary": "done",
            "pr_url": "https://github.com/org/repo/pull/1",
            "head_sha": "0123456789abcdef0123456789abcdef01234567",
        },
    )
    second = hub_store.assign_task("bob", "implementer", "Second", "Do second")
    held = await worker.await_assignment(timeout_s=1.0)
    assert held["task_id"] == second.id

    with pytest.raises(WorkerProtocolError) as prog_info:
        await worker.report_progress(first.id, "late note")
    assert second.id in prog_info.value.message
    assert "use that task_id" in prog_info.value.message

    with pytest.raises(WorkerProtocolError) as res_info:
        await worker.submit_result(first.id, {"outcome": "failed", "summary": "again"})
    assert second.id in res_info.value.message

    with pytest.raises(WorkerProtocolError) as ask_info:
        await worker.ask_orchestrator(first.id, "late question?", timeout_s=0.2)
    assert second.id in ask_info.value.message


async def test_finished_task_errors_without_held_point_to_await(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    """#326: with no held task, finished-task errors direct to await_assignment."""

    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    task = hub_store.assign_task("bob", "implementer", "Task 1", "Do it")
    claimed = await worker.await_assignment(timeout_s=1.0)
    assert claimed["task_id"] == task.id
    await worker.submit_result(
        task.id,
        {
            "outcome": "completed",
            "summary": "done",
            "pr_url": "https://github.com/org/repo/pull/1",
            "head_sha": "0123456789abcdef0123456789abcdef01234567",
        },
    )
    with pytest.raises(WorkerProtocolError) as exc_info:
        await worker.report_progress(task.id, "late note")
    assert "hold no open task" in exc_info.value.message
    assert "await_assignment" in exc_info.value.message


async def test_worker_await_assignment_surfaces_branch(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    """M2 Step 7c r1-1: an assignment carrying hub.branch returns branch."""

    from agent_hub.database import database

    hub_store.hub_name = "testhub"
    state = hub_store.get_state()
    workflow_id = state["workflow"]["id"]
    with database(hub_store.path) as connection:
        connection.execute(
            "UPDATE workflow SET goal = ? WHERE id = ?",
            ("Address issue `o/r#99`, merge it.", workflow_id),
        )
    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    task = hub_store.assign_task("bob", "implementer", "Build", "Do it")
    assert task.branch == "robomate/testhub/bob/99"
    assignment = await worker.await_assignment(timeout_s=1.0)
    assert assignment["task_id"] == task.id
    assert assignment["branch"] == "robomate/testhub/bob/99"


async def test_repeat_reminder_is_compact_and_bridge_restart_recovers_full_text(
    client: httpx.AsyncClient, worker_settings: WorkerSettings, hub_store: HubStore
) -> None:
    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    task = hub_store.assign_task("bob", "implementer", "Recovery", "Full task text")
    fresh = await worker.await_assignment(timeout_s=0)
    recovery = await worker.await_assignment(timeout_s=0)
    assert recovery == {**fresh, "already_held": True}
    reminder = await worker.await_assignment(timeout_s=0)
    assert reminder == {"task_id": task.id, "title": task.title, "already_held": True}
    assert await worker.await_assignment(timeout_s=0, include_instructions=True) == recovery
    assert await worker.await_assignment(timeout_s=0) == reminder
    restarted = WorkerHubClient(worker_settings, http_client=client)
    restarted.context_id = worker.context_id
    restarted.worker_instance_id = worker.worker_instance_id
    assert await restarted.await_assignment(timeout_s=0) == recovery


# -- #511: a launcher-pinned bridge fails closed and honours ROBOMATE_HUB_ID -----


def _register_live_hub(
    tmp_path: Path,
    hub_id: str,
    name: str,
    env: dict[str, str],
    healthz: Callable[[str], str],
) -> str:
    """Register a hub whose /healthz answers its id and whose token is the hub's."""

    url = healthz(hub_id)
    state = tmp_path / name / "state"
    state.mkdir(parents=True)
    write_hub_json(state, {"hub_id": hub_id, "name": name, "url": url, "pid": None})
    token = tmp_path / name / "token"
    token.write_text(TOKEN, encoding="utf-8")
    checkout = tmp_path / name / "checkout"
    checkout.mkdir()
    register(
        {
            "hub_id": hub_id,
            "name": name,
            "checkout": str(checkout),
            "git_common_dir": str(checkout / ".git"),
            "state_dir": str(state),
            "token_file": str(token),
            "url": url,
            "pid": None,
        },
        env,
    )
    return url


def _register_down_hub(tmp_path: Path, hub_id: str, name: str, env: dict[str, str]) -> None:
    """Register a hub whose /healthz URL refuses connections (hub is down)."""

    url = closed_port_url()
    state = tmp_path / name / "state"
    state.mkdir(parents=True)
    write_hub_json(state, {"hub_id": hub_id, "name": name, "url": url, "pid": None})
    token = tmp_path / name / "token"
    token.write_text(TOKEN, encoding="utf-8")
    checkout = tmp_path / name / "checkout"
    checkout.mkdir()
    register(
        {
            "hub_id": hub_id,
            "name": name,
            "checkout": str(checkout),
            "git_common_dir": str(checkout / ".git"),
            "state_dir": str(state),
            "token_file": str(token),
            "url": url,
            "pid": None,
        },
        env,
    )


def _register_bound_down_hub(tmp_path: Path, hub_id: str, name: str) -> Path:
    """A checkout bound to a hub whose /healthz URL refuses connections."""

    checkout = tmp_path / name / "checkout"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)
    state = tmp_path / name / "state"
    state.mkdir(parents=True)
    token = tmp_path / name / "token"
    token.write_text(TOKEN, encoding="utf-8")
    write_hub_json(state, {"hub_id": hub_id, "name": name, "url": closed_port_url(), "pid": None})
    write_binding(
        checkout_git_dir(checkout),
        Binding("owner", hub_id, name, checkout, state, token),
    )
    return checkout


def _join_guides(settings: HubSettings) -> None:
    settings.guides_dir.mkdir(parents=True, exist_ok=True)
    (settings.guides_dir / "worker.md").write_text("# Worker Guide\n", encoding="utf-8")
    (settings.guides_dir / "implementer.md").write_text("# Implementer Guide\n", encoding="utf-8")
    (settings.guides_dir / "forge").mkdir(parents=True, exist_ok=True)
    (settings.guides_dir / "forge" / "github.md").write_text("# Appendix\n", encoding="utf-8")


async def test_unbound_bridge_fails_closed_without_listing_hubs(
    tmp_path: Path, healthz: Callable[[str], str]
) -> None:
    """join and whoami fail closed and leak no hub URL, id or hub= hint (#511)."""

    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "LOCALAPPDATA": str(tmp_path / "local")}
    _register_live_hub(tmp_path, "hub-a", "alpha", env, healthz)
    _register_live_hub(tmp_path, "hub-b", "beta", env, healthz)
    unbound = tmp_path / "unbound"
    unbound.mkdir()
    worker = WorkerHubClient(WorkerSettings.unjoined(cwd=unbound, environ=env))

    with pytest.raises(DiscoveryError) as joined:
        await worker.join("bob", "implementer")
    message = str(joined.value)
    assert "this robomate bridge has no hub" in message
    assert "report blocked" in message
    assert "hub=" not in message
    assert "http://" not in message
    assert "alpha" not in message and "beta" not in message
    assert "hub-a" not in message and "hub-b" not in message

    result = await worker.whoami()
    assert result["joined"] is False
    error = result["discovery_error"]
    assert "this robomate bridge has no hub" in error
    assert "report blocked" in error
    assert "http://" not in error
    assert "hub-a" not in error and "hub-b" not in error


async def test_hub_id_pin_reaches_the_hub_from_an_unrelated_checkout(
    tmp_path: Path,
    healthz: Callable[[str], str],
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
) -> None:
    """ROBOMATE_HUB_ID reaches the pinned hub even with no worktree binding (#511)."""

    _join_guides(settings)
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "LOCALAPPDATA": str(tmp_path / "local")}
    _register_live_hub(tmp_path, "hub-a", "alpha", env, healthz)
    url_b = _register_live_hub(tmp_path, "hub-b", "beta", env, healthz)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    pinned = env | {"ROBOMATE_HUB_ID": "hub-b"}
    worker = WorkerHubClient(
        WorkerSettings.unjoined(cwd=unrelated, environ=pinned), http_client=client
    )
    result = await worker.join("bob", "implementer")
    assert result["status"] == "registered"
    assert worker.settings.hub_url == url_b
    assert worker.settings.token == TOKEN


async def test_unbound_bridge_refuses_agent_chosen_hub_with_the_fail_closed_text(
    tmp_path: Path, healthz: Callable[[str], str]
) -> None:
    """join(hub=...) cannot pick a registered hub for an unbound bridge (#526)."""

    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "LOCALAPPDATA": str(tmp_path / "local")}
    _register_live_hub(tmp_path, "hub-a", "alpha", env, healthz)
    _register_live_hub(tmp_path, "hub-b", "beta", env, healthz)
    unbound = tmp_path / "unbound"
    unbound.mkdir()
    checkout_b = tmp_path / "beta" / "checkout"

    for selector in ("alpha", "hub-b", str(checkout_b)):
        worker = WorkerHubClient(WorkerSettings.unjoined(cwd=unbound, environ=env))
        with pytest.raises(DiscoveryError) as refused:
            await worker.join("bob", "implementer", hub=selector)
        message = str(refused.value)
        assert "this robomate bridge has no hub" in message
        assert "report blocked" in message
        assert "hub=" not in message
        assert "http://" not in message
        assert "alpha" not in message and "beta" not in message
        assert "hub-a" not in message and "hub-b" not in message
        assert str(checkout_b) not in message


@pytest.mark.parametrize("selector", ["beta", "hub-b"])
async def test_operator_opt_in_lets_an_unbound_bridge_join_the_named_hub(
    selector: str,
    tmp_path: Path,
    healthz: Callable[[str], str],
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
) -> None:
    """`robomate mcp --allow-hub-selection` keeps the operator's route (#526)."""

    _join_guides(settings)
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "LOCALAPPDATA": str(tmp_path / "local")}
    _register_live_hub(tmp_path, "hub-a", "alpha", env, healthz)
    url_b = _register_live_hub(tmp_path, "hub-b", "beta", env, healthz)
    unbound = tmp_path / "unbound"
    unbound.mkdir()
    worker = WorkerHubClient(
        WorkerSettings.unjoined(cwd=unbound, environ=env, allow_hub_selection=True),
        http_client=client,
    )
    result = await worker.join("bob", "implementer", hub=selector)
    assert result["status"] == "registered"
    assert worker.settings.hub_url == url_b


async def test_join_hub_override_is_refused_for_a_different_pinned_hub(
    tmp_path: Path, healthz: Callable[[str], str]
) -> None:
    """An agent's join(hub=...) cannot redirect a launcher-pinned bridge (#511)."""

    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "LOCALAPPDATA": str(tmp_path / "local")}
    _register_live_hub(tmp_path, "hub-a", "alpha", env, healthz)
    _register_live_hub(tmp_path, "hub-b", "beta", env, healthz)
    pinned = env | {"ROBOMATE_HUB_ID": "hub-b"}
    worker = WorkerHubClient(WorkerSettings.unjoined(environ=pinned, allow_hub_selection=True))
    with pytest.raises(DiscoveryError) as refused:
        await worker.join("bob", "implementer", hub="hub-a")
    assert "names a different hub" in str(refused.value)
    assert "report blocked" in str(refused.value)


async def test_join_hub_override_matching_the_pin_is_accepted(
    tmp_path: Path,
    healthz: Callable[[str], str],
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
) -> None:
    _join_guides(settings)
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "LOCALAPPDATA": str(tmp_path / "local")}
    _register_live_hub(tmp_path, "hub-a", "alpha", env, healthz)
    url_b = _register_live_hub(tmp_path, "hub-b", "beta", env, healthz)
    pinned = env | {"ROBOMATE_HUB_ID": "hub-b"}
    worker = WorkerHubClient(WorkerSettings.unjoined(environ=pinned), http_client=client)
    result = await worker.join("bob", "implementer", hub="hub-b")
    assert result["status"] == "registered"
    assert worker.settings.hub_url == url_b


# -- review r1-1: only the genuinely unbound case fails closed ------------------


def _assert_cause_surfaces(message: str, diagnostic: str) -> None:
    """A pinned/bound failure keeps its real cause and the stable phrase is absent."""

    assert diagnostic in message
    # #512's launcher matches this phrase to stop resuming; a restarting hub
    # must not be reported as an unbound bridge (review r1-1, #511).
    assert "this robomate bridge has no hub" not in message
    assert "report blocked" not in message


async def test_pinned_hub_down_surfaces_the_cause(tmp_path: Path) -> None:
    """A launcher-pinned hub that is down is diagnosed, not 'no hub' (r1-1)."""

    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "LOCALAPPDATA": str(tmp_path / "local")}
    _register_down_hub(tmp_path, "pin-id", "pinned", env)
    unbound = tmp_path / "unbound"
    unbound.mkdir()
    pinned = env | {"ROBOMATE_HUB_ID": "pin-id"}
    worker = WorkerHubClient(WorkerSettings.unjoined(cwd=unbound, environ=pinned))
    with pytest.raises(DiscoveryError) as joined:
        await worker.join("bob", "implementer")
    _assert_cause_surfaces(str(joined.value), "is not running")
    result = await worker.whoami()
    _assert_cause_surfaces(result["discovery_error"], "is not running")


async def test_bound_checkout_hub_down_surfaces_the_cause(tmp_path: Path) -> None:
    """A bound checkout whose hub is down keeps verify_local_hub's diagnostic (r1-1)."""

    checkout = _register_bound_down_hub(tmp_path, "bound-id", "bound")
    worker = WorkerHubClient(WorkerSettings.unjoined(cwd=checkout, environ={}))
    with pytest.raises(DiscoveryError) as joined:
        await worker.join("bob", "implementer")
    _assert_cause_surfaces(str(joined.value), "is not running")
    result = await worker.whoami()
    _assert_cause_surfaces(result["discovery_error"], "is not running")


async def test_unknown_pin_surfaces_the_cause(tmp_path: Path) -> None:
    """An unknown ROBOMATE_HUB_ID reports 'no registered hub', not 'no hub' (r1-1)."""

    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "LOCALAPPDATA": str(tmp_path / "local")}
    unbound = tmp_path / "unbound"
    unbound.mkdir()
    pinned = env | {"ROBOMATE_HUB_ID": "missing-id"}
    worker = WorkerHubClient(WorkerSettings.unjoined(cwd=unbound, environ=pinned))
    with pytest.raises(DiscoveryError) as joined:
        await worker.join("bob", "implementer")
    _assert_cause_surfaces(str(joined.value), "no registered hub has that name or hub_id")
    result = await worker.whoami()
    _assert_cause_surfaces(result["discovery_error"], "no registered hub has that name or hub_id")


async def test_restart_during_long_stream_errors_without_replaying_hold_and_bridge_recovers(
    worker_settings: WorkerSettings,
) -> None:
    class Interrupted(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b": held\n\n"
            raise httpx.ReadError("hub restarted")

    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=Interrupted()
            )
        return httpx.Response(200, json={"result": {"recovered": True}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url=BASE_URL
    ) as client:
        worker = WorkerHubClient(worker_settings, http_client=client)
        with pytest.raises(httpx.ReadError, match="check the session with whoami"):
            await worker._stream_rpc("message/stream", {}, 1800)
        assert len(calls) == 1
        assert calls[0].extensions["timeout"]["read"] == 1815
        assert await worker._stream_rpc("message/stream", {}, 1800) == {"recovered": True}


async def test_real_http_hub_restart_interrupts_long_holds_and_same_bridges_recover(
    settings: HubSettings,
    worker_settings: WorkerSettings,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uvicorn
    from agent_hub import create_app
    from agent_hub.signals import EVENT_KEY, context_key
    from agent_hub_common.waits import WaitAdvertisement
    from conftest import reserve_port_block
    from worker_mcp.orchestrator import OrchestratorBridge

    port = reserve_port_block(1)
    url = f"http://127.0.0.1:{port}"
    config = replace(
        settings,
        host="127.0.0.1",
        port=port,
        public_url=url,
        max_wait_s=1800,
        guides_dir=Path(__file__).resolve().parents[1] / "guides",
    )
    ad = WaitAdvertisement("headless", 1900)
    codex = AgentProfile(harness="codex", harness_source=ModelSource.ENV)
    worker_settings = replace(worker_settings, profile=codex, wait_advertisement=ad)

    servers = []
    running = []

    async def start() -> HubStore:
        app = create_app(config)
        frozen_clock.install(app.state.store)
        server = uvicorn.Server(
            uvicorn.Config(
                app, host=config.host, port=port, log_level="critical", timeout_graceful_shutdown=0
            )
        )
        servers.append(server)
        running.append(asyncio.create_task(server.serve()))
        await wait_until(lambda: server.started, "isolated HTTP hub starts")
        return cast(HubStore, app.state.store)

    try:
        store = await start()
        async with (
            WorkerHubClient(replace(worker_settings, hub_url=url)) as worker,
            httpx.AsyncClient(
                base_url=url, headers={"Authorization": f"Bearer {settings.token}"}
            ) as http,
        ):
            bridge = OrchestratorBridge(http_client=http)
            try:
                joined = await worker.join(worker.settings.agent_name, "worker")
                assert joined["wait_profile"]["max_hold_s"] == 1800
                alice = await bridge.register(codex, ad=ad)
                assert alice["wait_profile"]["max_hold_s"] == 1800
                while (event := store.lease_next_event()) is not None:
                    store.ack_event(event.delivery_id)
                worker_hold = asyncio.create_task(worker.await_assignment(timeout_s=1800))
                alice_hold = asyncio.create_task(bridge.call("wait_for_event", {"timeout_s": 1800}))
                await wait_until(
                    lambda: store.signals.waiting(context_key(str(worker.context_id))),
                    "worker HTTP hold",
                )
                await wait_until(lambda: store.signals.waiting(EVENT_KEY), "Alice HTTP hold")
                servers[0].should_exit = True
                await asyncio.wait_for(running[0], LIVENESS_S)
                for hold in (worker_hold, alice_hold):
                    await wait_until(hold.done, "restart returns a prompt transport error")
                    with pytest.raises(httpx.HTTPError):
                        await hold
                await start()
                durations = []

                async def capture_assignment(
                    self: HubStore, context: str, timeout_s: float, **kw: Any
                ) -> None:
                    durations.append(timeout_s)

                async def capture_inbox(
                    self: HubStore, timeout_s: float, ack: str | None = None
                ) -> None:
                    durations.append(timeout_s)

                monkeypatch.setattr(HubStore, "await_assignment", capture_assignment)
                monkeypatch.setattr(HubStore, "wait_for_event", capture_inbox)
                assert await worker.await_assignment(timeout_s=1800) == {"timeout": True}
                assert await bridge.call("wait_for_event", {"timeout_s": 1800}) == {"event": None}
                assert durations == [1800, 1800]
            finally:
                await bridge.close()
    finally:
        for server, task in zip(servers, running, strict=True):
            server.should_exit = True
            await asyncio.wait_for(task, LIVENESS_S)


@pytest.mark.hub_settings(max_wait_s=1800)
@pytest.mark.parametrize("reply_wait", [False, True])
async def test_superseded_held_stream_returns_protocol_error(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    reply_wait: bool,
) -> None:
    from agent_hub.signals import context_key, task_key
    from worker_mcp.client import WorkerProtocolError

    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    if reply_wait:
        task = hub_store.assign_task("bob", "implementer", "Build", "Build")
        await worker.await_assignment(timeout_s=0)
        pending = asyncio.create_task(
            worker.ask_orchestrator(task.id, "Which base?", timeout_s=1800)
        )
        key = task_key(task.id)
    else:
        pending = asyncio.create_task(worker.await_assignment(timeout_s=1800))
        key = context_key(str(worker.context_id))
    await wait_until(lambda: hub_store.signals.waiting(key), "old instance stream")
    hub_store.register_worker("bob", worker_instance_id="replacement", takeover=True)
    try:
        await wait_until(pending.done, "superseded stream rejected")
        with pytest.raises(
            WorkerProtocolError, match="stop using this session and ask the operator"
        ):
            await pending
    finally:
        pending.cancel()


async def test_closeout_report_client_limit_explains_how_to_shorten_it(
    worker_settings: WorkerSettings,
) -> None:
    from agent_hub_common import MAX_TYPED_RESULT_BYTES

    worker = WorkerHubClient(worker_settings)
    worker.context_id = "test-context"
    with pytest.raises(ValueError, match="shorten the summary and use forge links for evidence"):
        await worker.submit_closeout_report("test-run", {"summary": "x" * MAX_TYPED_RESULT_BYTES})


async def test_replaced_instance_cannot_claim_work_when_stream_body_starts_late(
    hub_store: HubStore,
    settings: HubSettings,
) -> None:
    from agent_hub.protocol import A2AProtocol
    from agent_hub.store import TaskRecord

    old = hub_store.register_worker("bob", worker_instance_id="old")
    protocol = A2AProtocol(store=hub_store, settings=settings)
    # StreamingResponse starts the body after sending its headers; takeover can
    # land between request authentication and that first generator iteration.
    stream = protocol._assignment_stream("request", old, 1800)
    replacement = hub_store.register_worker("bob", worker_instance_id="new", takeover=True)
    task = hub_store.assign_task("bob", "implementer", "Build", "Build")
    chunks = [chunk async for chunk in stream]
    body = json.loads(chunks[0].decode().removeprefix("data: ").strip())
    assert "superseded" in body["error"]["message"]
    unchanged = hub_store.get_task(task.id)
    assert unchanged is not None and unchanged.state is TaskState.SUBMITTED
    claimed = await hub_store.await_assignment(replacement.context_id, 0)
    assert isinstance(claimed, TaskRecord) and claimed.id == task.id


async def test_assignment_metadata_contract(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Classify hub metadata and carry every worker field through the real path."""
    from agent_hub import protocol
    from agent_hub.database import database
    from agent_hub_common.constants import (
        INTERNAL_ASSIGNMENT_KEYS,
        WORKER_ASSIGNMENT_FIELDS,
        MetaKeys,
    )

    classified = set(WORKER_ASSIGNMENT_FIELDS) | INTERNAL_ASSIGNMENT_KEYS
    assert not set(WORKER_ASSIGNMENT_FIELDS) & INTERNAL_ASSIGNMENT_KEYS

    def check_classified(metadata: dict[str, Any]) -> None:
        assert {key for key in metadata if key.startswith("hub.")} <= classified

    rendered: list[Any] = []
    original = protocol._task_object

    def capture(*args: Any, **kwargs: Any) -> Any:
        task_object = original(*args, **kwargs)
        rendered.append(task_object)
        return task_object

    monkeypatch.setattr(protocol, "_task_object", capture)
    worker = WorkerHubClient(worker_settings, http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    workflow_id = hub_store.get_state()["workflow"]["id"]
    head = "a" * 40
    branch = "robomate/testhub/bob/99"
    context = {"obligations": ["example"]}
    with database(hub_store.path) as connection:
        statement, _ = hub_store._store_statement(connection, "Work", "test", "2026-01-01")
        connection.execute(
            "UPDATE workflow SET statement_sha256 = ?, branch = ? WHERE id = ?",
            (statement, branch, workflow_id),
        )
    closeout = hub_store.assign_task("bob", "closeout", "Close out", "Finish")
    with database(hub_store.path) as connection:
        row = connection.execute(
            "SELECT parts_json FROM message WHERE task_id = ? AND direction = 'from_alice'",
            (closeout.id,),
        ).fetchone()
        closeout_metadata = json.loads(row["parts_json"])[0]["metadata"]
        check_classified(closeout_metadata)
        assert closeout_metadata[MetaKeys.CLOSEOUT_CONTEXT] == closeout.closeout_context
    closeout_assignment = await worker.await_assignment(timeout_s=LIVENESS_S)
    assert closeout_assignment["closeout_context"] == closeout.closeout_context
    hub_store.cancel_task(closeout.id)

    task = hub_store.assign_task("bob", "reviewer", "Review", "Read it", pr_head_sha=head)
    with database(hub_store.path) as connection:
        row = connection.execute(
            "SELECT parts_json FROM message WHERE task_id = ? AND direction = 'from_alice'",
            (task.id,),
        ).fetchone()
        stored_metadata = json.loads(row["parts_json"])[0]["metadata"]
        check_classified(stored_metadata)
        connection.execute(
            "UPDATE task SET closeout_context_json = ?, start_from = ? WHERE id = ?",
            (json.dumps(context), "proto/wip", task.id),
        )

    await worker.await_assignment(timeout_s=LIVENESS_S)
    assignment = await worker.await_assignment(timeout_s=LIVENESS_S)
    obj = rendered[-1]
    metadata = obj.metadata
    assert metadata is not None
    check_classified(metadata)
    assert obj.status.message is not None
    check_classified(obj.status.message.metadata or {})
    expected = {
        MetaKeys.ROLE: "reviewer",
        MetaKeys.TITLE: "Review",
        MetaKeys.PR_HEAD_SHA: head,
        MetaKeys.RUN_ID: task.run_id,
        MetaKeys.STATEMENT_SHA256: statement,
        MetaKeys.BRANCH: branch,
        MetaKeys.START_FROM: "proto/wip",
        MetaKeys.ALREADY_HELD: True,
        MetaKeys.CLOSEOUT_CONTEXT: context,
    }
    assert set(expected) == set(WORKER_ASSIGNMENT_FIELDS)
    for key, value in expected.items():
        assert metadata[key] == value
        assert assignment[WORKER_ASSIGNMENT_FIELDS[key]] == value
    assert assignment["task_id"] == task.id
    assert assignment["instructions"] == "Read it"


@pytest.mark.hub_settings(default_wait_s=1000, max_wait_s=1800)
async def test_worker_takeover_and_heartbeat_restore_only_the_current_instance(
    client: httpx.AsyncClient,
    settings: HubSettings,
    worker_settings: WorkerSettings,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_hub import create_app
    from agent_hub_common.waits import WaitAdvertisement
    from conftest import message, rpc, sse_results

    settings.guides_dir.mkdir(parents=True, exist_ok=True)
    (settings.guides_dir / "worker.md").write_text("# Worker Guide\n", encoding="utf-8")
    (settings.guides_dir / "forge").mkdir(parents=True, exist_ok=True)
    (settings.guides_dir / "forge" / "github.md").write_text("# Appendix\n", encoding="utf-8")

    durations = []

    async def capture(self: HubStore, context: str, timeout_s: float, **kw: Any) -> None:
        durations.append(timeout_s)

    monkeypatch.setattr(HubStore, "await_assignment", capture)
    codex = AgentProfile(harness="codex", harness_source=ModelSource.INSTALL)
    old_settings = replace(
        worker_settings, profile=codex, wait_advertisement=WaitAdvertisement("headless", 1900)
    )
    new_settings = replace(old_settings, wait_advertisement=WaitAdvertisement("interactive", 515))
    old = WorkerHubClient(old_settings, http_client=client)
    current = WorkerHubClient(new_settings, http_client=client)
    assert (await old.join("bob", "implementer"))["wait_profile"]["max_hold_s"] == 1800
    joined = await current.join("bob", "implementer", takeover=True)
    assert joined["wait_profile"]["mode"] == "interactive"
    assert joined["wait_profile"]["max_hold_s"] == 500
    assert await current.await_assignment(timeout_s=1800) == {"timeout": True}

    restarted = create_app(settings)
    frozen_clock.install(restarted.state.store)
    async with (
        restarted.router.lifespan_context(restarted),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=restarted),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
    ):
        old_bridge = WorkerHubClient(old_settings, http_client=http)
        old_bridge.context_id = old.context_id
        old_bridge.worker_instance_id = old.worker_instance_id
        same_bridge = WorkerHubClient(new_settings, http_client=http)
        same_bridge.context_id = current.context_id
        same_bridge.worker_instance_id = current.worker_instance_id
        assert not await old_bridge.heartbeat()
        with pytest.raises(WorkerProtocolError, match="superseded"):
            await old_bridge.await_assignment(timeout_s=1800)

        async def next_without_advertisement() -> None:
            response = await http.post(
                "/a2a",
                json=rpc(
                    "message/stream",
                    message(
                        "NEXT",
                        context_id=same_bridge.context_id,
                        metadata={MetaKeys.WORKER_INSTANCE_ID: same_bridge.worker_instance_id},
                    ),
                ),
            )
            assert sse_results(response)[0]["metadata"][MetaKeys.TIMEOUT] is True

        await next_without_advertisement()
        assert await same_bridge.heartbeat()
        await next_without_advertisement()
        assert durations == [500, 100, 500]


@pytest.mark.parametrize("commit", ["b" * 40, None])
async def test_bridge_compatibility_installed_revision(
    commit: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    from agent_hub import store
    from agent_hub_common import compatibility
    from worker_mcp import install_probe

    class Installed:
        def read_text(self, name: str) -> str:
            assert name == "direct_url.json"
            return json.dumps({"vcs_info": {"commit_id": commit}} if commit else {})

        def locate_file(self, name: str) -> Path:
            return tmp_path / name

    monkeypatch.setattr(compatibility, "distribution", lambda _: Installed())
    monkeypatch.setattr(install_probe, "distribution", lambda _: Installed())
    monkeypatch.setattr(
        install_probe, "__file__", str(tmp_path / "worker_mcp" / "install_probe.py")
    )
    monkeypatch.setattr("agent_hub.protocol._robomate_revision", lambda: "a" * 40)
    worker = WorkerHubClient(worker_settings, http_client=client)
    joined = await worker.join("bob", "implementer")
    result = joined["bridge_compatibility"]
    assert result["status"] == "compatible"
    assert ("bridge revision mismatch" in (result["warning"] or "")) is (commit is not None)
    event = hub_store.next_event()
    assert event is not None and event.payload["bridge_compatibility"] == result
    assert hub_store.get_state()["agents"][0]["bridge_compatibility"] == result
    monkeypatch.setattr(store, "__file__", str(tmp_path / "installed" / "agent_hub" / "store.py"))
    monkeypatch.setattr(store, "_GIT_REVISION", None)
    monkeypatch.setattr(store, "_GIT_REVISION_PATH", None)
    monkeypatch.setattr(store, "_GIT_REVISION_DIRTY", None)
    assert store._robomate_revision() == (commit or "unknown")


async def test_bridge_compatibility_source_checkout_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
) -> None:
    """#867: a bridge running from a source checkout joins with its HEAD revision.

    Only the checkout's git calls are stubbed: `source_identity()` still finds
    the checkout from the package layout, and `source_revision()` still reads
    HEAD there, so the reported revision reaches the join.
    """

    from worker_mcp import install_probe

    checkout = tmp_path / "checkout"
    package = checkout / "packages" / "worker_mcp" / "src" / "worker_mcp"
    package.mkdir(parents=True)
    probe = package / "install_probe.py"
    probe.touch()
    (checkout / "uv.lock").touch()
    (checkout / "pyproject.toml").touch()
    (checkout / ".git").mkdir()
    real_run = subprocess.run

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv == ["git", "rev-parse", "HEAD"]:
            assert kwargs["cwd"] == checkout
            return subprocess.CompletedProcess(argv, 0, stdout="b" * 40 + "\n")
        if argv[:3] == ["git", "-C", str(checkout)]:
            return subprocess.CompletedProcess(argv, 0, stdout="")
        return cast(subprocess.CompletedProcess[str], real_run(argv, **kwargs))

    monkeypatch.setattr("agent_hub_common.compatibility.subprocess.run", run)
    monkeypatch.setattr(install_probe, "__file__", str(probe))
    monkeypatch.setattr("agent_hub.protocol._robomate_revision", lambda: "a" * 40)
    worker = WorkerHubClient(worker_settings, http_client=client)
    joined = await worker.join("bob", "implementer")
    result = joined["bridge_compatibility"]
    assert result["status"] == "compatible"
    assert "bridge revision mismatch" in (result["warning"] or "")
    event = hub_store.next_event()
    assert event is not None and event.payload["bridge_compatibility"] == result
    assert hub_store.get_state()["agents"][0]["bridge_compatibility"] == result


def test_bridge_compatibility_checkout_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_hub_common import compatibility

    (tmp_path / ".git").mkdir()
    (tmp_path / "pyproject.toml").touch()

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs["stdin"] is subprocess.DEVNULL
        return subprocess.CompletedProcess(argv, 0, stdout="a" * 40 + "\n")

    monkeypatch.setattr("agent_hub_common.compatibility.subprocess.run", run)
    assert compatibility.source_revision(tmp_path) == "a" * 40


# -- #949: submit_result checks the workspace SHAs and pushed state ------

_BRANCH = "robomate/testhub/bob/949"


def _git_run(cwd: Path, *args: str) -> str:
    return (
        subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
        )
        .stdout.decode("utf-8")
        .strip()
    )


def _git_commit(cwd: Path, message: str) -> str:
    _git_run(
        cwd,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-q",
        "-m",
        message,
    )
    return _git_run(cwd, "rev-parse", "HEAD")


def _pushed_repo(tmp_path: Path, branch: str) -> tuple[Path, str]:
    """A workspace whose current branch is pushed to its bare origin."""

    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-q", str(origin)],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _git_run(workspace, "init", "-q", "-b", "main")
    _git_run(workspace, "remote", "add", "origin", str(origin))
    (workspace / "README.md").write_text("base\n", encoding="utf-8")
    _git_run(workspace, "add", "README.md")
    _git_commit(workspace, "base")
    _git_run(workspace, "push", "-q", "origin", "main")
    _git_run(workspace, "checkout", "-q", "-b", branch)
    (workspace / "work.txt").write_text("work\n", encoding="utf-8")
    _git_run(workspace, "add", "work.txt")
    head = _git_commit(workspace, "work")
    _git_run(workspace, "push", "-q", "origin", branch)
    return workspace, head


def _configure_testhub_branch(hub_store: HubStore) -> None:
    from agent_hub.database import database

    hub_store.hub_name = "testhub"
    workflow_id = hub_store.get_state()["workflow"]["id"]
    with database(hub_store.path) as connection:
        connection.execute(
            "UPDATE workflow SET goal = ? WHERE id = ?",
            ("Address issue `o/r#949`, merge it.", workflow_id),
        )


async def _branch_assigned_task(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    tmp_path: Path,
) -> tuple[WorkerHubClient, Any, Path, str]:
    workspace, head = _pushed_repo(tmp_path, _BRANCH)
    _configure_testhub_branch(hub_store)
    worker = WorkerHubClient(replace(worker_settings, cwd=workspace), http_client=client)
    await worker.join(worker.settings.agent_name, "worker")
    task = hub_store.assign_task("bob", "implementer", "Fix #949", "Implement it")
    assert task.branch == _BRANCH
    assignment = await worker.await_assignment(timeout_s=LIVENESS_S)
    assert assignment["task_id"] == task.id
    assert assignment["branch"] == _BRANCH
    return worker, task, workspace, head


def _completed_result(head_sha: str, *, commits: list[str] | None = None) -> ImplementerResult:
    return ImplementerResult(
        outcome=ImplementerOutcome.COMPLETED,
        summary="Done",
        pr_url="https://github.com/RoboNater/robomate/pull/949",
        head_sha=head_sha,
        commits=commits or [],
    )


async def test_submit_result_refuses_unknown_head_sha(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    tmp_path: Path,
) -> None:
    worker, task, _workspace, _head = await _branch_assigned_task(
        client, worker_settings, hub_store, tmp_path
    )
    unknown = "f" * 40

    with pytest.raises(ValueError) as exc_info:
        await worker.submit_result(task.id, _completed_result(unknown))

    message = str(exc_info.value)
    assert "head_sha" in message
    assert unknown in message
    assert "not a commit" in message
    stored = hub_store.get_task(task.id)
    assert stored is not None and stored.state is TaskState.WORKING


async def test_submit_result_refuses_unknown_and_non_ancestor_commits(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    tmp_path: Path,
) -> None:
    worker, task, workspace, head = await _branch_assigned_task(
        client, worker_settings, hub_store, tmp_path
    )
    unknown = "e" * 40

    with pytest.raises(ValueError) as unknown_exc:
        await worker.submit_result(task.id, _completed_result(head, commits=[unknown]))
    unknown_message = str(unknown_exc.value)
    assert "commits[0]" in unknown_message
    assert unknown in unknown_message
    assert "not a commit" in unknown_message

    _git_run(workspace, "checkout", "-q", "main")
    (workspace / "side.txt").write_text("side\n", encoding="utf-8")
    _git_run(workspace, "add", "side.txt")
    side = _git_commit(workspace, "side")
    _git_run(workspace, "checkout", "-q", _BRANCH)

    with pytest.raises(ValueError) as ancestor_exc:
        await worker.submit_result(task.id, _completed_result(head, commits=[side]))
    ancestor_message = str(ancestor_exc.value)
    assert "commits[0]" in ancestor_message
    assert side in ancestor_message
    assert "not an ancestor of head_sha" in ancestor_message


async def test_submit_result_refuses_head_sha_not_at_head(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    tmp_path: Path,
) -> None:
    worker, task, workspace, head = await _branch_assigned_task(
        client, worker_settings, hub_store, tmp_path
    )
    (workspace / "work.txt").write_text("next\n", encoding="utf-8")
    _git_run(workspace, "add", "work.txt")
    actual_head = _git_commit(workspace, "next")

    with pytest.raises(ValueError) as exc_info:
        await worker.submit_result(task.id, _completed_result(head))

    message = str(exc_info.value)
    assert "head_sha" in message
    assert head in message
    assert actual_head in message
    assert "git rev-parse HEAD" in message


async def test_submit_result_refuses_unpushed_head_naming_branch(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    tmp_path: Path,
) -> None:
    worker, task, workspace, _head = await _branch_assigned_task(
        client, worker_settings, hub_store, tmp_path
    )
    (workspace / "work.txt").write_text("unpushed\n", encoding="utf-8")
    _git_run(workspace, "add", "work.txt")
    unpushed = _git_commit(workspace, "unpushed")

    with pytest.raises(ValueError) as exc_info:
        await worker.submit_result(task.id, _completed_result(unpushed))
    message = str(exc_info.value)
    assert "head_sha" in message
    assert _BRANCH in message
    assert "not the pushed head" in message
    assert f"git push origin {_BRANCH}" in message

    _git_run(workspace, "push", "-q", "origin", _BRANCH)
    res = await worker.submit_result(task.id, _completed_result(unpushed))
    assert res["status"] == "completed"
    stored = hub_store.get_task(task.id)
    assert stored is not None
    assert stored.result is not None
    assert stored.result["head_sha"] == unpushed


async def test_submit_result_checks_explicit_workspace_clone(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    tmp_path: Path,
) -> None:
    """r1-1: explicit HUB_WORKSPACE clone wins over a bridge cwd outside Git."""

    from agent_hub_common.workspace import create_clone

    source = tmp_path / "source"
    source.mkdir()
    _git_run(source, "init", "-q", "-b", "main")
    (source / "README.md").write_text("base\n", encoding="utf-8")
    _git_run(source, "add", "README.md")
    _git_commit(source, "base")
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(source), str(origin)],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    clone = tmp_path / "bob-clone"
    create_clone(clone, str(origin), "bob")
    _git_run(clone, "checkout", "-q", "-b", _BRANCH)
    (clone / "work.txt").write_text("work\n", encoding="utf-8")
    _git_run(clone, "add", "work.txt")
    head = _git_commit(clone, "work")
    _git_run(clone, "push", "-q", "origin", _BRANCH)

    _configure_testhub_branch(hub_store)
    outside = tmp_path / "outside"
    outside.mkdir()
    configured = replace(
        worker_settings,
        cwd=outside,
        environ={"HUB_WORKSPACE": str(clone)},
    )
    worker = WorkerHubClient(configured, http_client=client)
    joined = await worker.join("bob", "implementer")
    assert Path(joined["workspace_path"]).resolve() == clone.resolve()
    assert worker.workspace_path is not None
    assert worker.workspace_path.resolve() == clone.resolve()
    task = hub_store.assign_task("bob", "implementer", "Fix #949", "Implement it")
    assignment = await worker.await_assignment(timeout_s=LIVENESS_S)
    assert assignment["task_id"] == task.id
    assert assignment["branch"] == _BRANCH

    (clone / "work.txt").write_text("dirty tracked\n", encoding="utf-8")
    with pytest.raises(ValueError) as exc_info:
        await worker.submit_result(task.id, _completed_result(head))
    message = str(exc_info.value)
    assert "git status --porcelain --untracked-files=no" in message
    assert "uncommitted changes" in message

    (clone / "work.txt").write_text("work\n", encoding="utf-8")
    res = await worker.submit_result(task.id, _completed_result(head))
    assert res["status"] == "completed"


@pytest.mark.parametrize("failure", ["timeout", "nonzero"])
async def test_submit_result_refuses_failed_workspace_inspection(
    failure: str,
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """r1-2: a timeout or failed git probe is refused, not mistaken for non-Git."""

    worker, task, workspace, head = await _branch_assigned_task(
        client, worker_settings, hub_store, tmp_path
    )
    (workspace / "work.txt").write_text("dirty tracked\n", encoding="utf-8")
    real_run = subprocess.run

    def failing_run(args: Any, *rest: Any, **kwargs: Any) -> Any:
        if (
            isinstance(args, list)
            and len(args) >= 3
            and args[:2] == ["git", "-C"]
            and "--is-inside-work-tree" in args
        ):
            if failure == "timeout":
                raise subprocess.TimeoutExpired(args, 10)
            return subprocess.CompletedProcess(
                args,
                128,
                stdout=b"",
                stderr=b"fatal: detected dubious ownership in repository\n",
            )
        return real_run(args, *rest, **kwargs)

    monkeypatch.setattr("worker_mcp.client.subprocess.run", failing_run)

    with pytest.raises(ValueError) as exc_info:
        await worker.submit_result(task.id, _completed_result(head))
    message = str(exc_info.value)
    assert "could not inspect the workspace" in message
    assert "check the repository and retry" in message
    stored = hub_store.get_task(task.id)
    assert stored is not None and stored.state == TaskState.WORKING


async def test_submit_result_refuses_damaged_checkout_metadata(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    tmp_path: Path,
) -> None:
    """r1-2: real Git reports 'not a git repository' for a broken .git/HEAD."""

    worker, task, workspace, head = await _branch_assigned_task(
        client, worker_settings, hub_store, tmp_path
    )
    (workspace / "work.txt").write_text("dirty tracked\n", encoding="utf-8")
    head_file = workspace / ".git" / "HEAD"
    moved_head = workspace / ".git" / "HEAD.moved"
    head_file.rename(moved_head)
    try:
        with pytest.raises(ValueError) as exc_info:
            await worker.submit_result(task.id, _completed_result(head))
    finally:
        moved_head.rename(head_file)
    message = str(exc_info.value)
    assert "could not inspect the workspace" in message
    assert "Git metadata is present" in message
    assert "check the repository and retry" in message
    stored = hub_store.get_task(task.id)
    assert stored is not None and stored.state == TaskState.WORKING

    (workspace / "work.txt").write_text("work\n", encoding="utf-8")
    res = await worker.submit_result(task.id, _completed_result(head))
    assert res["status"] == "completed"


async def test_submit_result_refuses_dirty_tracked_tree_and_ignores_untracked(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    tmp_path: Path,
) -> None:
    worker, task, workspace, head = await _branch_assigned_task(
        client, worker_settings, hub_store, tmp_path
    )
    (workspace / "work.txt").write_text("dirty tracked\n", encoding="utf-8")

    with pytest.raises(ValueError) as exc_info:
        await worker.submit_result(task.id, _completed_result(head))
    message = str(exc_info.value)
    assert "git status --porcelain --untracked-files=no" in message
    assert "uncommitted changes" in message

    (workspace / "work.txt").write_text("work\n", encoding="utf-8")
    (workspace / "untracked.txt").write_text("not tracked\n", encoding="utf-8")
    res = await worker.submit_result(task.id, _completed_result(head))
    assert res["status"] == "completed"


async def test_submit_result_skips_workspace_checks_without_shas_or_completion(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    tmp_path: Path,
) -> None:
    worker, task, workspace, _head = await _branch_assigned_task(
        client, worker_settings, hub_store, tmp_path
    )
    with pytest.raises(WorkerProtocolError) as exc_info:
        await worker.submit_result(
            task.id,
            {
                "outcome": "completed",
                "summary": "Done",
                "pr_url": "https://github.com/RoboNater/robomate/pull/949",
            },
        )
    assert "head_sha" in exc_info.value.message
    assert "not a commit" not in exc_info.value.message

    (workspace / "work.txt").write_text("dirty\n", encoding="utf-8")
    res = await worker.submit_result(
        task.id,
        ImplementerResult(
            outcome=ImplementerOutcome.BLOCKED,
            summary="Blocked",
            blocker="waiting",
            head_sha="f" * 40,
            commits=["e" * 40],
        ),
    )
    assert res["status"] == "failed"


async def test_submit_result_accepts_pushed_head_and_commit_history(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    tmp_path: Path,
) -> None:
    worker, task, workspace, _head = await _branch_assigned_task(
        client, worker_settings, hub_store, tmp_path
    )
    head = _git_run(workspace, "rev-parse", "HEAD")
    parent = _git_run(workspace, "rev-parse", "HEAD^")

    res = await worker.submit_result(
        task.id,
        {
            "outcome": "completed",
            "summary": "Done",
            "pr_url": "https://github.com/RoboNater/robomate/pull/949",
            "head_sha": head,
            "commits": [parent, head],
        },
    )

    assert res["status"] == "completed"
    stored = hub_store.get_task(task.id)
    assert stored is not None and stored.state == TaskState.COMPLETED
    assert stored.result is not None
    assert stored.result["head_sha"] == head
    assert stored.result["commits"] == [parent, head]


async def test_legacy_string_result_leaves_head_sha_unset(
    worker_settings: WorkerSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = WorkerHubClient(worker_settings)
    worker.context_id = "context"
    sent: list[dict[str, Any]] = []

    async def fake_post_rpc(method: str, params: dict[str, Any], *, path: str = "/a2a") -> Any:
        sent.append(params)
        return {}

    monkeypatch.setattr(worker, "_post_rpc", fake_post_rpc)
    res = await worker.submit_result(
        "task-1",
        "completed",
        "Done",
        artifacts=[{"url": "https://github.com/RoboNater/robomate/pull/949"}],
    )

    assert res["status"] == "completed"
    result = sent[0]["message"]["metadata"][MetaKeys.RESULT]
    assert result["pr_url"] == "https://github.com/RoboNater/robomate/pull/949"
    assert "head_sha" not in result


async def test_takeover_recovers_branch_for_submit_result_checks(
    client: httpx.AsyncClient,
    worker_settings: WorkerSettings,
    hub_store: HubStore,
    tmp_path: Path,
) -> None:
    from agent_hub.database import database

    workspace, _head = _pushed_repo(tmp_path, _BRANCH)
    hub_store.hub_name = "testhub"
    workflow_id = hub_store.get_state()["workflow"]["id"]
    with database(hub_store.path) as connection:
        connection.execute(
            "UPDATE workflow SET goal = ? WHERE id = ?",
            ("Address issue `o/r#949`, merge it.", workflow_id),
        )
    configured = replace(worker_settings, cwd=workspace)
    first = WorkerHubClient(configured, http_client=client)
    await first.join("bob", "implementer")
    task = hub_store.assign_task("bob", "implementer", "Fix #949", "Implement it")
    assignment = await first.await_assignment(timeout_s=LIVENESS_S)
    assert assignment["task_id"] == task.id
    assert assignment["branch"] == _BRANCH
    (workspace / "work.txt").write_text("unpushed\n", encoding="utf-8")
    _git_run(workspace, "add", "work.txt")
    unpushed = _git_commit(workspace, "unpushed")

    replacement = WorkerHubClient(configured, http_client=client)
    joined = await replacement.join("bob", "implementer", takeover=True)
    reattached = joined["reattached_task"]
    assert reattached is not None
    assert reattached["task_id"] == task.id
    assert reattached["branch"] == _BRANCH

    with pytest.raises(ValueError) as exc_info:
        await replacement.submit_result(task.id, _completed_result(unpushed))
    message = str(exc_info.value)
    assert "head_sha" in message
    assert _BRANCH in message
    assert "not the pushed head" in message

    _git_run(workspace, "push", "-q", "origin", _BRANCH)
    res = await replacement.submit_result(task.id, _completed_result(unpushed))
    assert res["status"] == "completed"


# -- #809: operator-issued single-use join grants & workspace adoption ---------


async def test_join_grant_short_and_secure_bind_unbound_bridge_without_reading_bearer(
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
    tmp_path: Path,
) -> None:
    """An unbound bridge without --allow-hub-selection joins with short or secure grant."""

    from agent_hub.database import database
    from agent_hub_common.grants import format_secure_grant

    _join_guides(settings)
    unbound = tmp_path / "unbound"
    unbound.mkdir()
    # Short 6-char alphanumeric code.
    short = hub_store.create_join_grant("bob", "implementer", secure=False, ttl_s=300)
    assert len(short["secret"]) <= 6 and short["secret"].isalnum()

    bob = WorkerHubClient(WorkerSettings.unjoined(cwd=unbound, environ={}), http_client=client)
    joined = await bob.join("bob", "implementer", join_grant=short["secret"])
    assert joined["status"] == "registered"
    assert joined["join_route"] == "grant"
    assert bob.settings.token != TOKEN
    assert bob.settings.token_file is None

    who = await bob.whoami()
    assert who["joined"] is True
    assert who["join_route"] == "grant"
    assert who["token_file"] is None

    # Agent profile and run manifest record join_route='grant' and redacted grant audit.
    state = hub_store.get_state()
    bob_row = next(a for a in state["agents"] if a["name"] == "bob")
    assert bob_row["join_route"] == "grant"
    task = hub_store.assign_task("bob", "implementer", "Work", "Do work")
    wf_row_id = state["workflow"]["id"]
    with database(hub_store.path) as conn:
        wf_row = conn.execute("SELECT * FROM workflow WHERE id = ?", (wf_row_id,)).fetchone()
    manifest = json.loads(hub_store._write_manifest(wf_row).read_text(encoding="utf-8"))
    assert manifest["agents"][0]["join_route"] == "grant"
    assert any(
        g["id"] == short["grant_id"] and g["redeemed_at"] is not None
        for g in manifest["join_grants"]
    )
    assert short["secret"] not in json.dumps(manifest)
    assert bob.settings.token not in json.dumps(manifest)
    assert task.id

    # Secure UUID-style self-locating grant.
    secure = hub_store.create_join_grant("charlie", "reviewer", secure=True, ttl_s=300)
    hub_id = (await client.get("/healthz")).json()["hub_id"]
    secure_token = format_secure_grant(hub_id, secure["secret"])
    assert secure_token.startswith(f"rbm-join:{hub_id}:")

    charlie = WorkerHubClient(WorkerSettings.unjoined(cwd=unbound, environ={}), http_client=client)
    joined_c = await charlie.join("charlie", "reviewer", join_grant=secure_token)
    assert joined_c["status"] == "registered"
    assert joined_c["join_route"] == "grant"
    assert charlie.settings.token != TOKEN
    assert charlie.settings.token_file is None


async def test_join_grant_ttl_expiry_uses_frozen_clock(
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
    frozen_clock: FrozenClock,
    tmp_path: Path,
) -> None:
    """Grant TTL expiry is governed by the hub clock (frozen_clock.advance)."""

    _join_guides(settings)
    unbound = tmp_path / "unbound"
    unbound.mkdir()
    created = hub_store.create_join_grant("bob", "implementer", ttl_s=120)

    # Just before expiry: still active in list_join_grants.
    frozen_clock.advance(119)
    assert any(g["grant_id"] == created["grant_id"] for g in hub_store.list_join_grants())

    # Past TTL: expired and refused with actionable text naming no other hub.
    frozen_clock.advance(2)
    assert not any(g["grant_id"] == created["grant_id"] for g in hub_store.list_join_grants())

    bob = WorkerHubClient(WorkerSettings.unjoined(cwd=unbound, environ={}), http_client=client)
    with pytest.raises(DiscoveryError) as refused:
        await bob.join("bob", "implementer", join_grant=created["secret"])
    msg = str(refused.value).lower()
    assert "expired" in msg
    assert "robomate grant" in msg
    assert "http://" not in msg


async def test_join_grant_single_use_and_concurrent_double_redemption(
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
    tmp_path: Path,
) -> None:
    """Concurrent double redemption lets strictly one caller succeed; reuse is refused."""

    import concurrent.futures

    _join_guides(settings)
    # 1. Concurrent thread-level double redemption directly against SQLite BEGIN IMMEDIATE.
    race_grant = hub_store.create_join_grant("bob", "implementer", ttl_s=300)

    def attempt() -> str:
        try:
            res = hub_store.redeem_join_grant(race_grant["secret"], "bob", "implementer")
            return f"ok:{res['session_token']}"
        except Exception as exc:
            return f"err:{exc}"

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(lambda _: attempt(), range(6)))
    successes = [o for o in outcomes if o.startswith("ok:")]
    failures = [o for o in outcomes if o.startswith("err:")]
    assert len(successes) == 1, outcomes
    assert len(failures) == 5, outcomes
    assert all("already been redeemed" in f for f in failures)

    # 2. Concurrent async HTTP redemptions via /join-grants/redeem.
    http_grant = hub_store.create_join_grant("charlie", "reviewer", ttl_s=300)
    responses = await asyncio.gather(
        *(
            client.post(
                "/join-grants/redeem",
                json={"grant": http_grant["secret"], "name": "charlie", "role": "reviewer"},
                headers={"Authorization": ""},
            )
            for _ in range(5)
        )
    )
    codes = sorted(r.status_code for r in responses)
    assert codes == [200, 403, 403, 403, 403]
    assert all(r.json()["error"] == "grant_reused" for r in responses if r.status_code == 403)

    # 3. Sequential reuse via WorkerHubClient is refused.
    unbound = tmp_path / "unbound"
    unbound.mkdir()
    reuse = WorkerHubClient(WorkerSettings.unjoined(cwd=unbound, environ={}), http_client=client)
    with pytest.raises(DiscoveryError, match="already been redeemed"):
        await reuse.join("charlie", "reviewer", join_grant=http_grant["secret"])


async def test_join_grant_refusals_revoked_scope_hub_and_pinned_bridge(
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
    healthz: Callable[[str], str],
    tmp_path: Path,
) -> None:
    """Every refusal case returns actionable text revealing no other hubs."""

    from agent_hub_common.grants import format_secure_grant

    _join_guides(settings)
    unbound = tmp_path / "unbound"
    unbound.mkdir()

    # 1. Revoked grant refused.
    rev = hub_store.create_join_grant("bob", "implementer", ttl_s=300)
    hub_store.revoke_join_grant(rev["grant_id"])
    w = WorkerHubClient(WorkerSettings.unjoined(cwd=unbound, environ={}), http_client=client)
    with pytest.raises(DiscoveryError) as exc:
        await w.join("bob", "implementer", join_grant=rev["secret"])
    assert "revoked" in str(exc.value).lower()

    # 2. Mismatched name and mismatched role refused (without consuming the grant).
    scoped = hub_store.create_join_grant("bob", "implementer", ttl_s=300)
    w_bad_name = WorkerHubClient(
        WorkerSettings.unjoined(cwd=unbound, environ={}), http_client=client
    )
    with pytest.raises(DiscoveryError) as exc_name:
        await w_bad_name.join("charlie", "implementer", join_grant=scoped["secret"])
    assert "agent name" in str(exc_name.value).lower()

    w_bad_role = WorkerHubClient(
        WorkerSettings.unjoined(cwd=unbound, environ={}), http_client=client
    )
    with pytest.raises(DiscoveryError) as exc_role:
        await w_bad_role.join("bob", "reviewer", join_grant=scoped["secret"])
    assert "standing role" in str(exc_role.value).lower()

    # 3. Grant naming a different hub_id is refused.
    scoped_secure = hub_store.create_join_grant("bob", "implementer", secure=True, ttl_s=300)
    wrong_hub = format_secure_grant("other-hub-id", scoped_secure["secret"])
    w_wrong_hub = WorkerHubClient(
        WorkerSettings.unjoined(cwd=unbound, environ={}), http_client=client
    )
    with pytest.raises(DiscoveryError) as exc_hub:
        await w_wrong_hub.join("bob", "implementer", join_grant=wrong_hub)
    assert "different hub" in str(exc_hub.value).lower()
    assert "other-hub-id" not in str(exc_hub.value)

    # 4. Bridge pinned to hub-a refuses a grant for hub-b without revealing hub-a or hub-b.
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "LOCALAPPDATA": str(tmp_path / "local")}
    _register_live_hub(tmp_path, "hub-a", "alpha", env, healthz)
    _register_live_hub(tmp_path, "hub-b", "beta", env, healthz)
    pinned_env = env | {"ROBOMATE_HUB_ID": "hub-a"}
    w_pinned = WorkerHubClient(WorkerSettings.unjoined(cwd=unbound, environ=pinned_env))
    other_secure = format_secure_grant("hub-b", "11111111-2222-4333-8444-555555555555")
    with pytest.raises(DiscoveryError) as exc_pinned:
        await w_pinned.join("bob", "implementer", join_grant=other_secure)
    pinned_msg = str(exc_pinned.value)
    assert "different hub" in pinned_msg.lower()
    assert "alpha" not in pinned_msg and "beta" not in pinned_msg
    assert "hub-a" not in pinned_msg and "hub-b" not in pinned_msg
    assert "http://" not in pinned_msg

    # 5. Unbound bridge without grant still refuses join(hub=...) (#526 unchanged).
    w_no_grant = WorkerHubClient(WorkerSettings.unjoined(cwd=unbound, environ=env))
    with pytest.raises(DiscoveryError) as exc_526:
        await w_no_grant.join("bob", "implementer", hub="alpha")
    assert "this robomate bridge has no hub" in str(exc_526.value)
    assert "alpha" not in str(exc_526.value)

    # 6. Refused redemptions committed their rpc_audit trail (not rolled back on exception).
    from agent_hub.database import database

    with database(hub_store.path) as conn:
        outcomes = {
            (str(r["session"]), str(r["outcome"]))
            for r in conn.execute(
                "SELECT session, outcome FROM rpc_audit WHERE method = 'join_grant.redeem'"
            ).fetchall()
        }
    assert (rev["grant_id"], "refused:grant_revoked") in outcomes
    assert (scoped["grant_id"], "refused:grant_scope_mismatch") in outcomes


async def test_join_grant_name_collision_and_takeover(
    client: httpx.AsyncClient,
    hub_store: HubStore,
    settings: HubSettings,
    tmp_path: Path,
) -> None:
    """Live seat collision refuses without consuming; allow_takeover + takeover=True supersedes."""

    _join_guides(settings)
    unbound = tmp_path / "unbound"
    unbound.mkdir()
    first = WorkerHubClient(WorkerSettings.unjoined(cwd=unbound, environ={}), http_client=client)
    g1 = hub_store.create_join_grant("bob", "implementer", ttl_s=300)
    await first.join("bob", "implementer", join_grant=g1["secret"])

    # Collision without takeover=True is refused AND leaves the grant unredeemed.
    g2 = hub_store.create_join_grant("bob", "implementer", ttl_s=300, allow_takeover=True)
    second = WorkerHubClient(WorkerSettings.unjoined(cwd=unbound, environ={}), http_client=client)
    with pytest.raises(DiscoveryError, match="already has a live instance"):
        await second.join("bob", "implementer", join_grant=g2["secret"], takeover=False)

    # Retrying with takeover=True succeeds because g2 was not consumed and authorized takeover.
    joined = await second.join("bob", "implementer", join_grant=g2["secret"], takeover=True)
    assert joined["status"] == "registered"
    assert joined["join_route"] == "grant"


async def test_join_grant_workspace_adoption_isolation_and_start_from(
    tmp_path: Path,
) -> None:
    """Adopt-in-place validates repo/state/occupancy isolation and start_from flows to tasks."""

    from agent_hub.app import create_app

    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(origin)], check=True)
    owner_repo = tmp_path / "repo"
    subprocess.run(["git", "clone", str(origin), str(owner_repo)], check=True)
    _git_run(owner_repo, "config", "user.email", "t@example.com")
    _git_run(owner_repo, "config", "user.name", "Test")
    (owner_repo / "app.txt").write_text("base\n", encoding="utf-8")
    _git_run(owner_repo, "add", "app.txt")
    _git_run(owner_repo, "commit", "-m", "init")
    _git_run(owner_repo, "push", "-u", "origin", "main")
    _git_run(owner_repo, "remote", "set-head", "origin", "main")

    # Prototype sibling worktree with uncommitted edits.
    proto_wt = tmp_path / "proto-wt"
    _git_run(owner_repo, "worktree", "add", "-b", "proto/wip", str(proto_wt), "origin/main")
    (proto_wt / "app.txt").write_text("prototype\n", encoding="utf-8")

    # Separate unrelated repo (must be refused for adoption).
    other_repo = tmp_path / "other-repo"
    other_repo.mkdir()
    _git_run(other_repo, "init", "--initial-branch=main")
    _git_run(other_repo, "config", "user.email", "t@example.com")
    _git_run(other_repo, "config", "user.name", "Test")
    (other_repo / "x.txt").write_text("other\n", encoding="utf-8")
    _git_run(other_repo, "add", "x.txt")
    _git_run(other_repo, "commit", "-m", "other")

    state_dir = tmp_path / "hub-state"
    token_dir = tmp_path / "hub-token"
    token_dir.mkdir()
    guides_dir = tmp_path / "guides"
    hub_settings = HubSettings(
        host="127.0.0.1",
        port=8420,
        public_url=BASE_URL,
        state_dir=state_dir,
        database_path=state_dir / "hub.db",
        token_file=token_dir / "token",
        token=TOKEN,
        guides_dir=guides_dir,
    )
    _join_guides(hub_settings)
    common_dir = (owner_repo / ".git").resolve()
    hub_info = {
        "hub_id": "hub-adopt-1",
        "name": "adopthub",
        "checkout": str(owner_repo),
        "repo_root": str(owner_repo),
        "git_common_dir": str(common_dir),
        "origin": str(origin),
        "forge": "github",
        "default_branch": "main",
        "url": BASE_URL,
        "port": 8420,
    }
    app = create_app(hub_settings, hub_info=hub_info)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as asgi_client,
    ):
        store = app.state.store
        store.start_workflow("Address #809")

        # 1. Refused: unrelated repository cannot be adopted.
        g_bad_repo = store.create_join_grant("bob", "implementer", adopt_workspace=True, ttl_s=300)
        w_bad_repo = WorkerHubClient(
            WorkerSettings.unjoined(cwd=other_repo, environ={}), http_client=asgi_client
        )
        with pytest.raises(WorkerProtocolError, match="different repository"):
            await w_bad_repo.join("bob", "implementer", join_grant=g_bad_repo["secret"])

        # 2. Refused: non-git directory cannot be adopted.
        plain_dir = tmp_path / "plain"
        plain_dir.mkdir()
        g_plain = store.create_join_grant("bob", "implementer", adopt_workspace=True, ttl_s=300)
        w_plain = WorkerHubClient(
            WorkerSettings.unjoined(cwd=plain_dir, environ={}), http_client=asgi_client
        )
        with pytest.raises(WorkerProtocolError, match="not inside a git repository"):
            await w_plain.join("bob", "implementer", join_grant=g_plain["secret"])

        # 3. Accepted: same-repo sibling worktree adopted in place + start_from propagated.
        g_ok = store.create_join_grant(
            "bob",
            "implementer",
            adopt_workspace=True,
            start_from="proto/wip",
            ttl_s=300,
        )
        bob = WorkerHubClient(
            WorkerSettings.unjoined(cwd=proto_wt, environ={}), http_client=asgi_client
        )
        joined = await bob.join("bob", "implementer", join_grant=g_ok["secret"])
        assert joined["workspace_kind"] == "adopted"
        assert Path(joined["workspace_path"]).resolve() == proto_wt.resolve()
        assert joined["start_from"] == "proto/wip"
        assert joined["join_route"] == "grant"

        # 4. Refused: another agent cannot adopt the same occupied checkout.
        g_collide = store.create_join_grant("dave", "implementer", adopt_workspace=True, ttl_s=300)
        dave = WorkerHubClient(
            WorkerSettings.unjoined(cwd=proto_wt, environ={}), http_client=asgi_client
        )
        with pytest.raises(WorkerProtocolError, match="occupied by live agent bob"):
            await dave.join("dave", "implementer", join_grant=g_collide["secret"])

        # 5. First implementer assignment automatically carries grant's start_from.
        task = store.assign_task("bob", "implementer", "IMPLEMENT #809", "Continue prototype")
        assert task.start_from == "proto/wip"
        assignment = await bob.await_assignment(timeout_s=LIVENESS_S)
        assert assignment["start_from"] == "proto/wip"
        assert assignment["branch"].startswith("robomate/adopthub/bob/")

        # 6. Legacy hub checkout containing state_dir cannot be adopted.
        legacy_state = owner_repo / ".robomate"
        legacy_settings = HubSettings(
            host="127.0.0.1",
            port=8420,
            public_url=BASE_URL,
            state_dir=legacy_state,
            database_path=legacy_state / "hub.db",
            token_file=legacy_state / "token",
            token=TOKEN,
            guides_dir=guides_dir,
        )
        from agent_hub.worktrees import WorktreeError, validate_adopted_workspace

        with pytest.raises(WorktreeError, match="state or token directory"):
            validate_adopted_workspace(
                str(owner_repo),
                agent_name="bob",
                store=store,
                settings=legacy_settings,
                worktree_manager=None,
            )

        # 7. Workspace adoption is refused on reviewer and orchestrator grants (r1-4).
        for disallowed_role in ("reviewer", "orchestrator"):
            with pytest.raises(ValueError, match="implementer and worker grants"):
                store.create_join_grant("charlie", disallowed_role, adopt_workspace=True, ttl_s=300)
