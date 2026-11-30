"""Tests for M4 Step 6b: read-only, payload-free operator timeline (#724)."""

from __future__ import annotations

import asyncio
import json
import os
import queue
import sqlite3
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from agent_hub.database import initialize_database
from agent_hub.merge_gate import Check, CiStatus, GateReport, Mergeable, PrState
from agent_hub.rpc import (
    INVALID_PARAMS,
    NOT_FOUND,
    OPERATOR_HEADER,
    OPERATOR_REQUIRED,
    RpcDispatcher,
)
from agent_hub.signals import TIMELINE_KEY
from agent_hub.store import HubStore, NotFoundError
from agent_hub.timeline import (
    TIMELINE_NOTE_WIDTH,
    TIMELINE_SOURCES,
    UNTRUSTED_LABEL,
    decode_cursor,
    encode_cursor,
    format_timeline_lines,
    format_timeline_record,
    format_untrusted_text,
)
from agent_hub_common import AgentProfile, EventKind, TaskState
from agent_hub_common.clock import to_iso
from conftest import rpc
from timing import LIVENESS_S, FrozenClock, wait_until

HEAD_SHA = "3d1b242" + "a" * 33
MERGED_SHA = "9f8e7d6" + "b" * 33
PR_URL = "https://github.com/RoboNater/robomate/pull/699"
MR_URL = "https://gitlab.example.com/group/sub/robomate/-/merge_requests/42"
OPERATOR_TOKEN = "operator-secret-for-tests"
OPERATOR = {OPERATOR_HEADER: OPERATOR_TOKEN}


@pytest.fixture
def fresh_store(tmp_path: Path, frozen_clock: FrozenClock) -> HubStore:
    db_path = tmp_path / "timeline.db"
    initialize_database(db_path)
    s = HubStore(path=db_path)
    frozen_clock.install(s)
    return s


def _seed_all_sources_same_time(store: HubStore, ts: str) -> str:
    """Seed one row per timeline source at the exact same timestamp `ts`."""
    wf_id = store.start_workflow("Goal text MARKER-GOAL")
    run_id = str(store.get_workflow(wf_id)["run_id"])
    bob = store.register_worker("bob", AgentProfile(harness="codex", model="m1"))
    store.register_worker("charlie", AgentProfile(harness="claude-code", model="m2"))
    task = store.assign_task("bob", "implementer", "Title MARKER-TITLE", "Instr MARKER-INSTR")
    store.record_progress(task.id, "bob", "Progress MARKER-PROGRESS")
    store.log_decision(
        "Decision summary MARKER-DEC-SUMMARY",
        "Decision rationale MARKER-DEC-RATIONALE",
        key="key:MARKER-DEC-KEY",
        actor="alice",
        session="s1",
    )
    store.record_gate_reading(
        PR_URL,
        HEAD_SHA,
        report=GateReport(
            pr_url=PR_URL,
            pr_state=PrState.OPEN,
            expected_head_sha=HEAD_SHA,
            current_head_sha=HEAD_SHA,
            head_matches=True,
            ci=CiStatus.PASS,
            checks=[Check(name="MARKER-GATE-CHECK", bucket="pass", link="")],
            mergeable=Mergeable.CLEAN,
            merge_state_status="CLEAN",
            base_ref="MARKER-GATE-BASEREF",
            base_sha=HEAD_SHA,
            main_sha=HEAD_SHA,
            base_behind_main=False,
            elapsed_s=0.1,
        ),
        elapsed_s=0.1,
    )
    store.request_closeout_reports(run_id, "alice", "s1", timeout_s=60)
    store.submit_closeout_report(
        run_id,
        "bob",
        bob.worker_instance_id,
        "worker",
        {
            "summary": "Closeout MARKER-CLOSEOUT",
            "outstanding_items": [],
            "lessons": ["Lesson MARKER-LESSON"],
            "claims": [],
        },
    )
    store.ask_user(
        "Question MARKER-QUESTION",
        ["Option MARKER-OPTION"],
        actor="alice",
        session="s1",
        waiting_on_task_id=task.id,
    )
    # Pin every table's timestamp to `ts` so all 8 sources share the exact same ts.
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE workflow SET created = ?", (ts,))
        conn.execute("UPDATE event SET ts = ?", (ts,))
        conn.execute("UPDATE task SET created = ?, updated = ?", (ts, ts))
        conn.execute("UPDATE decision SET ts = ?", (ts,))
        conn.execute("UPDATE message SET ts = ?", (ts,))
        conn.execute("UPDATE gate_reading SET ts = ?", (ts,))
        conn.execute("UPDATE operator_question SET asked = ?", (ts,))
        conn.execute("UPDATE agent_closeout_report SET submitted_at = ?", (ts,))
    return run_id


def test_same_time_rows_all_sources_deterministic_order_and_pagination(
    fresh_store: HubStore,
) -> None:
    store = fresh_store
    ts = "2026-11-28T10:00:00.000Z"
    run_id = _seed_all_sources_same_time(store, ts)

    full = store.timeline_page(run_id=run_id, limit=500)
    assert full["has_more"] is False
    assert full["next_cursor"] is None
    items = full["items"]
    sources_present = {item["source"] for item in items}
    assert sources_present == set(TIMELINE_SOURCES)

    keys = [(item["ts"], item["source"], item["row_id"]) for item in items]
    assert keys == sorted(keys)
    assert len(keys) == len(set(keys)), "every row must appear exactly once"

    # Paginate with limit=2 using stable cursor and verify exact equality.
    paged: list[dict[str, Any]] = []
    cursor: str | None = None
    pages = 0
    while True:
        page = store.timeline_page(run_id=run_id, cursor=cursor, limit=2)
        assert len(page["items"]) <= 2
        paged.extend(page["items"])
        pages += 1
        if not page["has_more"]:
            assert page["next_cursor"] is None
            assert isinstance(page["watermarks"], dict)
            break
        assert page["next_cursor"] is not None
        assert page["watermarks"] is None
        cursor = page["next_cursor"]
        assert pages < 100
    assert pages > 1
    assert paged == items


