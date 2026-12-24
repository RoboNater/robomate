"""M6 Step 6a/6b scripted rehearsals: queue/report/retention, then restarts.

Step 6a is in-process only: the ``hub_store`` fixture's store stands in for
Alice and the workers, ``frozen_clock`` drives every hub deadline and timestamp,
and ``wait_until`` waits for activation conditions. No subprocess hub, no live
LLMs, no network.

Direct store calls bypass the HTTP accounting boundary, so each scripted call is
recorded through the production ``CallAccounting`` writer with the run it belongs
to as its workflow attribution, at the frozen time the call happens. Worker
telemetry is written in the bridge ``*-telemetry.jsonl`` shape ``hub-report.py``
reads, with its ``assigned`` moment matching the ``call_log``
``await_assignment`` / ``outcome='assignment'`` row it cross-checks.

Step 6b drives the real HTTP hub in a pytest-owned subprocess (reusing
``test_resume``'s isolated hub and bridge helpers) across two queued runs: a hub
kill/restart mid-task in Run 1 and a worker kill/takeover mid-task in Run 2,
with call accounting on so ``hub-report.py --run-id`` can prove per-run
isolation and report the restart overhead (extra joins and the guide fetches
after them) separately for each run.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import socket
import sqlite3
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from agent_hub.accounting import CallAccounting, prune_call_log
from agent_hub.merge_gate import CiStatus, GateReport, Mergeable, PrState
from agent_hub.orchestrator import Caller, OrchestratorOps
from agent_hub.store import ConflictError, HubStore
from agent_hub_common import WorkflowStatus
from agent_hub_common.accounting import CallRecord
from agent_hub_common.discovery import write_hub_json
from delivery_support import HEAD as FORGE_HEAD
from delivery_support import PR as FORGE_PR
from test_closeout import call
from test_resume import GUIDES, alice_bridge, assign, http_hub, receive, worker_bridge
from timing import LIVENESS_S, FrozenClock, wait_until

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "hub_report_m6_acceptance", ROOT / "scripts/hub-report.py"
)
assert SPEC is not None and SPEC.loader is not None
REPORT = importlib.util.module_from_spec(SPEC)
sys.modules["hub_report_m6_acceptance"] = REPORT  # dataclasses resolve via sys.modules
SPEC.loader.exec_module(REPORT)

HEAD1 = "a" * 40
HEAD2 = "b" * 40
HEAD3 = "c" * 40
MERGED1 = "d" * 40
MERGED2 = "e" * 40
BASE_SHA = "f" * 40
PR1 = "https://github.com/example/repo/pull/11"
PR2 = "https://github.com/example/repo/pull/22"
STMT1 = "M6 rehearsal statement 1: address example/repo#11"
STMT2 = "M6 rehearsal statement 2: address example/repo#22"
STMT3 = "M6 rehearsal statement 3: retention check live run"
STMT4 = "M6 rehearsal statement 4: retention check queued run"


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class FakeGate:
    """A forge gate whose PR is already merged at the expected head."""

    report: GateReport

    async def check(self, pr_url: str, expected_head_sha: str, *, wait: bool = True) -> GateReport:
        assert pr_url == self.report.pr_url
        assert expected_head_sha == self.report.expected_head_sha
        return self.report


def _merged(pr_url: str, head: str, merged_sha: str) -> GateReport:
    return GateReport(
        pr_url=pr_url,
        pr_state=PrState.MERGED,
        expected_head_sha=head,
        current_head_sha=head,
        head_matches=True,
        ci=CiStatus.PASS,
        checks=[],
        base_ref="main",
        base_sha=BASE_SHA,
        main_sha=BASE_SHA,
        base_behind_main=False,
        mergeable=Mergeable.CLEAN,
        merge_state_status="clean",
        merged_sha=merged_sha,
    )


class Recorder:
    """Records one run's calls through CallAccounting with explicit attribution."""

    def __init__(self, store: HubStore, workflow_id: str | None, frozen_clock: FrozenClock) -> None:
        self.accounting = CallAccounting(
            database_path=store.path,
            enabled=True,
            workflow_lookup=lambda: workflow_id,
        )
        self.clock = frozen_clock

    def record(
        self,
        boundary: str,
        actor: str,
        tool: str,
        outcome: str,
        bytes_in: int,
        bytes_out: int,
        *,
        task_id: str | None = None,
        content_bytes: int | None = None,
        repeat_bytes: int | None = None,
        when: datetime | None = None,
    ) -> None:
        moment = _iso(when or self.clock())
        self.accounting.record(
            CallRecord(
                boundary=boundary,
                actor=actor,
                tool=tool,
                outcome=outcome,
                bytes_in=bytes_in,
                bytes_out=bytes_out,
                started=moment,
                finished=moment,
                content_bytes=content_bytes,
                repeat_bytes=repeat_bytes,
                task_id=task_id,
            )
        )
        self.accounting.flush()


def _telemetry_call(
    agent: str,
    tool: str,
    moment: datetime,
    *,
    outcome: str = "success",
    task: str | None = None,
    mcp_in: int,
    mcp_out: int,
    counter: int,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "event": "tool_call",
        "agent": agent,
        "phase": "success",
        "tool": tool,
        "call_id": f"{agent}-{tool}-{counter}",
        "timestamp": _iso(moment),
        "duration_s": 1.0,
        "outcome": outcome,
        "mcp_request_bytes": mcp_in,
        "mcp_result_bytes": mcp_out,
        "http_request_bytes": 20,
        "http_response_bytes": 200,
        "http_retries": 0,
    }
    if task is not None:
        record["task_id"] = task
    return record


