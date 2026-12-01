from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from agent_hub import create_app
from agent_hub.merge_gate import CiStatus, GateReport, PrState
from agent_hub.orchestrator import OrchestratorOps
from agent_hub.store import EventRecord, HubStore
from agent_hub.sweeper import CI_WATCH_INTERVAL_S, start_sweeper, stop_sweeper
from agent_hub_common import EventKind, HubSettings
from delivery_support import HEAD, PR, DeliveredForge
from timing import LIVENESS_S, FrozenClock, wait_until


async def drain(store: HubStore) -> None:
    while store.next_event():
        pass


async def test_app_start_resumes_persisted_ci_watch(
    store: HubStore,
    settings: HubSettings,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class PendingForge(DeliveredForge):
        async def check(
            self, pr_url: str, expected_head_sha: str, *, wait: bool = True
        ) -> GateReport:
            return replace(self.reading(pr_url, expected_head_sha), ci=CiStatus.PENDING)

    await OrchestratorOps(store, PendingForge(PrState.OPEN)).check_merge_gate(PR, HEAD)
    assert len(store.active_ci_watches()) == 1
    frozen_clock.advance(CI_WATCH_INTERVAL_S)
    monkeypatch.setattr("agent_hub.app.select_gate", lambda *_: DeliveredForge(PrState.OPEN))
    restarted_app = create_app(settings)
    restarted_store = cast(HubStore, restarted_app.state.store)
    frozen_clock.install(restarted_store)
    async with restarted_app.router.lifespan_context(restarted_app):
        event = await restarted_store.wait_for_event(LIVENESS_S)
        assert event is not None and event.kind is EventKind.CI_SETTLED
        assert event.payload["head_sha"] == HEAD
        assert restarted_store.active_ci_watches() == []
        assert restarted_store.next_event() is None


async def test_the_loop_reports_an_overdue_lease_without_being_asked(
    store: HubStore,
) -> None:
    store.register_worker("bob")
    store.assign_task("bob", "implementer", "Fix #1", "Open a PR", lease_min=-1)
    await drain(store)

    sweeper = start_sweeper(store, interval_s=0.01, lost_after_s=3600)
    try:
        event = await store.wait_for_event(LIVENESS_S)
    finally:
        await stop_sweeper(sweeper)

    assert event is not None and event.kind is EventKind.LEASE_EXPIRED


class FlakyStore:
    """A store whose first sweep fails, standing in for a locked database."""

    def __init__(self) -> None:
        self.calls: list[float] = []

    def sweep(self, lost_after_s: float) -> list[EventRecord]:
        self.calls.append(lost_after_s)
        if len(self.calls) == 1:
            raise RuntimeError("database is locked")
        return []


async def test_a_failing_sweep_does_not_stop_the_loop() -> None:
    flaky = FlakyStore()

    sweeper = start_sweeper(cast(HubStore, flaky), interval_s=0.01, lost_after_s=3600)
    try:
        await wait_until(lambda: len(flaky.calls) >= 3, "flaky sweeper to record 3 calls")
    finally:
        await stop_sweeper(sweeper)

    assert flaky.calls[:3] == [3600, 3600, 3600]


async def test_stopping_the_loop_leaves_no_task_running(store: HubStore) -> None:
    sweeper = start_sweeper(store, interval_s=0.01, lost_after_s=3600)

    await stop_sweeper(sweeper)

    assert sweeper.cancelled()


async def test_wake_loop_reports_pause_and_suppresses_expiry_and_stalls(
    store: HubStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.detect_host_pauses = True
    wall = [datetime(2026, 10, 12, tzinfo=UTC)]
    mono = [100.0]
    store.clock = lambda: wall[0]
    store.monotonic_clock = lambda: mono[0]
    agent = store.register_worker("bob", worker_instance_id="bob-1")
    store.note_worker_call("bob", "bob-1", "join")
    task = store.assign_task("bob", "implementer", "Fix", "Work", lease_min=1)
    await drain(store)
    assert store.sweep(180) == []
    wall[0] += timedelta(hours=4)
    mono[0] += 10

    sweeps: list[float] = []
    real_sweep = HubStore.sweep

    def counted(self: HubStore, lost_after_s: float) -> list[EventRecord]:
        sweeps.append(lost_after_s)
        return real_sweep(self, lost_after_s)

    monkeypatch.setattr(HubStore, "sweep", counted)  # HubStore uses slots
    sweeper = start_sweeper(store, interval_s=0.01, lost_after_s=180)
    try:
        # Waiting polls the inbox, so detection can precede the loop itself.
        event = await store.wait_for_event(LIVENESS_S)
        after = len(sweeps)
        await wait_until(lambda: len(sweeps) >= after + 3, "three sweeps after the pause")
    finally:
        await stop_sweeper(sweeper)

    assert event is not None and event.kind is EventKind.HOST_PAUSED
    current = store.agent_by_name(agent.name)
    assert current is not None and current.status.value == "busy"
    current_task = store.get_task(task.id)
    assert current_task is not None and current_task.lease_expires != task.lease_expires
    assert store.stall_episodes() == []
    assert store.next_event() is None