def test_run_scoping_two_runs_hub_scoped_and_no_run(
    fresh_store: HubStore, frozen_clock: FrozenClock
) -> None:
    store = fresh_store
    # Hub-scoped records with no live run: the check-in event is not hub-scoped
    # under #759, but the release is. The worker's join message also has no run.
    store.register_worker("solo", AgentProfile(harness="codex"))
    store.release_agent("solo", actor="alice")

    # Run 1.
    wf1 = store.start_workflow("Run 1 statement")
    run1 = store.get_workflow(wf1)["run_id"]
    store.register_worker("bob", AgentProfile(harness="codex"))
    t1 = store.assign_task("bob", "implementer", "Task 1", "Do 1")
    store.log_decision("Run 1 decision", "Rationale 1", actor="alice", session="s1")
    # Taskless run-attributed message.
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "INSERT INTO message (task_id, workflow_id, context_id, sender, direction,"
            " parts_json, ts) VALUES (NULL, ?, 'ctx-bob', 'bob', 'to_alice', ?, ?)",
            (
                wf1,
                json.dumps(
                    [
                        {
                            "kind": "text",
                            "text": "MARKER-TASKLESS",
                            "metadata": {"hub.kind": "progress"},
                        }
                    ]
                ),
                to_iso(frozen_clock()),
            ),
        )
    store.set_task_state(t1.id, TaskState.CANCELED, "done")
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE workflow SET status = 'done' WHERE id = ?", (wf1,))

    # Move clock backward before Run 2!
    frozen_clock.start -= timedelta(minutes=5)
    wf2 = store.start_workflow("Run 2 statement")
    run2 = store.get_workflow(wf2)["run_id"]
    store.log_decision("Run 2 decision", "Rationale 2", actor="alice", session="s1")

    # Seed true hub-scoped host_paused and no-run decision + event.
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "INSERT INTO event (kind, payload_json, workflow_id, state, ts)"
            " VALUES ('host_paused', ?, NULL, 'queued', ?)",
            (
                json.dumps({"clock_jump_s": 42.0, "shifted_task_leases": 1}),
                to_iso(frozen_clock()),
            ),
        )
        conn.execute(
            "INSERT INTO decision (ts, summary, rationale, key, actor, session, workflow_id)"
            " VALUES (?, 'No-run dec', 'No-run rat', 'no-run-k', 'alice', 's0', NULL)",
            (to_iso(frozen_clock()),),
        )
        conn.execute(
            "INSERT INTO event (kind, payload_json, workflow_id, state, ts)"
            " VALUES ('work_submitted', '{}', NULL, 'acked', ?)",
            (to_iso(frozen_clock()),),
        )

    # The four no-run records are the solo check-in event, the pre-run join
    # message, the decision and the work_submitted event; host_paused and the
    # release are the two hub-scoped ones.
    no_run_count = 4

    # Scoped to run1: only run1 records, plus the exact no-run count.
    page1 = store.timeline_page(run_id=run1, limit=500)
    assert page1["run_id"] == run1
    assert page1["excluded_no_run"] == no_run_count
    assert page1["run_attribution_unavailable"] is True
    assert "excluded_legacy_unscoped" not in page1
    assert "historical_attribution_unavailable" not in page1
    assert all(item["scope"] == "run" and item["run_id"] == run1 for item in page1["items"])
    assert any(item["source"] == "decision" for item in page1["items"])
    assert any(item["source"] == "message" and "task_id" not in item for item in page1["items"])
    assert not any(item["kind"] == "host_paused" for item in page1["items"])

    # Scoped to run2: only run2 records.
    page2 = store.timeline_page(run_id=run2, limit=500)
    assert page2["excluded_no_run"] == no_run_count
    assert all(item["scope"] == "run" and item["run_id"] == run2 for item in page2["items"])

    # Unfiltered view labels hub-scoped and no-run records explicitly.
    all_page = store.timeline_page(limit=500)
    assert all_page["excluded_no_run"] == 0
    assert all_page["run_attribution_unavailable"] is True
    scopes = {item["scope"] for item in all_page["items"]}
    assert scopes == {"run", "hub", "no_run"}

    hub_items = [i for i in all_page["items"] if i["scope"] == "hub"]
    assert len(hub_items) == 2
    assert any(i["kind"] == "host_paused" and i["run_id"] is None for i in hub_items)
    assert any(i["kind"] == "agent_released" and i["run_id"] is None for i in hub_items)
    for item in hub_items:
        assert "[hub]" in format_timeline_record(item, scoped_to_run=False)

    no_run_items = [i for i in all_page["items"] if i["scope"] == "no_run"]
    assert len(no_run_items) == no_run_count
    assert any(i["kind"] == "join" and i["source"] == "message" for i in no_run_items)
    assert any(i["kind"] == EventKind.AGENT_CHECKED_IN.value for i in no_run_items)
    assert any(i["kind"] == EventKind.WORK_SUBMITTED.value for i in no_run_items)
    assert any(i["source"] == "decision" for i in no_run_items)
    for item in no_run_items:
        line = format_timeline_record(item, scoped_to_run=False)
        assert "[no run]" in line
        assert "[legacy-unscoped]" not in line


def _decision_record(ts: str, decision_id: int) -> dict[str, Any]:
    return {
        "ts": ts,
        "source": "decision",
        "row_id": decision_id,
        "kind": "decision",
        "scope": "run",
        "run_id": "20261128_abcdef01",
        "decision_id": decision_id,
        "actor": "alice",
    }


def test_fresh_database_never_reports_records_as_legacy_or_historical(
    fresh_store: HubStore,
) -> None:
    """A no-run decision on a fresh database is `no_run`, never legacy (#759)."""

    store = fresh_store
    store.log_decision("Fresh decision", "Fresh rationale", actor="alice", session="s1")
    wf_id = store.start_workflow("Fresh run")
    run_id = str(store.get_workflow(wf_id)["run_id"])

    scoped = store.timeline_page(run_id=run_id, limit=500)
    assert scoped["excluded_no_run"] == 1
    assert scoped["run_attribution_unavailable"] is True
    assert "excluded_legacy_unscoped" not in scoped
    assert "historical_attribution_unavailable" not in scoped
    rendered = json.dumps(scoped).lower()
    assert "legacy" not in rendered
    assert "historical" not in rendered

    unfiltered = store.timeline_page(limit=500)
    decision_items = [i for i in unfiltered["items"] if i["source"] == "decision"]
    assert len(decision_items) == 1
    assert decision_items[0]["scope"] == "no_run"
    assert decision_items[0]["run_id"] is None
    line = format_timeline_record(decision_items[0], scoped_to_run=False)
    assert "[no run]" in line
    assert "legacy" not in line
    assert "historical" not in line