def _tally(path: Path, workflow_id: str) -> list[tuple[str, int, int, int]]:
    with sqlite3.connect(path) as connection:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT actor, COUNT(*), SUM(bytes_in), SUM(bytes_out) FROM call_log"
                " WHERE workflow_id = ? GROUP BY actor ORDER BY actor",
                (workflow_id,),
            ).fetchall()
        ]


def _count(path: Path, where: str, params: tuple[Any, ...] = ()) -> int:
    with sqlite3.connect(path) as connection:
        return int(
            connection.execute(f"SELECT COUNT(*) FROM call_log WHERE {where}", params).fetchone()[0]
        )


async def test_m6_scripted_rehearsal_queue_changes_requested_report_and_retention(
    tmp_path: Path, hub_store: HubStore, frozen_clock: FrozenClock
) -> None:
    store = hub_store
    state_dir = store.path.parent
    t0 = frozen_clock()
    telemetry_path = tmp_path / "bob-telemetry.jsonl"
    telemetry: list[dict[str, Any]] = []
    counter = 0

    def bob_telemetry(tool: str, moment: datetime, **kwargs: Any) -> None:
        nonlocal counter
        counter += 1
        telemetry.append(_telemetry_call("bob", tool, moment, counter=counter, **kwargs))

    # The hub_store fixture starts a DEFAULT_GOAL run; the rehearsal needs the
    # empty hub `robomate submit` starts from, so clear that fixture run first.
    default_id = store.get_state()["workflow"]["id"]
    frozen_clock.advance(1)
    store.abandon(store.get_workflow(default_id)["run_id"], "cleared for M6 rehearsal")
    assert store.get_workflow(default_id)["status"] == "abandoned"

    # --- Exact queue sequence (store.start_workflow, force_queued like submit) ---
    frozen_clock.advance(1)  # t0+2: Statement 1 submitted, queued
    wf1 = store.start_workflow(
        STMT1, source="submit:stdin", force_queued=True, emit_work_submitted=True
    )
    run1 = store.get_workflow(wf1)["run_id"]
    assert store.get_workflow(wf1)["status"] == "queued"

    with pytest.raises(ConflictError, match="is queued"):
        store.start_workflow(
            STMT2, source="submit:stdin", force_queued=True, emit_work_submitted=True
        )

    rec1 = Recorder(store, wf1, frozen_clock)
    frozen_clock.advance(1)  # t0+3: bob joins while Run 1 is still queued
    store.register_worker("bob")
    bob_telemetry("join", frozen_clock(), outcome="registered", mcp_in=10, mcp_out=100)
    rec1.record("a2a", "bob", "join", "ok", 60, 70)
    frozen_clock.advance(1)  # t0+4: charlie joins
    store.register_worker("charlie")
    rec1.record("a2a", "charlie", "join", "ok", 80, 90)

    frozen_clock.advance(1)  # t0+5: Alice starts the queued run
    assert store.start_workflow() == wf1
    await wait_until(lambda: store.get_workflow(wf1)["status"] == "active", "run 1 active")
    rec1.record("mcp", "alice", "start_workflow", "ok", 40, 120, content_bytes=90, repeat_bytes=0)

    frozen_clock.advance(1)  # t0+6: Statement 2 queues behind active Run 1
    wf2 = store.start_workflow(
        STMT2, source="submit:stdin", force_queued=True, emit_work_submitted=True
    )
    run2 = store.get_workflow(wf2)["run_id"]
    assert store.get_workflow(wf2)["status"] == "queued"
    assert store.get_state()["workflow"]["id"] == wf1
    assert [row["workflow_id"] for row in store.get_state()["queue"]] == [wf2]

    # --- Run 1: implement -> changes_requested -> address -> approve -> closeout -> done ---
    frozen_clock.advance(2)  # t0+8: first task created
    t1 = store.assign_task("bob", "implementer", "IMPLEMENT run1", "Implement statement 1")
    rec1.record("mcp", "alice", "assign_task", "ok", 300, 150, task_id=t1.id, content_bytes=50)
    frozen_clock.advance(4)  # t0+12: first assignment delivered
    rec1.record("a2a", "bob", "await_assignment", "assignment", 100, 200, task_id=t1.id)
    bob_telemetry(
        "await_assignment", frozen_clock(), outcome="assignment", task=t1.id, mcp_in=30, mcp_out=300
    )
    first_assignment1 = frozen_clock()
    frozen_clock.advance(8)  # t0+20
    store.submit_result(
        t1.id,
        "bob",
        {
            "outcome": "completed",
            "pr_url": PR1,
            "head_sha": HEAD1,
            "commits": [HEAD1],
            "summary": "Run 1 implemented",
        },
    )
    rec1.record("a2a", "bob", "submit_result", "ok", 120, 130, task_id=t1.id)
    bob_telemetry("submit_result", frozen_clock(), task=t1.id, mcp_in=40, mcp_out=400)

    frozen_clock.advance(2)
    t2 = store.assign_task("charlie", "reviewer", "REVIEW run1", "Review run 1", pr_head_sha=HEAD1)
    frozen_clock.advance(8)
    store.submit_result(
        t2.id,
        "charlie",
        {
            "verdict": "changes_requested",
            "pr_url": PR1,
            "reviewed_head_sha": HEAD1,
            "blocking_findings": [{"id": "r1-1", "text": "Fix the rehearsal defect"}],
            "summary": "Changes requested",
        },
    )
    rec1.record("a2a", "charlie", "submit_result", "ok", 200, 220, task_id=t2.id)
    rec1.record(
        "mcp", "alice", "wait_for_event", "event", 100, 500, content_bytes=400, repeat_bytes=100
    )

    frozen_clock.advance(2)
    t3 = store.assign_task("bob", "implementer", "ADDRESS run1 r1-1", "Address r1-1")
    frozen_clock.advance(8)
    store.submit_result(
        t3.id,
        "bob",
        {
            "outcome": "completed",
            "pr_url": PR1,
            "head_sha": HEAD2,
            "commits": [HEAD2],
            "resolved_finding_ids": ["r1-1"],
            "summary": "Addressed r1-1",
        },
    )
    rec1.record("a2a", "bob", "submit_result", "ok", 110, 120, task_id=t3.id)
    bob_telemetry("submit_result", frozen_clock(), task=t3.id, mcp_in=41, mcp_out=410)

    frozen_clock.advance(2)
    t4 = store.assign_task(
        "charlie", "reviewer", "RE-REVIEW run1", "Re-review run 1", pr_head_sha=HEAD2
    )
    frozen_clock.advance(8)
    store.submit_result(
        t4.id,
        "charlie",
        {"verdict": "approved", "pr_url": PR1, "reviewed_head_sha": HEAD2, "summary": "Approved"},
    )
    rec1.record("a2a", "charlie", "submit_result", "ok", 210, 230, task_id=t4.id)

    frozen_clock.advance(2)
    t5 = store.assign_task("bob", "closeout", "CLOSE-OUT run1", "Close out run 1")
    frozen_clock.advance(8)
    store.submit_result(
        t5.id,
        "bob",
        {"outcome": "completed", "summary": "Closed out", "items": [], "steps": []},
    )
    bob_telemetry("submit_closeout_report", frozen_clock(), task=t5.id, mcp_in=50, mcp_out=500)

    frozen_clock.advance(1)
    ops1 = OrchestratorOps(
        store, FakeGate(_merged(PR1, HEAD2, MERGED1)), caller=Caller("alice", None)
    )
    assert await ops1.set_workflow_status(WorkflowStatus.DONE, "Delivered run 1", run1) == {
        "ok": True
    }
    rec1.record(
        "mcp", "alice", "set_workflow_status", "ok", 90, 900, content_bytes=800, repeat_bytes=10
    )
    assert store.get_workflow(wf1)["status"] == "done"
    await wait_until(
        lambda: store.get_workflow(wf2)["status"] == "active", "run 2 activates after run 1 done"
    )
    assert store.get_state()["queue"] == []

    # --- Run 2: fresh joins, implement -> approve -> closeout -> done ---
    rec2 = Recorder(store, wf2, frozen_clock)
    frozen_clock.advance(2)
    # Workers stay joined across the done transition (§7.2), so Run 2's joins
    # are takeovers of the live instances, not fresh registrations.
    store.register_worker("bob", takeover=True)
    bob_telemetry("join", frozen_clock(), outcome="registered", mcp_in=20, mcp_out=200)
    rec2.record("a2a", "bob", "join", "ok", 66, 77)
    run2_first_join = frozen_clock()
    frozen_clock.advance(1)
    store.register_worker("charlie", takeover=True)
    rec2.record("a2a", "charlie", "join", "ok", 88, 99)
    run2_all_joined = frozen_clock()

    frozen_clock.advance(2)
    t6 = store.assign_task("bob", "implementer", "IMPLEMENT run2", "Implement statement 2")
    rec2.record("mcp", "alice", "assign_task", "ok", 350, 250, task_id=t6.id, content_bytes=80)
    frozen_clock.advance(4)
    rec2.record("a2a", "bob", "await_assignment", "assignment", 111, 222, task_id=t6.id)
    bob_telemetry(
        "await_assignment", frozen_clock(), outcome="assignment", task=t6.id, mcp_in=60, mcp_out=600
    )
    first_assignment2 = frozen_clock()
    frozen_clock.advance(8)
    store.submit_result(
        t6.id,
        "bob",
        {
            "outcome": "completed",
            "pr_url": PR2,
            "head_sha": HEAD3,
            "commits": [HEAD3],
            "summary": "Run 2 implemented",
        },
    )
    rec2.record("a2a", "bob", "submit_result", "ok", 133, 144, task_id=t6.id)
    bob_telemetry("submit_result", frozen_clock(), task=t6.id, mcp_in=70, mcp_out=700)

    frozen_clock.advance(2)
    t7 = store.assign_task("charlie", "reviewer", "REVIEW run2", "Review run 2", pr_head_sha=HEAD3)
    frozen_clock.advance(8)
    store.submit_result(
        t7.id,
        "charlie",
        {"verdict": "approved", "pr_url": PR2, "reviewed_head_sha": HEAD3, "summary": "Approved"},
    )
    rec2.record("a2a", "charlie", "submit_result", "ok", 220, 240, task_id=t7.id)

    frozen_clock.advance(2)
    t8 = store.assign_task("bob", "closeout", "CLOSE-OUT run2", "Close out run 2")
    frozen_clock.advance(8)
    store.submit_result(
        t8.id,
        "bob",
        {"outcome": "completed", "summary": "Closed out", "items": [], "steps": []},
    )
    bob_telemetry("submit_closeout_report", frozen_clock(), task=t8.id, mcp_in=80, mcp_out=800)

    frozen_clock.advance(1)
    ops2 = OrchestratorOps(
        store, FakeGate(_merged(PR2, HEAD3, MERGED2)), caller=Caller("alice", None)
    )
    assert await ops2.set_workflow_status(WorkflowStatus.DONE, "Delivered run 2", run2) == {
        "ok": True
    }
    rec2.record(
        "mcp", "alice", "set_workflow_status", "ok", 95, 950, content_bytes=850, repeat_bytes=20
    )
    await wait_until(lambda: store.get_workflow(wf2)["status"] == "done", "run 2 done")

    # --- hub-report fixtures: hub.json serving time, up-log stderr, telemetry ---
    serving = t0
    write_hub_json(
        state_dir,
        {
            "hub_id": "m6-rehearsal",
            "name": "m6",
            "url": "http://127.0.0.1:1",
            "pid": None,
            "started_at": _iso(serving),
        },
    )
    up_log = tmp_path / "up.log"
    up_log.write_text(
        f"robomate up: stage command started at {_iso(t0 - timedelta(seconds=10))} (+0.000 s)\n"
        f"robomate up: stage serving at {_iso(serving)} (+10.000 s)\n",
        encoding="utf-8",
    )
    telemetry_path.write_text(
        "".join(json.dumps(record) + "\n" for record in telemetry), encoding="utf-8"
    )

    def cli_report(
        run_id: str, *, baseline: Path | None = None, setup: bool = False
    ) -> tuple[str, dict[str, Any]]:
        args = [
            "--state-dir",
            str(state_dir),
            "--run-id",
            run_id,
            "--format",
            "json",
            "--telemetry",
            str(telemetry_path),
        ]
        if setup:
            args += ["--setup-timing", "--up-log", str(up_log)]
        if baseline is not None:
            args += ["--compare-baseline", str(baseline)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert REPORT.main(args) == 0
        text = out.getvalue()
        return text, json.loads(text)

    text1, report1 = cli_report(run1, setup=True)
    text2, report2 = cli_report(run2, setup=True)

    # Per-run isolation: each report names only its own workflow and tasks, and
    # the recorded per-actor bytes differ between the runs.
    assert report1["workflow"]["id"] == wf1 and report1["workflow"]["run_id"] == run1
    assert report2["workflow"]["id"] == wf2 and report2["workflow"]["run_id"] == run2
    assert {task["id"] for task in report1["tasks"]} == {t1.id, t2.id, t3.id, t4.id, t5.id}
    assert {task["id"] for task in report2["tasks"]} == {t6.id, t7.id, t8.id}
    outcomes1 = {task["id"]: task["outcome"] for task in report1["tasks"]}
    assert outcomes1[t2.id] == "changes_requested"
    assert outcomes1[t4.id] == "approved"
    assert report1["workflow"]["review_rounds_used"] == 1
    assert report1["workflow"]["status"] == report2["workflow"]["status"] == "done"

    agents1 = {agent["name"]: agent for agent in report1["agents"]}
    agents2 = {agent["name"]: agent for agent in report2["agents"]}
    # Alice is call_log-only in the report, so her bytes are the recorded rows.
    assert agents1["alice"]["bytes"]["mcp"] == {
        "sent": 40 + 300 + 100 + 90,
        "received": 120 + 150 + 500 + 900,
        "context": 90 + 50 + 400 + 800,
        "repeat": 0 + 0 + 100 + 10,
    }
    assert agents2["alice"]["bytes"]["mcp"] == {
        "sent": 350 + 95,
        "received": 250 + 950,
        "context": 80 + 850,
        "repeat": 20,
    }
    assert agents1["alice"]["bytes"] != agents2["alice"]["bytes"]
    # Bob's wire bytes come from call_log; his MCP bytes from telemetry.
    assert agents1["bob"]["bytes"]["a2a"] == {
        "sent": 60 + 100 + 120 + 110,
        "received": 70 + 200 + 130 + 120,
    }
    assert agents2["bob"]["bytes"]["a2a"] == {"sent": 66 + 111 + 133, "received": 77 + 222 + 144}
    assert agents1["bob"]["bytes"]["a2a"] != agents2["bob"]["bytes"]["a2a"]
    assert agents1["bob"]["bytes"]["mcp"]["received"] != agents2["bob"]["bytes"]["mcp"]["received"]
    assert report1["totals"]["bytes"] != report2["totals"]["bytes"]

    # Setup timing for Run 1: up-log serving, joins while queued, call_log
    # assignment cross-checked against telemetry at the same frozen instant.
    timing1 = report1["setup_timing"]
    assert timing1["up_started"] == _iso(t0 - timedelta(seconds=10))
    assert timing1["up_started_source"] == "up_log"
    assert timing1["serving"] == _iso(serving) and timing1["serving_source"] == "up_log"
    assert timing1["first_join"] == _iso(t0 + timedelta(seconds=3))
    assert timing1["all_joined"] == _iso(t0 + timedelta(seconds=4))
    assert timing1["work_submitted"] == _iso(t0 + timedelta(seconds=2))
    assert timing1["first_task_created"] == _iso(t0 + timedelta(seconds=8))
    assert timing1["first_assignment"] == _iso(first_assignment1)
    assert timing1["first_assignment_source"] == "call_log"
    assert timing1["first_assignment_call_log"] == timing1["first_assignment_telemetry"]
    assert timing1["first_assignment_delta_s"] == 0.0
    assert timing1["segments_s"] == {
        "up_started_to_serving": 10.0,
        "serving_to_all_joined": 4.0,
        "all_joined_to_first_assignment": 8.0,
        "total_up_started_to_first_assignment": 22.0,
    }
    assert timing1["notes"] == []

    # Setup timing for Run 2: fresh joins after Run 1 done, same cross-check.
    timing2 = report2["setup_timing"]
    assert timing2["first_join"] == _iso(run2_first_join)
    assert timing2["all_joined"] == _iso(run2_all_joined)
    assert timing2["first_assignment"] == _iso(first_assignment2)
    assert timing2["first_assignment_source"] == "call_log"
    assert timing2["first_assignment_call_log"] == timing2["first_assignment_telemetry"]
    assert timing2["first_assignment_delta_s"] == 0.0
    assert timing2["segments_s"]["up_started_to_serving"] == 10.0
    assert (
        timing2["segments_s"]["serving_to_all_joined"]
        == (run2_all_joined - serving).total_seconds()
    )
    assert (
        timing2["segments_s"]["all_joined_to_first_assignment"]
        == (first_assignment2 - run2_all_joined).total_seconds()
    )
    assert (
        timing2["segments_s"]["total_up_started_to_first_assignment"]
        == (first_assignment2 - (t0 - timedelta(seconds=10))).total_seconds()
    )
    assert all(value is not None and value >= 0 for value in timing2["segments_s"].values())
    assert timing2["notes"] == []

    # Baseline comparison in both directions, from the runs' own plain reports.
    baseline1 = tmp_path / "baseline-run1.json"
    baseline2 = tmp_path / "baseline-run2.json"
    baseline1.write_text(text1, encoding="utf-8")
    baseline2.write_text(text2, encoding="utf-8")
    _, compared2 = cli_report(run2, baseline=baseline1)
    assert compared2["baseline_comparison"]["baseline"]["run_id"] == run1
    rows2 = {
        (row["actor"], row["metric"], row["normalization"]): row
        for row in compared2["baseline_comparison"]["rows"]
    }
    bob_row = rows2[("bob", "mcp_content_bytes", "raw")]
    assert bob_row["baseline"] == agents1["bob"]["bytes"]["mcp"]["received"]
    assert bob_row["run"] == agents2["bob"]["bytes"]["mcp"]["received"]
    assert bob_row["delta_pct"] is not None
    _, compared1 = cli_report(run1, baseline=baseline2)
    assert compared1["baseline_comparison"]["baseline"]["run_id"] == run2
    alice_row = {
        (row["actor"], row["metric"], row["normalization"]): row
        for row in compared1["baseline_comparison"]["rows"]
    }[("alice", "mcp_content_bytes", "raw")]
    assert alice_row["baseline"] == agents2["alice"]["bytes"]["mcp"]["context"]
    assert alice_row["run"] == agents1["alice"]["bytes"]["mcp"]["context"]

    # --- Retention: pruning keeps the newest terminal run and never live/queued ---
    frozen_clock.advance(2)
    wf3 = store.start_workflow(
        STMT3, source="submit:stdin", force_queued=True, emit_work_submitted=True
    )
    assert store.start_workflow() == wf3
    rec3 = Recorder(store, wf3, frozen_clock)
    rec3.record("mcp", "alice", "get_state", "ok", 50, 500, content_bytes=400)
    wf4 = store.start_workflow(
        STMT4, source="submit:stdin", force_queued=True, emit_work_submitted=True
    )
    assert store.get_workflow(wf4)["status"] == "queued"
    # Recorded with explicit attribution: the hub's live-run lookup would
    # attribute a call made now to wf3, so this row stands in for activity the
    # queued run accumulates once it is the attributed workflow.
    rec4 = Recorder(store, wf4, frozen_clock)
    rec4.record("a2a", "bob", "heartbeat", "ok", 7, 9)
    # An old hub-level row (no workflow) that retention must also drop.
    Recorder(store, None, frozen_clock).record(
        "a2a", "alice", "join", "ok", 3, 3, when=t0 - timedelta(days=40)
    )

    before2 = _tally(store.path, wf2)
    before3 = _tally(store.path, wf3)
    before4 = _tally(store.path, wf4)
    run1_rows = _count(store.path, "workflow_id = ?", (wf1,))
    assert run1_rows > 0 and before2 and before3 and before4

    deleted = prune_call_log(store.path, now=frozen_clock(), retain_runs=1, retain_days=30)

    # Only Run 1's rows (rank beyond the newest terminal run) and the old
    # hub-level row go; the fixture's abandoned run recorded no call_log rows.
    assert deleted == run1_rows + 1
    assert _count(store.path, "workflow_id = ?", (wf1,)) == 0
    assert _tally(store.path, wf2) == before2
    assert _tally(store.path, wf3) == before3
    assert _tally(store.path, wf4) == before4
    assert store.get_workflow(wf3)["status"] == "active"
    assert store.get_workflow(wf4)["status"] == "queued"
    with sqlite3.connect(store.path) as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM call_log WHERE workflow_id IS NULL"
            ).fetchone()[0]
            == 0
        )

    # The retained run's report is unchanged by pruning its neighbours.
    _, retained = cli_report(run2)
    retained_agents = {agent["name"]: agent for agent in retained["agents"]}
    assert retained_agents["alice"]["bytes"] == agents2["alice"]["bytes"]
    assert retained_agents["bob"]["bytes"] == agents2["bob"]["bytes"]