def test_text_date_lines_one_page() -> None:
    records = [
        _decision_record("2026-11-27T23:59:59.000Z", 1),
        _decision_record("2026-11-28T00:00:00.000Z", 2),
        _decision_record("2026-11-28T12:00:00.000Z", 3),
        _decision_record("2026-12-01T08:00:00.000Z", 4),
        # A backward clock step prints the earlier date again.
        _decision_record("2026-11-29T07:00:00.000Z", 5),
        _decision_record("2026-11-29T09:00:00.000Z", 6),
    ]

    lines, last_date = format_timeline_lines(records)

    assert [line for line in lines if line.startswith("-- ")] == [
        "-- 2026-11-27 (UTC) --",
        "-- 2026-11-28 (UTC) --",
        "-- 2026-12-01 (UTC) --",
        "-- 2026-11-29 (UTC) --",
    ]
    assert lines[0] == "-- 2026-11-27 (UTC) --"
    assert lines[1].startswith("23:59:59 ")
    assert lines[2] == "-- 2026-11-28 (UTC) --"
    # Same-date rows have no date line between them.
    assert lines[3].startswith("00:00:00 ")
    assert lines[4].startswith("12:00:00 ")
    assert lines[-1].startswith("09:00:00 ")
    assert last_date == "2026-11-29"


def test_text_date_lines_follow_carry_date_across_pages_and_holds() -> None:
    page1 = [
        _decision_record("2026-11-28T23:59:58.000Z", 1),
        _decision_record("2026-11-28T23:59:59.000Z", 2),
        _decision_record("2026-11-29T00:00:00.000Z", 3),
    ]
    lines1, last_date = format_timeline_lines(page1)
    assert lines1[0] == "-- 2026-11-28 (UTC) --"
    assert lines1[-2] == "-- 2026-11-29 (UTC) --"
    assert lines1[-1].startswith("00:00:00 ")

    # A new page that starts on the last printed date prints no duplicate line.
    page2 = [_decision_record("2026-11-29T00:00:01.000Z", 4)]
    lines2, last_date = format_timeline_lines(page2, previous_date=last_date)
    assert lines2 == [format_timeline_record(page2[0])]
    assert last_date == "2026-11-29"

    # A backward clock step delivered after a hold prints the earlier date again.
    page3 = [_decision_record("2026-11-28T22:00:00.000Z", 5)]
    lines3, last_date = format_timeline_lines(page3, previous_date=last_date)
    assert lines3[0] == "-- 2026-11-28 (UTC) --"
    assert lines3[1].startswith("22:00:00 ")
    assert last_date == "2026-11-28"


def test_task_snapshot_as_of_shows_date_only_when_it_differs(
    fresh_store: HubStore, frozen_clock: FrozenClock
) -> None:
    store = fresh_store
    frozen_clock.start = datetime(2026, 11, 28, 23, 50, 0, tzinfo=UTC)
    frozen_clock.elapsed = 0.0
    wf_id = store.start_workflow("As-of statement")
    run_id = str(store.get_workflow(wf_id)["run_id"])
    store.register_worker("bob", AgentProfile(harness="codex"))
    task = store.assign_task("bob", "implementer", "Task", "Instr")

    def task_line() -> str:
        page = store.timeline_page(run_id=run_id, limit=500)
        item = next(i for i in page["items"] if i["source"] == "task")
        return format_timeline_record(item, scoped_to_run=True)

    assert "as_of=23:50:00" in task_line()

    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE task SET updated = ? WHERE id = ?",
            ("2026-11-29T00:40:00.000Z", task.id),
        )
    assert "as_of=2026-11-29T00:40:00Z" in task_line()


def test_unparseable_timestamp_prints_no_date_line_or_raw_text(
    fresh_store: HubStore,
) -> None:
    store = fresh_store
    wf_id = store.start_workflow("Bad timestamp")
    run_id = str(store.get_workflow(wf_id)["run_id"])
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "INSERT INTO decision (ts, summary, rationale, key, actor, session, workflow_id)"
            " VALUES (?, 'Bad dec', 'Bad rat', NULL, 'alice', 's1', ?)",
            ("not-a-timestamp", wf_id),
        )

    page = store.timeline_page(run_id=run_id, limit=500)
    item = next(i for i in page["items"] if i["source"] == "decision")
    line = format_timeline_record(item, scoped_to_run=True)
    assert line.startswith("??:??:?? ")
    assert "not-a-timestamp" not in line
    lines, last_date = format_timeline_lines([item], scoped_to_run=True)
    assert lines == [line]
    assert last_date is None

    # Non-ASCII digits are not validated digits, so they cannot reach a date line.
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE decision SET ts = ? WHERE summary = 'Bad dec'",
            ("\u0662\u0660\u0662\u0666-\u0661\u0661-\u0662\u0668T10:00:00.000Z",),
        )
    page = store.timeline_page(run_id=run_id, limit=500)
    item = next(i for i in page["items"] if i["source"] == "decision")
    line = format_timeline_record(item, scoped_to_run=True)
    assert line.startswith("??:??:?? ")
    lines, last_date = format_timeline_lines([item], scoped_to_run=True)
    assert lines == [line]
    assert last_date is None


def test_payload_exclusion_default_and_notes_opt_in_text_and_json(
    fresh_store: HubStore,
) -> None:
    store = fresh_store
    wf_id = store.start_workflow("Goal MARKER-GOAL")
    run_id = str(store.get_workflow(wf_id)["run_id"])
    bob = store.register_worker("bob", AgentProfile(harness="codex"))
    store.register_worker("charlie", AgentProfile(harness="claude-code"))

    long_title = "Task title MARKER-TITLE\x1b[31m\nline2\r\u202e " + ("T" * 180)
    long_note = "Progress note MARKER-NOTE\x1b[32m\nline2\r\u202e " + ("N" * 180)
    task = store.assign_task("bob", "implementer", long_title, "Instr MARKER-INSTR")
    store.record_progress(task.id, "bob", long_note)
    store.submit_result(
        task.id,
        "bob",
        {
            "outcome": "completed",
            "pr_url": PR_URL,
            "head_sha": HEAD_SHA,
            "summary": "Result summary MARKER-RESULT-SUMMARY",
        },
    )
    rev = store.assign_task(
        "charlie",
        "reviewer",
        "Review MARKER-REV-TITLE",
        "Rev instr MARKER-REV-INSTR",
        pr_head_sha=HEAD_SHA,
    )
    store.submit_result(
        rev.id,
        "charlie",
        {
            "verdict": "changes_requested",
            "pr_url": PR_URL,
            "reviewed_head_sha": HEAD_SHA,
            "blocking_findings": [{"id": "r1-1", "text": "Finding MARKER-FINDING"}],
            "summary": "Review summary MARKER-REV-SUMMARY",
        },
    )
    store.log_decision(
        "Dec summary MARKER-DEC-SUMMARY",
        "Dec rationale MARKER-DEC-RATIONALE",
        key="k:MARKER-DEC-KEY",
        actor="alice",
        session="s1",
    )
    store.request_closeout_reports(run_id, "alice", "s1", timeout_s=60)
    store.submit_closeout_report(
        run_id,
        "bob",
        bob.worker_instance_id,
        "worker",
        {
            "summary": "Closeout MARKER-CLOSEOUT-SUMMARY",
            "outstanding_items": [
                {"summary": "Item MARKER-CLOSEOUT-ITEM", "reason": "MARKER-CLOSEOUT-REASON"}
            ],
            "lessons": ["Lesson MARKER-CLOSEOUT-LESSON"],
            "claims": [],
        },
    )
    qid = store.ask_user(
        "Op question MARKER-OP-QUESTION",
        ["Option MARKER-OP-OPTION"],
        actor="alice",
        session="s1",
    )
    store.answer_operator_question(qid, "Op answer MARKER-OP-ANSWER")
    store.record_gate_reading(
        PR_URL,
        HEAD_SHA,
        report=GateReport(
            pr_url=PR_URL,
            pr_state=PrState.OPEN,
            expected_head_sha=HEAD_SHA,
            current_head_sha=HEAD_SHA,
            head_matches=True,
            ci=CiStatus.PASS,
            checks=[Check(name="Check MARKER-GATE-CHECK", bucket="pass", link="")],
            mergeable=Mergeable.CLEAN,
            merge_state_status="CLEAN",
            base_ref="MARKER-GATE-BASEREF",
            base_sha=HEAD_SHA,
            main_sha=HEAD_SHA,
            base_behind_main=False,
            elapsed_s=0.1,
        ),
        elapsed_s=0.1,
    )
    # Seed a withdrawn operator question with a withdrawal_reason marker.
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "INSERT INTO operator_question (workflow_id, asked, actor, question, withdrawn,"
            " withdrawn_by, withdrawal_reason, settling_event_id)"
            " VALUES (?, '2026-11-28T10:05:00.000Z', 'alice', 'MARKER-WITHDRAWN-Q',"
            " '2026-11-28T10:06:00.000Z', 'alice', 'MARKER-WITHDRAWN-REASON', 1)",
            (wf_id,),
        )

    always_excluded = [
        "MARKER-GOAL",
        "MARKER-INSTR",
        "MARKER-REV-INSTR",
        "MARKER-RESULT-SUMMARY",
        "MARKER-FINDING",
        "MARKER-REV-SUMMARY",
        "MARKER-DEC-SUMMARY",
        "MARKER-DEC-RATIONALE",
        "MARKER-DEC-KEY",
        "MARKER-OP-QUESTION",
        "MARKER-OP-OPTION",
        "MARKER-OP-ANSWER",
        "MARKER-GATE-CHECK",
        "MARKER-GATE-BASEREF",
        "MARKER-CLOSEOUT-SUMMARY",
        "MARKER-CLOSEOUT-ITEM",
        "MARKER-CLOSEOUT-REASON",
        "MARKER-CLOSEOUT-LESSON",
        "MARKER-WITHDRAWN-Q",
        "MARKER-WITHDRAWN-REASON",
    ]

    # 1. Default (notes=False): ALL markers including title and progress note stay absent.
    default_page = store.timeline_page(run_id=run_id, limit=500, notes=False)
    default_json = json.dumps(default_page)
    default_text = "\n".join(
        format_timeline_record(item, scoped_to_run=True) for item in default_page["items"]
    )
    for marker in (*always_excluded, "MARKER-TITLE", "MARKER-REV-TITLE", "MARKER-NOTE"):
        assert marker not in default_json, f"{marker} leaked into default JSON"
        assert marker not in default_text, f"{marker} leaked into default text"
    assert all("untrusted" not in item for item in default_page["items"])

    # 2. Opt-in (notes=True): only task_progress notes and task titles appear, inert & bounded.
    notes_page = store.timeline_page(run_id=run_id, limit=500, notes=True)
    notes_json = json.dumps(notes_page)
    notes_lines = [format_timeline_record(item, scoped_to_run=True) for item in notes_page["items"]]
    notes_text = "\n".join(notes_lines)
    for marker in always_excluded:
        assert marker not in notes_json, f"{marker} leaked into --notes JSON"
        assert marker not in notes_text, f"{marker} leaked into --notes text"

    untrusted_items = [item for item in notes_page["items"] if "untrusted" in item]
    assert len(untrusted_items) == 3  # 2 tasks + 1 task_progress event
    for item in untrusted_items:
        # Never on message records!
        assert item["source"] in ("task", "event")
        if item["source"] == "event":
            assert item["kind"] == EventKind.TASK_PROGRESS.value
            assert item["untrusted"]["kind"] == "progress_note"
        else:
            assert item["untrusted"]["kind"] == "task_title"
        assert item["untrusted"]["label"] == UNTRUSTED_LABEL
        txt = item["untrusted"]["text"]
        assert len(txt) <= TIMELINE_NOTE_WIDTH
        assert "\n" not in txt and "\r" not in txt and "\x1b" not in txt and "\u202e" not in txt
        # Never among typed fields.
        typed_only = {k: v for k, v in item.items() if k != "untrusted"}
        assert "MARKER-TITLE" not in json.dumps(typed_only)
        assert "MARKER-NOTE" not in json.dumps(typed_only)

    # Check exact escaping and truncation for the long title and long note.
    progress_item = next(i for i in untrusted_items if i["source"] == "event")
    assert progress_item["untrusted"]["text"] == format_untrusted_text(long_note)
    assert progress_item["untrusted"]["text"].endswith("...")
    assert r"\u001b[32m\u000aline2\u000d\u202e" in progress_item["untrusted"]["text"]
    assert len(progress_item["untrusted"]["text"]) == TIMELINE_NOTE_WIDTH

    progress_line = format_timeline_record(progress_item, scoped_to_run=True)
    assert "\n" not in progress_line and "\x1b" not in progress_line
    assert f"{UNTRUSTED_LABEL}: {progress_item['untrusted']['text']}" in progress_line

    # Verify withdrawn question metadata is distinct from answered.
    q_items = [i for i in default_page["items"] if i["source"] == "operator_question"]
    by_state = {i["state"]: i for i in q_items}
    assert set(by_state.keys()) == {"answered", "withdrawn"}
    assert "answered_at" in by_state["answered"] and "withdrawn_at" not in by_state["answered"]
    assert by_state["withdrawn"]["withdrawn_by"] == "alice"
    assert by_state["withdrawn"]["settling_event_id"] == 1
    assert "answered_at" not in by_state["withdrawn"]
    assert "answered_by" not in by_state["withdrawn"]