# --- Step 6b: component restarts across queued runs (real HTTP hub) ---

RESTART_STMT1 = "M6 restart rehearsal statement 1: hub restart mid-task"
RESTART_STMT2 = "M6 restart rehearsal statement 2: worker takeover mid-task"
IMPLEMENTED = {
    "outcome": "completed",
    "summary": "Scripted implementation for the restart rehearsal",
    "pr_url": FORGE_PR,
    "head_sha": FORGE_HEAD,
    "commits": [FORGE_HEAD],
}
APPROVED = {
    "verdict": "approved",
    "summary": "Scripted approval for the restart rehearsal",
    "pr_url": FORGE_PR,
    "reviewed_head_sha": FORGE_HEAD,
}
CLOSED_OUT = {"outcome": "completed", "summary": "Scripted close-out", "items": [], "steps": []}


def _db_one(path: Path, query: str, params: tuple[Any, ...] = ()) -> Any:
    with sqlite3.connect(path) as connection:
        row = connection.execute(query, params).fetchone()
    return None if row is None else row[0]


def _call_rows(path: Path, actor: str, tool: str, outcome: str | None = None) -> int:
    """Flushed ``call_log`` rows for one actor/tool; a locked read reads as none."""

    where = "actor = ? AND tool = ?"
    params: tuple[Any, ...] = (actor, tool)
    if outcome is not None:
        where += " AND outcome = ?"
        params += (outcome,)
    try:
        return int(_db_one(path, f"SELECT COUNT(*) FROM call_log WHERE {where}", params) or 0)
    except sqlite3.OperationalError:
        return 0