def test_readable_lifecycle_rows_and_unknown_labels(fresh_store: HubStore) -> None:
    store = fresh_store
    wf_id = store.start_workflow("Ship #699")
    run_id = store.get_workflow(wf_id)["run_id"]
    store.register_worker("bob", AgentProfile(harness="codex"))
    store.register_worker("charlie", AgentProfile(harness="claude-code"))

    impl = store.assign_task("bob", "implementer", "Implement #699", "Code it")
    store.submit_result(
        impl.id,
        "bob",
        {
            "outcome": "completed",
            "pr_url": PR_URL,
            "head_sha": HEAD_SHA,
            "summary": "Done",
        },
    )
    rev = store.assign_task("charlie", "reviewer", "Review #699", "Review it", pr_head_sha=HEAD_SHA)
    store.submit_result(
        rev.id,
        "charlie",
        {
            "verdict": "approved",
            "pr_url": PR_URL,
            "reviewed_head_sha": HEAD_SHA,
            "summary": "LGTM",
        },
    )
    store.release_agent("bob", actor="alice")
    store.release_agent("charlie", actor="alice")

    page = store.timeline_page(run_id=run_id, limit=500)
    lines = [format_timeline_record(item, scoped_to_run=True) for item in page["items"]]
    joined = "\n".join(lines)

    assert f"run {run_id} created" in joined
    assert "event agent_checked_in agent=bob" in joined
    assert "implementer bob task assigned" in joined
    assert "implementer bob task completed" in joined
    assert "reviewer charlie task assigned" in joined
    assert "reviewer charlie task completed verdict=approved PR #699 @ 3d1b242" in joined
    assert "event agent_released agent=bob by=alice" in joined
    assert "event agent_released agent=charlie by=alice" in joined

    # Corrupted/unknown labels and control characters in identifiers get fixed "unknown".
    fake_record = {
        "ts": "2026-11-28T07:39:44.000Z",
        "source": "event",
        "row_id": 999,
        "kind": "unknown",
        "scope": "hub",
        "run_id": None,
        "state": "unknown",
    }
    assert format_timeline_record(fake_record) == "07:39:44 [hub] event unknown state=unknown"

    # Inject a corrupted message kind and bad sender with control chars directly in DB.
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "INSERT INTO message (task_id, workflow_id, context_id, sender, direction,"
            " parts_json, ts) VALUES (NULL, ?, 'ctx', 'bad\x1bsender name', 'to_alice', ?, ?)",
            (
                wf_id,
                json.dumps(
                    [{"kind": "text", "text": "raw", "metadata": {"hub.kind": "not_a_kind"}}]
                ),
                "2026-11-28T07:40:00.000Z",
            ),
        )
    page2 = store.timeline_page(run_id=run_id, limit=500)
    bad_msg = [i for i in page2["items"] if i["source"] == "message" and i["kind"] == "unknown"]
    assert len(bad_msg) == 1
    assert bad_msg[0]["sender"] == "unknown"


def test_task_and_workflow_rows_separate_created_from_current_snapshot(
    fresh_store: HubStore, frozen_clock: FrozenClock
) -> None:
    """Task and workflow rows render creation/assignment at created, current state as snapshot."""
    store = fresh_store
    frozen_clock.start = datetime(2026, 11, 28, 7, 0, 0, tzinfo=UTC)
    frozen_clock.elapsed = 0.0

    wf_id = store.start_workflow("Ship #699")
    run_id = str(store.get_workflow(wf_id)["run_id"])
    store.register_worker("bob", AgentProfile(harness="codex"))
    store.register_worker("charlie", AgentProfile(harness="claude-code"))

    frozen_clock.advance(5 * 60)  # 07:05:00
    impl = store.assign_task("bob", "implementer", "Implement #699", "Code it")
    frozen_clock.advance(15 * 60)  # 07:20:00
    store.submit_result(
        impl.id,
        "bob",
        {
            "outcome": "completed",
            "pr_url": PR_URL,
            "head_sha": HEAD_SHA,
            "summary": "Done",
        },
    )

    frozen_clock.advance(5 * 60)  # 07:25:00
    rev = store.assign_task("charlie", "reviewer", "Review #699", "Review it", pr_head_sha=HEAD_SHA)
    frozen_clock.advance(14 * 60 + 44)  # 07:39:44
    store.submit_result(
        rev.id,
        "charlie",
        {
            "verdict": "approved",
            "pr_url": PR_URL,
            "reviewed_head_sha": HEAD_SHA,
            "summary": "LGTM",
        },
    )
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE workflow SET status = 'done', pr_url = ?, delivery_merged_sha = ? WHERE id = ?",
            (PR_URL, MERGED_SHA, wf_id),
        )

    page = store.timeline_page(run_id=run_id, limit=500)
    items = page["items"]

    # JSON: workflow and task rows keep creation timestamp and put mutable state in `snapshot`.
    wf_item = next(i for i in items if i["source"] == "workflow")
    assert wf_item["ts"] == "2026-11-28T07:00:00.000Z"
    assert "status" not in wf_item
    assert wf_item["snapshot"]["status"] == "done"
    assert wf_item["snapshot"]["pr_url"] == PR_URL
    assert wf_item["snapshot"]["delivery_merged_sha"] == MERGED_SHA

    rev_task_item = next(i for i in items if i["source"] == "task" and i["task_id"] == rev.id)
    assert rev_task_item["ts"] == "2026-11-28T07:25:00.000Z"
    assert "state" not in rev_task_item
    assert "verdict" not in rev_task_item
    assert rev_task_item["pr_head_sha"] == HEAD_SHA
    assert rev_task_item["snapshot"] == {
        "state": "completed",
        "as_of": "2026-11-28T07:39:44.000Z",
        "verdict": "approved",
        "pr_url": PR_URL,
        "head_sha": HEAD_SHA,
    }

    # Text: 07:25:00 shows task assigned + snapshot; 07:39:44 shows the completion event.
    lines = [format_timeline_record(i, scoped_to_run=True) for i in items]
    wf_line = next(line for line in lines if f"run {run_id}" in line)
    assert wf_line == (
        f"07:00:00 run {run_id} created [snapshot: status=done PR #699 @ {MERGED_SHA[:7]}]"
    )

    rev_assign_line = next(
        line for line in lines if f"task={rev.id[:8]}" in line and "reviewer charlie" in line
    )
    assert rev_assign_line == (
        f"07:25:00 reviewer charlie task assigned task={rev.id[:8]} @ 3d1b242"
        " [snapshot: state=completed as_of=07:39:44 verdict=approved PR #699 @ 3d1b242]"
    )
    assert "07:25:00 reviewer charlie task completed" not in "\n".join(lines)

    rev_done_line = "07:39:44 reviewer charlie task completed verdict=approved PR #699 @ 3d1b242"
    assert rev_done_line in lines
    assert lines.index(wf_line) < lines.index(rev_assign_line) < lines.index(rev_done_line)