def _workflow_id_for_run(path: Path, run_id: str) -> str:
    workflow_id = _db_one(path, "SELECT id FROM workflow WHERE run_id = ?", (run_id,))
    assert workflow_id is not None
    return str(workflow_id)


def _task_roles(path: Path, workflow_id: str) -> list[str]:
    with sqlite3.connect(path) as connection:
        return [
            str(row[0])
            for row in connection.execute(
                "SELECT role FROM task WHERE workflow_id = ? ORDER BY rowid", (workflow_id,)
            ).fetchall()
        ]


def _completed_task_ids(path: Path, workflow_id: str) -> list[str]:
    """Task ids of a run's durable ``task_completed`` events, in emission order."""

    with sqlite3.connect(path) as connection:
        rows = connection.execute(
            "SELECT payload_json FROM event"
            " WHERE kind = 'task_completed' AND workflow_id = ? ORDER BY id",
            (workflow_id,),
        ).fetchall()
    return [str(json.loads(row[0])["task_id"]) for row in rows]


async def _guide(server: Any, role: str) -> None:
    """Fetch a role guide through the worker MCP tool (a text result, not a dict)."""

    await server.call_tool("get_role_guide", {"role": role})


def _run_report(state_dir: Path, run_id: str, telemetry: Path) -> dict[str, Any]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert (
            REPORT.main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--run-id",
                    run_id,
                    "--format",
                    "json",
                    "--telemetry",
                    str(telemetry),
                ]
            )
            == 0
        )
    parsed: dict[str, Any] = json.loads(out.getvalue())
    return parsed


@pytest.mark.hub_settings(guides_dir=GUIDES, max_wait_s=LIVENESS_S)
async def test_m6_scripted_rehearsal_restarts_across_queued_runs(
    settings: Any, frozen_clock: FrozenClock, tmp_path: Path
) -> None:
    workspace = tmp_path / "bob-workspace"
    workspace.mkdir()
    async with contextlib.AsyncExitStack() as bridges:
        listener = bridges.enter_context(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        settings = replace(settings, public_url=url, port=port, call_accounting=True)
        old_client, old_bob = await bridges.enter_async_context(
            worker_bridge("bob", url=url, workspace=workspace)
        )
        charlie_client, charlie = await bridges.enter_async_context(
            worker_bridge("charlie", url=url)
        )
        # On a failed assertion, close the listener before bridge teardown so
        # cleanup detects the stopped hub instead of connecting to its backlog.
        bridges.callback(listener.close)

        # --- Run 1, first hub life: queue both runs, start bob's task ---
        async with http_hub(listener, settings, frozen_clock), alice_bridge(url=url) as first:
            run1 = await call(first, "start_workflow", statement=RESTART_STMT1)
            assert run1["status"] == "active"
            queued = await call(first, "start_workflow", statement=RESTART_STMT2)
            assert queued["status"] == "queued"
            run1_id, run2_id = str(run1["run_id"]), str(queued["run_id"])
            wf1 = _workflow_id_for_run(settings.database_path, run1_id)
            assert _workflow_id_for_run(settings.database_path, run2_id) != wf1

            await call(old_bob, "join", name="bob", role="implementer")
            old_context = old_client.context_id
            await call(charlie, "join", name="charlie", role="reviewer")
            checkin = await receive(first, "agent_checked_in")
            task1 = await assign(first, "bob", "implementer", checkin)
            task1_id = str(task1["id"])
            assert (await call(old_bob, "await_assignment", timeout_s=0))["task_id"] == task1_id
            await _guide(old_bob, "implementer")

            # Call accounting buffers rows in the hub process and flushes every
            # few seconds; the kill below would lose unflushed rows, so wait
            # (a condition, never a duration) until bob's join, guide fetch and
            # assignment are durable. They are the baseline the post-restart
            # join is measured against.
            def pre_restart_rows_flushed() -> bool:
                path = settings.database_path
                return (
                    _call_rows(path, "bob", "join", "ok") >= 1
                    and _call_rows(path, "bob", "get_role_guide") >= 1
                    and _call_rows(path, "bob", "await_assignment", "assignment") >= 1
                )

            await wait_until(pre_restart_rows_flushed, "bob's pre-restart call_log rows flushed")
            assert _task_roles(settings.database_path, wf1) == ["implementer"]

        # --- The hub is killed and restarted on the same listener/address ---
        # The outage advances the frozen clock by half the loss grace (inside
        # the silence threshold), exactly as test_resume's killed-hub test does:
        # leases are judged on the frozen clock, in both hub lives.
        frozen_clock.advance(settings.lost_after_s / 2)
        async with (
            http_hub(listener, settings, frozen_clock),
            alice_bridge(url=url, takeover=True) as alice,
        ):
            # Session reload: the new orchestrator session sees the same live
            # run, the same queued successor and exactly the one held task.
            state = await call(alice, "get_state")
            assert state["run_id"] == run1_id
            assert state["workflow"]["status"] == "active"
            assert [row["run_id"] for row in state["queue"]] == [run2_id]
            assert [task["id"] for task in state["tasks"]] == [task1_id]

            # Bridge reconnect: bob's pre-kill bridge heartbeats again under
            # its original context and is redelivered the task it still holds.
            assert await old_client.heartbeat()
            assert old_client.context_id == old_context
            still_held = await call(
                old_bob, "await_assignment", timeout_s=0, include_instructions=True
            )
            assert still_held["task_id"] == task1_id
            assert await charlie_client.heartbeat()

            # A fresh bob bridge takes over the held task: the join reports it
            # as reattached, supersedes the old instance, and creates no
            # second task. The guide fetch lands before the redelivered
            # assignment, inside the restart-overhead window hub-report counts.
            async with worker_bridge("bob", url=url, workspace=workspace) as (
                bob2_client,
                bob2,
            ):
                joined = await call(bob2, "join", name="bob", role="implementer", takeover=True)
                assert joined["reattached_task"]["task_id"] == task1_id
                assert Path(joined["workspace_path"]) == workspace.resolve()
                assert bob2_client.worker_instance_id != old_client.worker_instance_id
                assert not await old_client.heartbeat()
                await _guide(bob2, "implementer")
                held = await call(bob2, "await_assignment", timeout_s=0, include_instructions=True)
                assert held["task_id"] == task1_id
                assert _task_roles(settings.database_path, wf1) == ["implementer"]

                await call(bob2, "submit_result", task_id=task1_id, result=IMPLEMENTED)
                done1 = await receive(alice, "task_completed")
                assert done1["payload"]["task_id"] == task1_id
                review1 = await assign(alice, "charlie", "reviewer", done1, pr_head_sha=FORGE_HEAD)
                assert (await call(charlie, "await_assignment", timeout_s=0))["task_id"] == review1[
                    "id"
                ]
                await call(charlie, "submit_result", task_id=review1["id"], result=APPROVED)
                approved1 = await receive(alice, "task_completed", done1["delivery_id"])
                assert approved1["payload"]["task_id"] == review1["id"]
                closeout1 = await assign(alice, "bob", "closeout", approved1)
                assert (await call(bob2, "await_assignment", timeout_s=0))["task_id"] == closeout1[
                    "id"
                ]
                await call(bob2, "submit_result", task_id=closeout1["id"], result=CLOSED_OUT)
                closed1 = await receive(alice, "task_completed", approved1["delivery_id"])
                assert closed1["payload"]["task_id"] == closeout1["id"]
                await call(
                    alice,
                    "set_workflow_status",
                    status="done",
                    summary="Delivered run 1",
                    run_id=run1_id,
                )
                # Run 1 reaching done activates the queued Run 2.
                state = await call(alice, "get_state")
                assert state["run_id"] == run2_id
                assert state["workflow"]["status"] == "active"
                assert state["queue"] == []
            wf2 = _workflow_id_for_run(settings.database_path, run2_id)

            # --- Run 2: kill bob mid-task and re-join him with takeover ---
            # bob2's bridge has exited while idle; a fresh bob joins Run 2 and
            # takes the implement task. The abrupt loss below keeps his bridge
            # open and never detaches: exiting the bridge would call
            # WorkerHubClient.close(), whose detach heartbeat vacates the
            # registered instance before any successor joins, which is a
            # graceful stop, not a kill. Instead bob3 stays registered and
            # owning the task (asserted below), and bob4's takeover supersedes
            # the still-live instance — the in-process form of a killed worker
            # whose successor resumes in the same workspace, as in test_resume.
            bob3_client, bob3 = await bridges.enter_async_context(
                worker_bridge("bob", url=url, workspace=workspace)
            )
            # Re-register the listener close above bob3 in the stack: on a
            # failed assertion bob3's bridge tears down after the hub child
            # dies, and its detach must meet a closed listener (a refused
            # connection, bounded retries) rather than the still-open
            # listener's backlog, whose requests carry no timeout and would
            # hang the teardown instead of reporting the failure.
            bridges.callback(listener.close)
            joined3 = await call(bob3, "join", name="bob", role="implementer", takeover=True)
            assert joined3["reattached_task"] is None
            await _guide(bob3, "implementer")
            checkin2 = await receive(alice, "agent_checked_in", closed1["delivery_id"])
            # The guide fetch for the assignment itself must land after
            # the assignment is delivered, as a real bridge fetches it.
            task2 = await assign(alice, "bob", "implementer", checkin2)
            task2_id = str(task2["id"])
            assert (await call(bob3, "await_assignment", timeout_s=0))["task_id"] == task2_id
            await _guide(bob3, "implementer")
            assert _task_roles(settings.database_path, wf2) == ["implementer"]
            # No detach has been sent: bob3's instance still heartbeats as the
            # registered owner of the held task just before the takeover.
            assert await bob3_client.heartbeat()
            state = await call(alice, "get_state")
            owners = [a for a in state["agents"] if a["current_task_id"] == task2_id]
            assert [a["worker_instance_id"] for a in owners] == [bob3_client.worker_instance_id]
            # bob4 reattaches the same task by takeover, superseding bob3.
            async with worker_bridge("bob", url=url, workspace=workspace) as (
                bob4_client,
                bob4,
            ):
                joined4 = await call(bob4, "join", name="bob", role="implementer", takeover=True)
                assert joined4["reattached_task"]["task_id"] == task2_id
                assert Path(joined4["workspace_path"]) == workspace.resolve()
                assert bob4_client.worker_instance_id != bob3_client.worker_instance_id
                assert not await bob3_client.heartbeat()
                await _guide(bob4, "implementer")
                held2 = await call(bob4, "await_assignment", timeout_s=0, include_instructions=True)
                assert held2["task_id"] == task2_id
                # Zero duplicate tasks across the worker restart.
                assert _task_roles(settings.database_path, wf2) == ["implementer"]

                await call(bob4, "submit_result", task_id=task2_id, result=IMPLEMENTED)
                done2 = await receive(alice, "task_completed", checkin2["delivery_id"])
                assert done2["payload"]["task_id"] == task2_id
                review2 = await assign(alice, "charlie", "reviewer", done2, pr_head_sha=FORGE_HEAD)
                assert (await call(charlie, "await_assignment", timeout_s=0))["task_id"] == review2[
                    "id"
                ]
                await call(charlie, "submit_result", task_id=review2["id"], result=APPROVED)
                approved2 = await receive(alice, "task_completed", done2["delivery_id"])
                assert approved2["payload"]["task_id"] == review2["id"]
                closeout2 = await assign(alice, "bob", "closeout", approved2)
                assert (await call(bob4, "await_assignment", timeout_s=0))["task_id"] == closeout2[
                    "id"
                ]
                await call(bob4, "submit_result", task_id=closeout2["id"], result=CLOSED_OUT)
                closed2 = await receive(alice, "task_completed", approved2["delivery_id"])
                assert closed2["payload"]["task_id"] == closeout2["id"]
                await call(
                    alice,
                    "set_workflow_status",
                    status="done",
                    summary="Delivered run 2",
                    run_id=run2_id,
                )
            await bridges.aclose()

    # --- Zero duplicate tasks/actions across both restarts ---
    path = settings.database_path
    assert _task_roles(path, wf1) == ["implementer", "reviewer", "closeout"]
    assert _task_roles(path, wf2) == ["implementer", "reviewer", "closeout"]
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM task").fetchone()[0] == 6
        assert connection.execute("SELECT COUNT(DISTINCT id) FROM task").fetchone()[0] == 6
        assert (
            connection.execute("SELECT COUNT(*) FROM task WHERE state = 'completed'").fetchone()[0]
            == 6
        )
        statuses = dict(connection.execute("SELECT run_id, status FROM workflow").fetchall())
    assert statuses == {run1_id: "done", run2_id: "done"}
    # Durable completion multiplicity: exactly one task_completed event per
    # task, in task order, per run. A second completion event for any result
    # (the reviewer's duplicate-emission mutation) breaks these lists even
    # though the task rows above would still count correctly.
    assert _completed_task_ids(path, wf1) == [
        task1_id,
        str(review1["id"]),
        str(closeout1["id"]),
    ]
    assert _completed_task_ids(path, wf2) == [
        task2_id,
        str(review2["id"]),
        str(closeout2["id"]),
    ]

    # --- Per-run hub-report: isolation holds and overhead is separate ---
    telemetry = tmp_path / "workers-telemetry.jsonl"
    telemetry.write_text("", encoding="utf-8")
    report1 = _run_report(settings.state_dir, run1_id, telemetry)
    report2 = _run_report(settings.state_dir, run2_id, telemetry)

    assert report1["workflow"]["run_id"] == run1_id
    assert report2["workflow"]["run_id"] == run2_id
    assert report1["workflow"]["status"] == report2["workflow"]["status"] == "done"
    tasks1 = {task["id"] for task in report1["tasks"]}
    tasks2 = {task["id"] for task in report2["tasks"]}
    assert tasks1 == {task1_id, str(review1["id"]), str(closeout1["id"])}
    assert tasks2 == {task2_id, str(review2["id"]), str(closeout2["id"])}
    assert tasks1.isdisjoint(tasks2)

    for report in (report1, report2):
        overhead = report["restart_overhead"]
        assert overhead["present"] is True
        # Exactly one extra join per run: the isolation is per run, so Run 2's
        # overhead does not recount Run 1's hub-restart join (which would make
        # it two), and charlie never re-joins in either run.
        assert [actor["actor"] for actor in overhead["actors"]] == ["bob"]
        [actor] = overhead["actors"]
        assert actor["extra_joins"] == 1
        assert actor["guide_calls_after_rejoin"] >= 1
        assert actor["calls"] == actor["extra_joins"] + actor["guide_calls_after_rejoin"]
        assert overhead["totals"]["calls"] == actor["calls"]
        assert overhead["totals"]["bytes"] == actor["bytes"]
        assert actor["bytes"]["a2a_bytes_in"] > 0
        assert actor["bytes"]["a2a_bytes_out"] > 0
        # The overhead is a breakout of bob's own a2a wire bytes, not extra
        # bytes invented beside them.
        bob = {agent["name"]: agent for agent in report["agents"]}["bob"]
        assert bob["bytes"]["a2a"]["sent"] >= actor["bytes"]["a2a_bytes_in"]
        assert bob["bytes"]["a2a"]["received"] >= actor["bytes"]["a2a_bytes_out"]
    assert report1["restart_overhead"]["totals"] != report2["restart_overhead"]["totals"] or (
        report1["totals"]["bytes"] != report2["totals"]["bytes"]
    )