@pytest.mark.asyncio
async def test_follow_watermarks_backward_clock_reconnect_and_readonly(
    fresh_store: HubStore, frozen_clock: FrozenClock
) -> None:
    store = fresh_store
    wf_id = store.start_workflow("Follow test")
    run_id = store.get_workflow(wf_id)["run_id"]
    store.register_worker("bob", AgentProfile(harness="codex"))

    # Snapshot event state before timeline reads and follow.
    def event_states() -> list[tuple[int, str, int, str | None, str | None]]:
        with sqlite3.connect(store.path) as conn:
            return [
                (int(r[0]), str(r[1]), int(r[2]), r[3], r[4])
                for r in conn.execute(
                    "SELECT id, state, delivery_attempts, delivered_at, acked_at"
                    " FROM event ORDER BY id"
                ).fetchall()
            ]

    before_events = event_states()

    initial = store.timeline_page(run_id=run_id, limit=500)
    assert initial["has_more"] is False
    watermarks = initial["watermarks"]

    # Bounded hold with no new rows returns empty cleanly and mutates nothing.
    empty = await store.wait_for_timeline(run_id=run_id, after_watermarks=watermarks, wait_s=0.05)
    assert empty["items"] == []
    assert empty["watermarks"] == watermarks
    assert event_states() == before_events

    # Start a live follow hold, wait for subscription, then step clock BACKWARD and insert 3 rows.
    async def writer() -> None:
        await wait_until(
            lambda: store.signals.waiting(TIMELINE_KEY) > 0, "timeline follower subscribed"
        )
        frozen_clock.start -= timedelta(hours=1)
        store.log_decision("Backward 1", "r1", actor="alice", session="s1")
        frozen_clock.start -= timedelta(minutes=1)
        store.log_decision("Backward 2", "r2", actor="alice", session="s1")
        frozen_clock.start -= timedelta(minutes=1)
        store.log_decision("Backward 3", "r3", actor="alice", session="s1")

    writer_task = asyncio.create_task(writer())
    # Use limit=2 to test bounded multi-page catch-up under backward timestamps!
    batch1 = await store.wait_for_timeline(
        run_id=run_id, after_watermarks=watermarks, limit=2, wait_s=LIVENESS_S
    )
    await writer_task

    assert len(batch1["items"]) >= 1
    seen_ids = {(i["source"], i["row_id"]) for i in batch1["items"]}
    wm = batch1["watermarks"]

    # Reconnect / drain remaining rows using saved watermarks.
    for _ in range(5):
        nxt = store.timeline_page(run_id=run_id, after_watermarks=wm, limit=2)
        for item in nxt["items"]:
            key = (item["source"], item["row_id"])
            assert key not in seen_ids, f"duplicate item on reconnect: {key}"
            seen_ids.add(key)
        wm = nxt["watermarks"]
        if not nxt["has_more"] and len(seen_ids) == 3:
            break

    assert len(seen_ids) == 3
    assert all(src == "decision" for src, _ in seen_ids)
    # Still zero event ack/lease/expiry mutation!
    assert event_states() == before_events


def test_cursor_and_input_validation(hub_store: HubStore) -> None:
    good = encode_cursor("2026-11-28T10:00:00.000Z", "event", 7)
    assert decode_cursor(good) == ("2026-11-28T10:00:00.000Z", "event", 7)

    for bad in (
        "",
        "not-base64!!!",
        "e30=",
        encode_cursor("2026-11-28T10:00:00.000Z", "event", 1) + "A",
    ):
        with pytest.raises(ValueError, match="invalid timeline cursor"):
            decode_cursor(bad)

    with pytest.raises(ValueError, match="invalid run ID"):
        hub_store.timeline_page(run_id="../etc/passwd")
    with pytest.raises(NotFoundError, match="unknown run"):
        hub_store.timeline_page(run_id="20260101_deadbeef")
    with pytest.raises(ValueError, match="limit"):
        hub_store.timeline_page(limit=0)
    with pytest.raises(ValueError, match="limit"):
        hub_store.timeline_page(limit=501)
    with pytest.raises(ValueError, match="watermark"):
        hub_store.timeline_page(after_watermarks={"bogus": 1})
    with pytest.raises(ValueError, match="either cursor or after_watermarks"):
        hub_store.timeline_page(cursor=good, after_watermarks={"event": 0})


@pytest.mark.asyncio
async def test_hub_timeline_rpc_auth_and_validation(
    app: Any, client: httpx.AsyncClient, hub_store: HubStore
) -> None:
    cast(RpcDispatcher, app.state.rpc).operator_token = OPERATOR_TOKEN
    wf_id = hub_store.start_workflow("RPC test")
    run_id = hub_store.get_workflow(wf_id)["run_id"]

    # Missing or wrong operator token is refused.
    no_op = await client.post("/rpc", json=rpc("hub.timeline", {}))
    assert no_op.json()["error"]["code"] == OPERATOR_REQUIRED
    wrong_op = await client.post(
        "/rpc", json=rpc("hub.timeline", {}), headers={OPERATOR_HEADER: "wrong"}
    )
    assert wrong_op.json()["error"]["code"] == OPERATOR_REQUIRED

    # Valid operator call succeeds.
    ok = await client.post(
        "/rpc", json=rpc("hub.timeline", {"run_id": run_id, "limit": 10}), headers=OPERATOR
    )
    body = ok.json()
    assert "result" in body, body
    assert body["result"]["run_id"] == run_id
    assert len(body["result"]["items"]) >= 1

    # Invalid cursor, run_id, unknown run, wait_s without watermarks.
    bad_cursor = await client.post(
        "/rpc", json=rpc("hub.timeline", {"cursor": "bad"}), headers=OPERATOR
    )
    assert bad_cursor.json()["error"]["code"] == INVALID_PARAMS

    bad_run = await client.post(
        "/rpc", json=rpc("hub.timeline", {"run_id": "bad"}), headers=OPERATOR
    )
    assert bad_run.json()["error"]["code"] == INVALID_PARAMS

    missing_run = await client.post(
        "/rpc", json=rpc("hub.timeline", {"run_id": "20260101_deadbeef"}), headers=OPERATOR
    )
    assert missing_run.json()["error"]["code"] == NOT_FOUND

    bad_wait = await client.post(
        "/rpc", json=rpc("hub.timeline", {"wait_s": 1.0}), headers=OPERATOR
    )
    assert bad_wait.json()["error"]["code"] == INVALID_PARAMS


def test_cli_log_timeline_flags_against_pytest_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise bare `robomate log`, `--timeline`, `--run`, `--notes`, `--json`, `--limit`."""
    from test_cli import (
        CLI,
        CLI_COMMAND_TIMEOUT_S,
        _rpc_as_alice,
        _run_cli,
        await_hub,
        hub_state,
        hub_token,
        start,
    )

    # Build a minimal local git repo with origin/HEAD for an isolated pytest hub.
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/RoboNater/robomate.git"],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        cwd=repo,
        check=True,
    )

    state_home = tmp_path / "xdg-state"
    config_home = tmp_path / "xdg-config"
    op_token = tmp_path / "operator-token"
    env = {
        **os.environ,
        "XDG_STATE_HOME": str(state_home),
        "XDG_CONFIG_HOME": str(config_home),
        "LOCALAPPDATA": str(state_home),
        "APPDATA": str(config_home),
        "ROBOMATE_OPERATOR_TOKEN_FILE": str(op_token),
    }
    for key in list(env):
        if key in (
            "ROBOMATE_HUB_URL",
            "ROBOMATE_HUB_ID",
            "ROBOMATE_TOKEN",
            "ROBOMATE_TOKEN_FILE",
            "ROBOMATE_LAUNCH_HUB_CHECKOUT",
            "AGENT_NAME",
            "OPENCODE_CONFIG_CONTENT",
        ) or key.startswith("HUB_"):
            env.pop(key, None)

    process = start(repo, env)
    try:
        info = await_hub(repo, process)
        store = HubStore(hub_state(repo) / "hub.db")
        wf_id = store.start_workflow("Address #699 MARKER-CLI-GOAL", source="submit:issue")
        run_id = store.get_workflow(wf_id)["run_id"]
        store.register_worker("bob", AgentProfile(harness="codex"))
        store.register_worker("charlie", AgentProfile(harness="claude-code"))
        t1 = store.assign_task("bob", "implementer", "Impl MARKER-CLI-TITLE", "MARKER-CLI-INSTR")
        store.record_progress(t1.id, "bob", "Prog MARKER-CLI-NOTE\x1b[31m\nnext")
        store.submit_result(
            t1.id,
            "bob",
            {
                "outcome": "completed",
                "pr_url": PR_URL,
                "head_sha": HEAD_SHA,
                "summary": "MARKER-CLI-SUM",
            },
        )
        t2 = store.assign_task(
            "charlie",
            "reviewer",
            "Rev MARKER-CLI-RTITLE",
            "MARKER-CLI-RINSTR",
            pr_head_sha=HEAD_SHA,
        )
        store.submit_result(
            t2.id,
            "charlie",
            {
                "verdict": "approved",
                "pr_url": PR_URL,
                "reviewed_head_sha": HEAD_SHA,
                "summary": "MARKER-CLI-RSUM",
            },
        )
        store.release_agent("bob", actor="alice")

        # One record with no run exercises the neutral `--run` exclusion notice
        # in both the one-page and --follow paths.
        with sqlite3.connect(store.path) as conn:
            conn.execute(
                "INSERT INTO decision (ts, summary, rationale, key, actor, session, workflow_id)"
                " VALUES ('2020-01-01T00:00:05.000Z', 'No run decision',"
                " 'No run rationale', NULL, 'alice', 's1', NULL)"
            )
        notice = (
            "Note: 1 record(s) with no run excluded"
            " (some may belong to a run that was never recorded)."
        )

        def run_log(*args: str) -> subprocess.CompletedProcess[str]:
            return _run_cli([CLI, "log", *args], cwd=repo, env=env, capture_output=True)

        # Bare `robomate log` uses the same safe view as `--timeline`.
        bare = run_log("--run", run_id)
        timeline = run_log("--timeline", "--run", run_id)
        assert bare.returncode == 0, bare.stderr
        assert timeline.returncode == 0, timeline.stderr
        assert bare.stdout == timeline.stdout
        first_line = bare.stdout.splitlines()[0]
        assert first_line.startswith("-- ")
        assert first_line.endswith(" (UTC) --")
        assert bare.stdout.splitlines()[-1] == notice
        assert "reviewer charlie task completed verdict=approved PR #699 @ 3d1b242" in bare.stdout
        assert "event agent_released agent=bob by=alice" in bare.stdout
        for hidden in (
            "MARKER-CLI-GOAL",
            "MARKER-CLI-TITLE",
            "MARKER-CLI-NOTE",
            "MARKER-CLI-INSTR",
            "MARKER-CLI-SUM",
            "MARKER-CLI-RSUM",
        ):
            assert hidden not in bare.stdout

        # Opt-in `--notes` includes escaped, labelled title and progress note, still excludes rest.
        with_notes = run_log("--timeline", "--notes", "--run", run_id)
        assert with_notes.returncode == 0, with_notes.stderr
        assert f"{UNTRUSTED_LABEL}: Impl MARKER-CLI-TITLE" in with_notes.stdout
        assert rf"{UNTRUSTED_LABEL}: Prog MARKER-CLI-NOTE\u001b[31m\u000anext" in with_notes.stdout
        for hidden in ("MARKER-CLI-GOAL", "MARKER-CLI-INSTR", "MARKER-CLI-SUM", "MARKER-CLI-RSUM"):
            assert hidden not in with_notes.stdout

        # `--json` produces valid JSON; `--limit 2` bounds output and provides next_cursor.
        as_json = run_log("--timeline", "--run", run_id, "--json", "--limit", "2")
        assert as_json.returncode == 0, as_json.stderr
        parsed = json.loads(as_json.stdout)
        assert parsed["run_id"] == run_id
        assert len(parsed["items"]) == 2
        assert parsed["has_more"] is True
        assert isinstance(parsed["next_cursor"], str)
        assert parsed["excluded_no_run"] == 1
        assert not any(line.startswith("-- ") for line in as_json.stdout.splitlines())

        # `--notes --json` carries untrusted object with escaped single-line text.
        notes_json = run_log("--timeline", "--notes", "--run", run_id, "--json")
        assert notes_json.returncode == 0, notes_json.stderr
        parsed_notes = json.loads(notes_json.stdout)
        untrusted_objs = [i["untrusted"] for i in parsed_notes["items"] if "untrusted" in i]
        assert any(
            u["kind"] == "progress_note" and r"\u001b[31m\u000a" in u["text"]
            for u in untrusted_objs
        )
        assert any(
            u["kind"] == "task_title" and "MARKER-CLI-TITLE" in u["text"] for u in untrusted_objs
        )

        # `--hub` selection works from outside the repo checkout.
        by_hub = _run_cli(
            [CLI, "log", "--timeline", "--run", run_id, "--hub", str(info["hub_id"])],
            cwd=tmp_path,
            env=env,
            capture_output=True,
        )
        assert by_hub.returncode == 0, by_hub.stderr
        assert by_hub.stdout == bare.stdout

        # Invalid cursor and unknown run fail with exit code 1.
        bad_cur = run_log("--cursor", "not-valid")
        assert bad_cur.returncode == 1
        unknown = run_log("--run", "19990101_deadbeef")
        assert unknown.returncode == 1

        # `--follow` streams initial records, receives a new record written after
        # catch-up via a bounded UTF-8 reader, and stops cleanly on terminate.
        initial_count = len(parsed_notes["items"])
        follow_proc = subprocess.Popen(
            [CLI, "log", "--timeline", "--follow", "--run", run_id, "--json"],
            cwd=repo,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        lines_q: queue.Queue[str] = queue.Queue()

        def _pump_stdout() -> None:
            assert follow_proc.stdout is not None
            for raw_line in follow_proc.stdout:
                lines_q.put(raw_line)

        reader = threading.Thread(target=_pump_stdout, daemon=True)
        reader.start()
        try:
            for _ in range(initial_count):
                line = lines_q.get(timeout=LIVENESS_S)
                assert json.loads(line)["run_id"] == run_id
            # Write a new decision through the live hub RPC so it wakes TIMELINE_KEY.
            dec_resp = _rpc_as_alice(
                str(info["url"]),
                hub_token(repo).read_text(encoding="utf-8").strip(),
                "log_decision",
                summary="Follow live decision",
                rationale="Verify live follow delivery",
            )
            assert "result" in dec_resp, dec_resp
            live_line = lines_q.get(timeout=LIVENESS_S)
            live_rec = json.loads(live_line)
            assert live_rec["source"] == "decision"
            assert live_rec["run_id"] == run_id
        finally:
            follow_proc.terminate()
            follow_proc.wait(timeout=CLI_COMMAND_TIMEOUT_S)
            reader.join(timeout=CLI_COMMAND_TIMEOUT_S)

        # Text `--follow` carries the last printed date from catch-up into the
        # watermark hold: a new row on that same date must print no date line.
        hold_follow = subprocess.Popen(
            [CLI, "log", "--timeline", "--follow", "--run", run_id],
            cwd=repo,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        hold_q: queue.Queue[str] = queue.Queue()

        def _pump_hold_stdout() -> None:
            assert hold_follow.stdout is not None
            for raw_line in hold_follow.stdout:
                hold_q.put(raw_line)

        hold_reader = threading.Thread(target=_pump_hold_stdout, daemon=True)
        hold_reader.start()
        try:
            catchup: list[str] = []
            while True:
                line = hold_q.get(timeout=LIVENESS_S).rstrip("\n")
                catchup.append(line)
                if line.startswith("Note: "):
                    break
            assert catchup[-1] == notice
            assert catchup[0].startswith("-- ")
            date_headers = [line for line in catchup if line.startswith("-- ")]
            assert date_headers
            last_date = date_headers[-1].split()[1]
            with sqlite3.connect(store.path) as conn:
                conn.execute(
                    "INSERT INTO decision (ts, summary, rationale, key, actor, session,"
                    " workflow_id) VALUES (?, 'Hold decision', 'Hold rationale', NULL,"
                    " 'alice', 's1', ?)",
                    (f"{last_date}T12:00:00.000Z", wf_id),
                )
            # The hold poll times out after _TIMELINE_FOLLOW_WAIT_S (15 s).
            hold_line = hold_q.get(timeout=LIVENESS_S).rstrip("\n")
            assert not hold_line.startswith("-- ")
            assert hold_line.startswith("12:00:00 decision ")
        finally:
            hold_follow.terminate()
            hold_follow.wait(timeout=CLI_COMMAND_TIMEOUT_S)
            hold_reader.join(timeout=CLI_COMMAND_TIMEOUT_S)

        # Text `--follow` prints UTC date lines and carries the last printed date
        # across pages. Seed a queued second run with fixed dates so 2020-01-01
        # spans a page boundary under `--limit 2`.
        wf2 = store.start_workflow("Follow date lines")
        run2 = store.get_workflow(wf2)["run_id"]
        with sqlite3.connect(store.path) as conn:
            conn.execute(
                "UPDATE workflow SET created = ? WHERE id = ?",
                ("2020-01-01T00:00:00.000Z", wf2),
            )
            for index, ts in enumerate(
                (
                    "2020-01-01T00:00:10.000Z",
                    "2020-01-01T00:00:20.000Z",
                    "2020-01-02T00:00:30.000Z",
                    "2021-03-04T00:00:40.000Z",
                ),
                start=1,
            ):
                conn.execute(
                    "INSERT INTO decision (ts, summary, rationale, key, actor, session,"
                    " workflow_id) VALUES (?, ?, 'Fixed rationale', NULL, 'alice', 's1', ?)",
                    (ts, f"Fixed decision {index}", wf2),
                )

        date_follow = subprocess.Popen(
            [CLI, "log", "--timeline", "--follow", "--run", run2, "--limit", "2"],
            cwd=repo,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        date_q: queue.Queue[str] = queue.Queue()

        def _pump_date_stdout() -> None:
            assert date_follow.stdout is not None
            for raw_line in date_follow.stdout:
                date_q.put(raw_line)

        date_reader = threading.Thread(target=_pump_date_stdout, daemon=True)
        date_reader.start()
        try:
            date_lines = [date_q.get(timeout=LIVENESS_S).rstrip("\n") for _ in range(9)]
        finally:
            date_follow.terminate()
            date_follow.wait(timeout=CLI_COMMAND_TIMEOUT_S)
            date_reader.join(timeout=CLI_COMMAND_TIMEOUT_S)
        assert date_lines[0] == "-- 2020-01-01 (UTC) --"
        assert date_lines[1] == f"00:00:00 run {run2} created [snapshot: status=queued]"
        assert date_lines[2].startswith("00:00:10 decision ")
        assert date_lines[3].startswith("00:00:20 decision ")
        assert date_lines[4] == "-- 2020-01-02 (UTC) --"
        assert date_lines[5].startswith("00:00:30 decision ")
        assert date_lines[6] == "-- 2021-03-04 (UTC) --"
        assert date_lines[7].startswith("00:00:40 decision ")
        assert date_lines[8] == notice
        assert date_lines.count("-- 2020-01-01 (UTC) --") == 1
        assert date_lines.count("-- 2020-01-02 (UTC) --") == 1
        assert date_lines.count("-- 2021-03-04 (UTC) --") == 1
    finally:
        _run_cli([CLI, "down"], cwd=repo, env=env, capture_output=True)
        process.wait(timeout=CLI_COMMAND_TIMEOUT_S)
