"""Typed run evidence, export lifecycle and operator run selection."""

import json
import os
from pathlib import Path

import pytest
from agent_hub import create_app
from agent_hub.closeout_export import fenced
from agent_hub.database import database, initialize_database
from agent_hub.store import HubStore, NotFoundError
from agent_hub_common import (
    AgentProfile,
    Finding,
    HubSettings,
    ImplementerOutcome,
    ImplementerResult,
    RebaseResult,
    ResolvedConfig,
    ReviewerResult,
    ReviewerVerdict,
    TaskState,
    WorkflowStatus,
)
from delivery_support import HEAD, MERGED, PR, finish_run
from fastapi import FastAPI

EARLY_HEAD = "a" * 40
REBASED_HEAD = "3" * 40
HOSTILE = "before\n``````\n<img src=x onerror=alert(1)>\n[link](javascript:alert(1))\x1b[2J\u202e"
REVIEW_ONE = f"{PR}#discussion_r17"
REVIEW_TWO = f"{PR}#pullrequestreview-18"


def report_file(store: HubStore, run_id: str) -> Path:
    return store._state_dir() / "runs" / run_id / "report.md"


def finding_section(markdown: str, finding_id: str) -> str:
    return markdown.split(f"### {finding_id}\n", 1)[1].split("\n##", 1)[0]


def test_typed_snapshot_keeps_every_finding_and_step(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    store: HubStore = app.state.store
    initialize_database(store.path)
    store.issue_url_base = "https://github.com/octo/sandbox/issues/"
    workflow_id = store.start_workflow("Address issue `octo/sandbox#19`.", source="submit:issue")
    started = store.get_workflow(workflow_id)
    run_id, sha = started["run_id"], started["statement_sha256"]
    store.join_orchestrator("alice", "session", AgentProfile(harness="claude-code"))
    store.register_worker("bob", profile=AgentProfile(harness="codex", model="worker-model"))
    store.register_worker(
        "charlie", profile=AgentProfile(harness="opencode", provider="review-provider")
    )
    config = ResolvedConfig(
        nits_issue=4, closeout_steps=("First recorded step", "Second recorded step")
    )
    monkeypatch.setattr("agent_hub_common.load_config_layers", lambda **kwargs: config)

    first = store.assign_task("charlie", "reviewer", "First review", "", pr_head_sha=EARLY_HEAD)
    store.submit_result(
        first.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.CHANGES_REQUESTED,
            pr_url=PR,
            reviewed_head_sha=EARLY_HEAD,
            review_url=REVIEW_ONE,
            blocking_findings=[
                Finding(id="r1-1", text=HOSTILE),
                Finding(id="r1-2", text="Blocking with no later disposition"),
            ],
            nonblocking_findings=[
                Finding(id="r1-3", text="Nonblocking fixed during implementation"),
                Finding(id="r1-4", text="Disputed nonblocking finding"),
            ],
            summary="Review prose stays private",
        ),
    )
    work = store.assign_task("bob", "implementer", "Address", "Private instructions")
    store.submit_result(
        work.id,
        "bob",
        ImplementerResult(
            outcome=ImplementerOutcome.COMPLETED,
            pr_url=PR,
            head_sha=HEAD,
            summary="Address findings",
            resolved_finding_ids=["r1-1", "r1-3"],
            disputed_finding_ids=["r1-4"],
        ),
    )
    second = store.assign_task("charlie", "reviewer", "Second review", "", pr_head_sha=HEAD)
    store.submit_result(
        second.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.APPROVED,
            pr_url=PR,
            reviewed_head_sha=HEAD,
            review_url=REVIEW_TWO,
            nonblocking_findings=[
                Finding(id="r1-4", text="Disputed ID seen again"),
                Finding(id="r2-1", text="Follow-up issue required"),
                Finding(id="r2-2", text="Nit issue destination"),
            ],
            summary="Approve HEAD",
        ),
    )
    close = store.assign_task("bob", "closeout", "Close out", "")
    draft = store.read_run_report()
    assert draft.startswith("# Draft run report\n")
    assert not report_file(store, run_id).exists()
    assert "Unresolved findings · 4" in draft
    assert "Incomplete closeout steps · 2" in draft
    assert "Finding status · unresolved" in finding_section(draft, "r2-1")
    assert "Implementer response · disputed" in finding_section(draft, "r1-4")

    issue_url = "https://github.com/octo/sandbox/issues/20"
    nit_url = "https://github.com/octo/sandbox/issues/4#issuecomment-9"
    step_url = f"{PR}#issuecomment-12"
    store.submit_result(
        close.id,
        "bob",
        {
            "outcome": "completed",
            "summary": "Closeout body stays private",
            "items": [
                {
                    "source": "r1-4",
                    "action": "none",
                    "summary": "Declined",
                    "reason": "Out of scope",
                },
                {"source": "r2-1", "action": "issue", "summary": "Filed", "url": issue_url},
                {"source": "r2-2", "action": "nit", "summary": "Noted", "url": nit_url},
                {
                    "source": "orchestrator",
                    "action": "none",
                    "summary": "Separate observation",
                    "reason": "Documented already",
                },
            ],
            "steps": [
                {"index": 0, "done": True, "url": step_url},
                {"index": 1, "done": False, "note": "Deferred to the operator"},
            ],
        },
    )
    finish_run(store, "Done", actor="alice", session="session")
    final = store.read_run_report()
    assert final.startswith("# Final run report\n")
    assert final == report_file(store, run_id).read_text(encoding="utf-8")
    assert "Retrospective collection not requested." in final
    assert "Source\n\n" + fenced("submit:issue") in final
    assert "Link\n\n" + fenced("https://github.com/octo/sandbox/issues/19") in final
    assert "SHA-256\n\n" + fenced(sha) in final
    assert "Approved head SHA\n\n" + fenced(HEAD) in final
    assert "Merged SHA\n\n" + fenced(MERGED) in final
    assert "PR/MR\n\n" + fenced(PR) in final
    assert '"deliver": "merge"' in final
    assert all(
        fenced(value) in final for value in ("claude-code", "worker-model", "review-provider")
    )
    assert final.index(REVIEW_ONE) < final.index(REVIEW_TWO)
    assert fenced(HOSTILE) in finding_section(final, "r1-1")
    assert "\x1b" not in final and "\u202e" not in final
    assert "\\u001b[2J" in final and "\\u202e" in final
    for fid in ("r1-1", "r1-3"):
        assert "Finding status · resolved by implementer" in finding_section(final, fid)
        assert fenced(work.id) in finding_section(final, fid)
    assert "Finding status · unresolved" in finding_section(final, "r1-2")
    declined = finding_section(final, "r1-4")
    assert "Disposition · none" in declined and fenced("Out of scope") in declined
    assert (
        declined.index("Disputed nonblocking finding")
        < declined.index("Implementer response · disputed")
        < declined.index("Disputed ID seen again")
        < declined.index("Disposition · none")
    )
    assert "Disposition · issue" in finding_section(final, "r2-1")
    assert issue_url in finding_section(final, "r2-1")
    assert "Disposition · nit" in finding_section(final, "r2-2")
    assert nit_url in finding_section(final, "r2-2")
    assert fenced("Documented already") in final
    assert "Step 0 · done" in final and step_url in final
    assert "Step 1 · INCOMPLETE" in final and fenced("Deferred to the operator") in final
    assert fenced("Second recorded step") in final

    status = store.status_summary()
    assert status["run"]["delivery_state"] == "merged"
    assert status["run"]["unresolved_findings"] == 1
    assert status["run"]["incomplete_closeout_steps"] == 1
    assert "Delivery · merged" in final
    assert "Unresolved findings · 1" in final and "Incomplete closeout steps · 1" in final
    for text in (HOSTILE, issue_url, "Out of scope", "Closeout body stays private"):
        assert text not in json.dumps(status)
    assert "Private instructions" not in final


def test_review_rounds_exclude_follow_up_tasks(store: HubStore) -> None:
    """#1067: only REVIEW and RE-REVIEW tasks are rounds; FOLLOW-UP is labelled separately."""

    store.register_worker("bob")
    store.register_worker("charlie")
    first = store.assign_task(
        "charlie",
        "reviewer",
        "REVIEW for initial @ aaaaaaa",
        "Review it",
        pr_head_sha=EARLY_HEAD,
    )
    store.submit_result(
        first.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.CHANGES_REQUESTED,
            pr_url=PR,
            reviewed_head_sha=EARLY_HEAD,
            review_url=REVIEW_ONE,
            blocking_findings=[Finding(id="r1-1", text="Fix the defect")],
            summary="Changes requested",
        ),
    )
    work = store.assign_task("bob", "implementer", f"ADDRESS for {first.id}", "Fix it")
    store.submit_result(
        work.id,
        "bob",
        ImplementerResult(
            outcome=ImplementerOutcome.COMPLETED,
            pr_url=PR,
            head_sha=HEAD,
            summary="Fixed",
            resolved_finding_ids=["r1-1"],
        ),
    )
    second = store.assign_task(
        "charlie",
        "reviewer",
        f"RE-REVIEW for {work.id} @ {HEAD[:7]}",
        "Re-review it",
        pr_head_sha=HEAD,
    )
    store.submit_result(
        second.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.APPROVED,
            pr_url=PR,
            reviewed_head_sha=HEAD,
            review_url=REVIEW_TWO,
            summary="Approved",
        ),
    )
    follow_up_url = "https://github.com/octo/sandbox/issues/20"
    follow_up = store.assign_task(
        "charlie",
        "reviewer",
        f"FOLLOW-UP for {second.id}",
        "File the follow-up",
        pr_head_sha=HEAD,
    )
    store.submit_result(
        follow_up.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.APPROVED,
            pr_url=PR,
            reviewed_head_sha=HEAD,
            review_url=follow_up_url,
            summary="Filed follow-up",
        ),
    )
    close = store.assign_task("bob", "closeout", "Close out", "")
    store.submit_result(
        close.id,
        "bob",
        {"outcome": "completed", "summary": "Closed", "items": [], "steps": []},
    )
    finish_run(store, "Done", actor="alice", session=None)

    report = store.read_run_report()
    assert "## Follow-up tasks" in report
    review_section = report.split("## Review rounds", 1)[1].split("## Follow-up tasks", 1)[0]
    follow_up_section = report.split("## Follow-up tasks", 1)[1].split("## Findings", 1)[0]
    assert "### Review 1" in review_section and "### Review 2" in review_section
    assert "### Review 3" not in report
    assert fenced(first.id) in review_section
    assert fenced(second.id) in review_section
    assert fenced(follow_up.id) not in review_section
    assert "### Follow-up 1" in follow_up_section
    assert "Task type · FOLLOW-UP" in follow_up_section
    assert fenced(follow_up.id) in follow_up_section
    assert fenced(f"FOLLOW-UP for {second.id}") in follow_up_section
    assert fenced(follow_up_url) in follow_up_section
    assert "Verdict" not in follow_up_section


def test_only_specific_fix_or_operator_disposition_clears_finding(store: HubStore) -> None:
    """#1067: later approval leaves unaddressed findings open; each addressed ID clears."""

    store.register_worker("bob")
    store.register_worker("charlie")
    review = store.assign_task("charlie", "reviewer", "Review", "", pr_head_sha=EARLY_HEAD)
    store.submit_result(
        review.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.CHANGES_REQUESTED,
            pr_url=PR,
            reviewed_head_sha=EARLY_HEAD,
            review_url=REVIEW_ONE,
            blocking_findings=[
                Finding(id="r1-1", text="Fixed finding"),
                Finding(id="r1-2", text="Still open despite later approval"),
                Finding(id="r1-3", text="Dispositioned by the operator"),
            ],
            summary="Changes requested",
        ),
    )
    work = store.assign_task("bob", "implementer", "ADDRESS", "")
    store.submit_result(
        work.id,
        "bob",
        ImplementerResult(
            outcome=ImplementerOutcome.COMPLETED,
            pr_url=PR,
            head_sha=HEAD,
            summary="Fixed r1-1 only",
            resolved_finding_ids=["r1-1"],
        ),
    )
    question_id = store.ask_user(
        "Should r1-3 be accepted as a follow-up while r1-2 stays open?",
        ["Accept r1-3", "Fix r1-3"],
        actor="alice",
        session="alice-session",
    )
    store.answer_operator_question(question_id, "Accept r1-3; defer it to #20.")
    store.set_workflow_status(
        WorkflowStatus.ACTIVE,
        "Continue after operator answer",
        actor="alice",
        session="alice-session",
    )
    second = store.assign_task("charlie", "reviewer", "Re-review", "", pr_head_sha=HEAD)
    store.submit_result(
        second.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.APPROVED,
            pr_url=PR,
            reviewed_head_sha=HEAD,
            review_url=REVIEW_TWO,
            summary="Approved",
        ),
    )
    close = store.assign_task("bob", "closeout", "Close out", "")
    store.submit_result(
        close.id,
        "bob",
        {"outcome": "completed", "summary": "Closed", "items": [], "steps": []},
    )
    finish_run(store, "Done", actor="alice", session=None)

    report = store.read_run_report()
    fixed = finding_section(report, "r1-1")
    open_finding = finding_section(report, "r1-2")
    operator_finding = finding_section(report, "r1-3")
    assert "Finding status · resolved by implementer" in fixed
    assert "Finding status · unresolved" in open_finding
    assert "Finding status · operator disposition recorded" in operator_finding
    assert (
        fenced("Should r1-3 be accepted as a follow-up while r1-2 stays open?") in operator_finding
    )
    assert fenced("Accept r1-3; defer it to #20.") in operator_finding
    assert "Operator disposition · question" in operator_finding
    assert "Unresolved findings · 1" in report
    assert store.status_summary()["run"]["unresolved_findings"] == 1


def test_later_review_reopens_operator_dispositioned_finding(store: HubStore) -> None:
    """#1067: a later review raising the same finding leaves it unresolved again."""

    store.register_worker("bob")
    store.register_worker("charlie")
    first = store.assign_task("charlie", "reviewer", "Review", "", pr_head_sha=EARLY_HEAD)
    store.submit_result(
        first.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.CHANGES_REQUESTED,
            pr_url=PR,
            reviewed_head_sha=EARLY_HEAD,
            review_url=REVIEW_ONE,
            blocking_findings=[Finding(id="r1-1", text="Needs a decision")],
            summary="Changes requested",
        ),
    )
    question_id = store.ask_user(
        "Disposition for r1-1?", ["Defer", "Fix"], actor="alice", session="alice-session"
    )
    store.answer_operator_question(question_id, "Defer r1-1.")
    store.set_workflow_status(
        WorkflowStatus.ACTIVE,
        "Continue after operator answer",
        actor="alice",
        session="alice-session",
    )
    second = store.assign_task("charlie", "reviewer", "Re-review", "", pr_head_sha=HEAD)
    store.submit_result(
        second.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.CHANGES_REQUESTED,
            pr_url=PR,
            reviewed_head_sha=HEAD,
            review_url=REVIEW_TWO,
            blocking_findings=[Finding(id="r1-1", text="Still unresolved after deferral")],
            summary="Changes requested again",
        ),
    )
    report = store.read_run_report()
    reopened = finding_section(report, "r1-1")
    assert "Finding status · unresolved" in reopened
    assert "Unresolved findings · 1" in report
    assert store.status_summary()["run"]["unresolved_findings"] == 1


def test_fix_answer_keeps_finding_unresolved_until_implementer_resolves(store: HubStore) -> None:
    """#1159: answering "Fix r1-1" does not clear the finding."""
    store.register_worker("charlie")
    review = store.assign_task("charlie", "reviewer", "Review", "", pr_head_sha=EARLY_HEAD)
    store.submit_result(
        review.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.CHANGES_REQUESTED,
            pr_url=PR,
            reviewed_head_sha=EARLY_HEAD,
            review_url=REVIEW_ONE,
            blocking_findings=[Finding(id="r1-1", text="Needs a fix")],
            summary="Changes requested",
        ),
    )
    question_id = store.ask_user(
        "Accept r1-1 as a follow-up?", ["Accept r1-1", "Fix r1-1"], actor="alice", session=None
    )
    store.answer_operator_question(question_id, "Fix r1-1")
    store.set_workflow_status(WorkflowStatus.ACTIVE, "Continue", actor="alice", session=None)

    report = store.read_run_report()
    section = finding_section(report, "r1-1")
    assert "Finding status · unresolved" in section
    assert fenced("Fix r1-1") in section
    assert "Operator answered · question" in section
    assert "Unresolved findings · 1" in report
    assert store.status_summary()["run"]["unresolved_findings"] == 1

    store.register_worker("bob")
    work = store.assign_task("bob", "implementer", "ADDRESS", "")
    store.submit_result(
        work.id,
        "bob",
        ImplementerResult(
            outcome=ImplementerOutcome.COMPLETED,
            pr_url=PR,
            head_sha=HEAD,
            summary="Fixed r1-1",
            resolved_finding_ids=["r1-1"],
        ),
    )
    report = store.read_run_report()
    assert "Finding status · resolved by implementer" in finding_section(report, "r1-1")
    assert store.status_summary()["run"]["unresolved_findings"] == 0


def test_yes_answer_does_not_clear_findings_named_only_by_question(store: HubStore) -> None:
    """#1159: a bare "Yes" clears neither finding named by the question."""
    store.register_worker("charlie")
    review = store.assign_task("charlie", "reviewer", "Review", "", pr_head_sha=EARLY_HEAD)
    store.submit_result(
        review.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.CHANGES_REQUESTED,
            pr_url=PR,
            reviewed_head_sha=EARLY_HEAD,
            review_url=REVIEW_ONE,
            blocking_findings=[
                Finding(id="r1-1", text="First finding"),
                Finding(id="r1-2", text="Second finding"),
            ],
            summary="Changes requested",
        ),
    )
    question_id = store.ask_user(
        "Are r1-1 and r1-2 both acceptable?", ["Yes", "No"], actor="alice", session=None
    )
    store.answer_operator_question(question_id, "Yes")
    store.set_workflow_status(WorkflowStatus.ACTIVE, "Continue", actor="alice", session=None)

    report = store.read_run_report()
    first = finding_section(report, "r1-1")
    second = finding_section(report, "r1-2")
    assert "Finding status · unresolved" in first
    assert "Finding status · unresolved" in second
    assert fenced("Yes") in first and fenced("Yes") in second
    assert "Unresolved findings · 2" in report
    assert store.status_summary()["run"]["unresolved_findings"] == 2


def test_waiver_clears_only_the_findings_it_names(store: HubStore) -> None:
    """#1159: an explicit waiver clears only the finding ID it names."""
    store.register_worker("charlie")
    review = store.assign_task("charlie", "reviewer", "Review", "", pr_head_sha=EARLY_HEAD)
    store.submit_result(
        review.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.CHANGES_REQUESTED,
            pr_url=PR,
            reviewed_head_sha=EARLY_HEAD,
            review_url=REVIEW_ONE,
            blocking_findings=[
                Finding(id="r1-1", text="Stays open"),
                Finding(id="r1-2", text="Waived"),
            ],
            summary="Changes requested",
        ),
    )
    question_id = store.ask_user(
        "Disposition for r1-1 and r1-2?",
        ["Waive r1-2", "Fix r1-2"],
        actor="alice",
        session=None,
    )
    store.answer_operator_question(question_id, "Waive r1-2")
    store.set_workflow_status(WorkflowStatus.ACTIVE, "Continue", actor="alice", session=None)

    report = store.read_run_report()
    assert "Finding status · unresolved" in finding_section(report, "r1-1")
    waived = finding_section(report, "r1-2")
    assert "Finding status · operator disposition recorded" in waived
    assert "Operator disposition · question" in waived
    assert "Unresolved findings · 1" in report
    assert store.status_summary()["run"]["unresolved_findings"] == 1


def test_completed_closeout_without_steps_uses_structured_label(store: HubStore) -> None:
    """#1067/#4: a completed closeout with no step rows is labelled structured, not skipped."""

    store.register_worker("bob")
    close = store.assign_task("bob", "closeout", "Close out", "")
    store.submit_result(
        close.id,
        "bob",
        {"outcome": "completed", "summary": "Closed out", "items": [], "steps": []},
    )
    report = store.read_run_report()
    assert "No structured closeout steps recorded." in report
    assert "No closeout steps recorded." not in report


def test_merge_record_comment_and_run_report_read_the_same_delivery_facts(
    store: HubStore,
) -> None:
    """#707/#452: the comment's delivery facts equal the report's, including a clean rebase."""

    store.register_worker("charlie")
    store.register_worker("bob")
    review = store.assign_task("charlie", "reviewer", "Review", "", pr_head_sha=HEAD)
    store.submit_result(
        review.id,
        "charlie",
        ReviewerResult(
            verdict=ReviewerVerdict.APPROVED,
            pr_url=PR,
            reviewed_head_sha=HEAD,
            review_url=REVIEW_ONE,
            summary="Approve",
        ),
    )
    rebase = store.assign_task("bob", "rebase", "Rebase", "", pr_head_sha=HEAD)
    store.submit_result(
        rebase.id,
        "bob",
        RebaseResult(
            outcome=ImplementerOutcome.COMPLETED,
            pr_url=PR,
            head_sha=REBASED_HEAD,
            conflict_files=[],
            summary="Clean rebase",
        ),
    )
    finish_run(store, "Done", actor="alice", session=None)

    state = store.get_state()
    final_approval = [
        task["result"]
        for task in state["tasks"]
        if task["role"] == "reviewer"
        and task["result"] is not None
        and task["result"].get("verdict") == ReviewerVerdict.APPROVED
    ][-1]
    facts = {
        "PR/MR": state["workflow"]["pr_url"],
        "Approved head SHA": state["workflow"]["approved_sha"],
        "Merged SHA": state["workflow"]["delivery_merged_sha"],
        "Reviewed head": final_approval["reviewed_head_sha"],
        "Review URL": final_approval["review_url"],
    }
    assert facts["Reviewed head"] == HEAD
    assert facts["Approved head SHA"] == REBASED_HEAD
    assert facts["Reviewed head"] != facts["Approved head SHA"]
    comment = (
        "Merge record from the orchestrator: "
        f"reviewed head {facts['Reviewed head']} ({facts['Review URL']}); "
        f"approved head {facts['Approved head SHA']} after a clean rebase; "
        f"merged {facts['Merged SHA']} in {facts['PR/MR']}."
    )
    report = store.read_run_report()
    for label, value in facts.items():
        assert value is not None
        assert value in comment
        assert f"{label}\n\n{fenced(value)}" in report, f"report disagrees on {label}"


@pytest.mark.parametrize("outcome", ["blocked", "failed"])
def test_draft_keeps_failed_or_blocked_closeout_until_retry(
    hub_store: HubStore, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    store = hub_store
    store.register_worker("bob")
    config = ResolvedConfig(closeout_steps=("Replaced checklist",))
    monkeypatch.setattr("agent_hub_common.load_config_layers", lambda **kwargs: config)
    failed = store.assign_task("bob", "closeout", "First attempt", "")
    store.submit_result(
        failed.id,
        "bob",
        {"outcome": outcome, "summary": "Retry", "blocker": "Temporary failure"},
    )
    previous = store.read_run_report()
    assert f"Closeout attempt · {outcome}" in previous
    assert fenced("Retry") in previous and fenced("Temporary failure") in previous
    config = ResolvedConfig(closeout_steps=("Current step A", "Current step B"))
    store.assign_task("bob", "closeout", "Second attempt", "")

    draft = store.read_run_report()
    assert fenced("Current step A") in draft and fenced("Current step B") in draft
    assert "Replaced checklist" not in draft and "Temporary failure" not in draft
    assert store.status_summary()["run"]["incomplete_closeout_steps"] == 2


def test_default_and_explicit_selection_with_live_and_queued(store: HubStore) -> None:
    first = store.get_state()["run_id"]
    finish_run(store, "First done", actor="alice", session=None)
    assert fenced(first) in store.read_run_report()
    queued = store.get_workflow(store.start_workflow("Queued", force_queued=True))["run_id"]
    assert fenced(first) in store.read_run_report()
    assert "# Draft run report" in store.read_run_report(queued)
    store.start_workflow()
    successor = store.get_workflow(store.start_workflow("Next queued"))["run_id"]
    assert fenced(queued) in store.read_run_report()
    assert fenced(successor) not in store.read_run_report()
    assert fenced(first) in store.read_run_report(first)
    assert not report_file(store, queued).exists() and not report_file(store, successor).exists()
    with pytest.raises(NotFoundError, match="unknown run"):
        store.read_run_report("20260101_cafebabe")


@pytest.mark.parametrize("value", ["../report.md", "20260101_aaaa0000/..", r"a\b", "", "2026\n"])
def test_invalid_run_id_is_refused(store: HubStore, value: str) -> None:
    with pytest.raises(ValueError, match="invalid run ID"):
        store.read_run_report(value)


def test_legacy_completed_run_projects_missing_facts_without_reexport(store: HubStore) -> None:
    run_id = store.get_state()["run_id"]
    store.register_worker("charlie")
    task = store.assign_task(
        "charlie", "reviewer", "Review", "Never derive facts from this prose", pr_head_sha=HEAD
    )
    store.submit_result(task.id, "charlie", TaskState.COMPLETED, "Plain legacy result")
    with database(store.path) as connection:
        connection.execute(
            "UPDATE workflow SET status = 'done', statement_sha256 = NULL, exported_at = created"
            " WHERE run_id = ?",
            (run_id,),
        )
    store.retry_closeout_exports()
    markdown = store.read_run_report(run_id)
    assert markdown.startswith("# Final run report\n")
    assert "Delivery · not_recorded" in markdown
    assert "Typed review result not recorded." in markdown
    assert "Completed typed closeout result not recorded." in markdown
    assert "SHA-256\n\nnot recorded" in markdown
    assert "Plain legacy result" not in markdown and "Never derive facts" not in markdown
    assert "PR/MR\n\nnot recorded" in markdown
    assert not report_file(store, run_id).exists()


def test_disabled_closeout_and_pr_only_delivery(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub.db")
    initialize_database(store.path)
    with pytest.raises(NotFoundError, match="no current or completed run"):
        store.read_run_report()
    workflow_id = store.start_workflow("Work", policy={"closeout": False, "deliver": "pr"})
    target = report_file(store, store.get_workflow(workflow_id)["run_id"])
    finish_run(store, "Delivered open PR", actor="alice", session=None)
    report = target.read_text(encoding="utf-8")
    assert "Delivery · pr_open" in report
    assert "Typed closeout disabled by run policy." in report
    assert "Retrospective collection not requested." in report
    assert "Merged SHA\n\nnot recorded" in report
    assert "Incomplete closeout steps · 0" in report
    assert not (target.parent / "closeout").exists()
    assert store.status_summary()["run"]["delivery_state"] == "pr_open"


async def test_interrupted_report_export_retries_on_restart_and_honors_deletion(
    app: FastAPI,
    hub_store: HubStore,
    settings: HubSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = hub_store.get_state()["run_id"]
    report = report_file(hub_store, run_id)
    replace = os.replace

    def interrupt(src: str, dest: Path) -> None:
        if dest == report:
            raise PermissionError("interrupt report replacement")
        replace(src, dest)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt)
        finish_run(hub_store, "Done", actor="alice", session=None)
    assert not report.exists()
    assert not list(report.parent.glob(".closeout-*"))
    assert hub_store.status_summary()["workflow"]["status"] == "done"
    assert hub_store.status_summary()["closeout"]["export_error"] == "PermissionError"
    assert hub_store.status_summary()["closeout_export_errors"] == [
        {"run_id": run_id, "error": "PermissionError"},
    ]
    restarted = create_app(settings)
    async with restarted.router.lifespan_context(restarted):
        store = restarted.state.store
        assert report.read_text(encoding="utf-8") == store.read_run_report(run_id)
        assert store.status_summary()["closeout_export_errors"] == []
        if os.name == "posix":
            assert report.stat().st_mode & 0o777 == 0o600
            assert report.parent.stat().st_mode & 0o777 == 0o700

    original = report.read_bytes()
    report.unlink()
    restarted = create_app(settings)
    async with restarted.router.lifespan_context(restarted):
        assert not report.exists()
        assert restarted.state.store.read_run_report(run_id).encode() == original


def test_run_report_lists_every_model_used_by_workers_and_alice(tmp_path: Path) -> None:
    """Mid-run model switches for workers and Alice appear in chronological order (#263)."""

    from agent_hub_common import AgentProfile, ModelSource

    store = HubStore(tmp_path / "hub.db")
    initialize_database(store.path)
    # Alice joins before the workflow starts on gemini-4-argon.
    store.join_orchestrator(
        "alice",
        "alice-s1",
        AgentProfile(
            harness="antigravity",
            provider="google",
            model="gemini-4-argon",
            model_source=ModelSource.ENV,
            effort="medium",
            effort_source=ModelSource.ENV,
        ),
    )
    workflow_id = store.start_workflow("Work", policy={"closeout": False, "deliver": "pr"})
    run_id = store.get_workflow(workflow_id)["run_id"]
    # Bob checks in on gemini-4-argon, completes a task, then switches through two fallbacks.
    store.register_worker(
        "bob",
        AgentProfile(
            harness="antigravity",
            provider="google",
            model="gemini-4-argon",
            model_source=ModelSource.ENV,
        ),
        standing_role="implementer",
    )
    task = store.assign_task("bob", "implementer", "Implement #263", "Do work")
    store.submit_result(
        task.id,
        "bob",
        ImplementerResult(
            outcome=ImplementerOutcome.COMPLETED,
            pr_url=PR,
            head_sha=HEAD,
            summary="done",
        ),
    )
    store.register_worker(
        "bob",
        AgentProfile(
            harness="antigravity",
            provider="anthropic",
            model="claude-opus-5-5",
            model_source=ModelSource.ENV,
        ),
        standing_role="implementer",
        takeover=True,
    )
    store.register_worker(
        "bob",
        AgentProfile(
            harness="antigravity",
            provider="google",
            model="gemini-3.8-flash",
            model_source=ModelSource.ENV,
            effort="high",
            effort_source=ModelSource.ENV,
        ),
        standing_role="implementer",
        takeover=True,
    )
    # Alice switches mid-run too.
    store.join_orchestrator(
        "alice",
        "alice-s2",
        AgentProfile(
            harness="antigravity",
            provider="anthropic",
            model="claude-opus-5-5",
            model_source=ModelSource.ENV,
            effort="high",
            effort_source=ModelSource.ENV,
        ),
    )
    store.request_closeout_reports(run_id, "alice", "alice-s2")

    report = store.read_run_report(run_id)
    assert "Models used" in report
    bob_marker = f"Agent\n\n{fenced('bob')}"
    alice_marker = f"Agent\n\n{fenced('alice')}"
    # Bob's three models appear in chronological order, including the provider change.
    bob_section = report.split(bob_marker, 1)[1].split("## Review rounds", 1)[0]
    first_idx = bob_section.index("antigravity / google / gemini-4-argon")
    second_idx = bob_section.index("antigravity / anthropic / claude-opus-5-5")
    third_idx = bob_section.index("antigravity / google / gemini-3.8-flash (effort: high)")
    assert first_idx < second_idx < third_idx
    # Alice's pre-workflow and mid-run models both appear in order.
    alice_section = report.split(alice_marker, 1)[1].split(bob_marker, 1)[0]
    alice_first = alice_section.index("antigravity / google / gemini-4-argon (effort: medium)")
    alice_second = alice_section.index("antigravity / anthropic / claude-opus-5-5 (effort: high)")
    assert alice_first < alice_second


def _retro(
    summary: str = "Work completed.",
    *,
    outstanding_items: list[dict[str, str]] | None = None,
    claims: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    return {
        "summary": summary,
        "outstanding_items": outstanding_items or [],
        "lessons": [],
        "claims": claims or [],
    }


def _closeout_case(
    store: HubStore,
    *,
    bob: dict[str, object] | None = None,
    charlie: dict[str, object] | None = None,
    alice: dict[str, object] | None = None,
    closeout_items: list[dict[str, str]] | None = None,
) -> str:
    """Seed workers, retrospectives and a typed closeout, then finish merged (#1037)."""

    run_id = str(store.get_state()["run_id"])
    for name in ("bob", "charlie"):
        store.register_worker(name, worker_instance_id=name + "-instance")
        task = store.assign_task(name, "implementer", "Work", "Work")
        store.submit_result(task.id, name, TaskState.COMPLETED, "Done")
    store.request_closeout_reports(run_id, "alice", "alice-session", 100)

    def submit(author: str, body: dict[str, object]) -> None:
        store.submit_closeout_report(
            run_id,
            author,
            "alice-session" if author == "alice" else author + "-instance",
            "orchestrator" if author == "alice" else "worker",
            body,
        )

    if bob is not None:
        submit("bob", bob)
    if charlie is not None:
        submit("charlie", charlie)
    close = store.assign_task("bob", "closeout", "Close out", "")
    store.submit_result(
        close.id,
        "bob",
        {
            "outcome": "completed",
            "summary": "Closeout recorded",
            "items": closeout_items or [],
            "steps": [],
        },
    )
    if alice is not None:
        submit("alice", alice)
    finish_run(store, "Done", actor="alice", session="alice-session")
    return run_id


def _contradiction_section(markdown: str) -> str:
    assert "## Forge-state contradictions" in markdown
    return markdown.split("## Forge-state contradictions", 1)[1].split("\n## ", 1)[0]


def test_run_report_flags_worker_branch_claim_contradicting_orchestrator(
    hub_store: HubStore,
) -> None:
    """#1037 incident 1: a stale 'branch remains on origin' claim is flagged, not kept silently."""

    branch = "robomate/j2059-i1037/bob/1037"
    stale = f"Merged branch {branch} remains on origin for the operator to clean up."
    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[{"text": stale, "verification": "unverified"}],
        ),
        charlie=_retro("Reviewed."),
        alice=_retro(
            f"Deleted the remote branch {branch} after merge (verified 404); "
            "the worker note saying it remains is stale."
        ),
        closeout_items=[
            {
                "source": "implementer",
                "action": "none",
                "summary": stale,
                "reason": "Left in place per the role guide",
            }
        ],
    )
    section = _contradiction_section(hub_store.read_run_report())
    assert "Warning" in section
    assert fenced(stale) in section
    assert "deleted" in section.lower()


def test_run_report_flags_unfiled_followup_contradicting_recorded_issue(
    hub_store: HubStore,
) -> None:
    """#1037 incident 2: 'follow-up still unfiled' contradicts the filed issue URL."""

    issue_url = "https://github.com/octo/sandbox/issues/960"
    _closeout_case(
        hub_store,
        bob=_retro(
            outstanding_items=[
                {"summary": "Follow-up #960 still unfiled", "reason": "No follow-up issue URL yet"}
            ]
        ),
        charlie=_retro(
            claims=[
                {
                    "text": f"Filed follow-up #960 at {issue_url}.",
                    "verification": "verified",
                    "evidence": "gh issue view 960 showed OPEN",
                }
            ]
        ),
        alice=_retro("Orchestrated."),
        closeout_items=[
            {
                "source": "orchestrator",
                "action": "issue",
                "summary": "Filed follow-up #960",
                "url": issue_url,
            }
        ],
    )
    section = _contradiction_section(hub_store.read_run_report())
    assert "Warning" in section
    assert "#960" in section
    assert fenced("Follow-up #960 still unfiled") in section
    assert issue_url in section


def test_run_report_flags_open_pr_claim_contradicting_recorded_merge(
    hub_store: HubStore,
) -> None:
    """#1037: a worker claim that the change request is still open contradicts recorded delivery."""

    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": f"Change request {PR} is still open and has not merged.",
                    "verification": "unverified",
                }
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro("Orchestrated."),
    )
    section = _contradiction_section(hub_store.read_run_report())
    assert "Warning" in section
    assert "still open and has not merged" in section
    assert "merged" in section.lower()


def test_run_report_has_no_contradiction_section_when_claims_agree(
    hub_store: HubStore,
) -> None:
    """#1037 control: consistent branch, follow-up and merged-state claims are not flagged."""

    branch = "robomate/j2059-i1037/bob/1037"
    issue_url = "https://github.com/octo/sandbox/issues/960"
    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": f"Remote branch {branch} was deleted after merge (verified 404).",
                    "verification": "verified",
                    "evidence": "gh api branch read returned 404 at 2026-12-24T00:00Z",
                },
                {
                    "text": f"Follow-up #960 was filed at {issue_url}.",
                    "verification": "verified",
                    "evidence": "gh issue view 960 showed OPEN",
                },
                {
                    "text": f"Change request {PR} is merged.",
                    "verification": "verified",
                    "evidence": "gh pr view showed MERGED",
                },
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro(
            f"Remote branch {branch} was deleted after merge; follow-up #960 is filed at "
            f"{issue_url}; the change request is merged."
        ),
        closeout_items=[
            {
                "source": "orchestrator",
                "action": "issue",
                "summary": "Filed follow-up #960",
                "url": issue_url,
            }
        ],
    )
    assert "Forge-state contradictions" not in hub_store.read_run_report()


def test_run_report_does_not_flag_claims_about_different_branches(
    hub_store: HubStore,
) -> None:
    """#1037 control: opposite polarity about different branches is not a contradiction."""

    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": "Branch feature/alpha remains on origin for the operator.",
                    "verification": "unverified",
                }
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro("Branch feature/beta was deleted after merge (verified 404)."),
    )
    assert "Forge-state contradictions" not in hub_store.read_run_report()


def test_run_report_does_not_flag_same_issue_number_in_different_projects(
    hub_store: HubStore,
) -> None:
    """r1-1: #960 in octo/first is not the #960 filed in octo/second."""

    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": "Follow-up https://github.com/octo/first/issues/960 still unfiled.",
                    "verification": "unverified",
                }
            ]
        ),
        charlie=_retro(
            claims=[
                {
                    "text": "Filed follow-up https://github.com/octo/second/issues/960.",
                    "verification": "verified",
                    "evidence": "gh issue view 960 showed OPEN",
                }
            ]
        ),
        alice=_retro("Orchestrated."),
    )
    assert "Forge-state contradictions" not in hub_store.read_run_report()


def test_run_report_does_not_flag_unfiled_claim_when_other_item_only_links_issue(
    hub_store: HubStore,
) -> None:
    """r1-1: an outstanding item that merely links #960 is not a filing record."""

    issue_url = "https://github.com/octo/sandbox/issues/960"
    _closeout_case(
        hub_store,
        bob=_retro(
            outstanding_items=[
                {"summary": "Follow-up #960 still unfiled", "reason": "No follow-up issue URL yet"}
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro(
            outstanding_items=[{"summary": "Follow-up #960 still unfiled", "url": issue_url}]
        ),
    )
    assert "Forge-state contradictions" not in hub_store.read_run_report()


def test_run_report_does_not_flag_negated_branch_deletion(hub_store: HubStore) -> None:
    """r1-2: 'was not deleted' agrees with 'remains on origin', it does not contradict it."""

    branch = "robomate/j2059-i1037/bob/1037"
    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": f"Branch {branch} remains on origin for the operator to clean up.",
                    "verification": "unverified",
                }
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro(f"Branch {branch} was not deleted and remains on origin."),
    )
    assert "Forge-state contradictions" not in hub_store.read_run_report()


def test_run_report_flags_worker_branch_deleted_claim_contradicting_orchestrator(
    hub_store: HubStore,
) -> None:
    """r1-2 reverse: a worker 'deleted' claim contradicts the orchestrator's 'remains' claim."""

    branch = "robomate/j2059-i1037/bob/1037"
    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": f"Branch {branch} was deleted after merge.",
                    "verification": "unverified",
                }
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro(f"Branch {branch} remains on origin for the operator to clean up."),
    )
    section = _contradiction_section(hub_store.read_run_report())
    assert fenced(f"Branch {branch} was deleted after merge.") in section
    assert "remains on origin" in section


def test_run_report_does_not_flag_claim_about_a_different_pr(hub_store: HubStore) -> None:
    """r1-3: 'PR #9999 is still open' is not a claim about this run's merged PR #7."""

    _closeout_case(
        hub_store,
        bob=_retro(claims=[{"text": "The PR #9999 is still open.", "verification": "unverified"}]),
        charlie=_retro("Reviewed."),
        alice=_retro("Orchestrated."),
    )
    assert "Forge-state contradictions" not in hub_store.read_run_report()


def test_run_report_flags_state_open_spelling_for_run_pr(hub_store: HubStore) -> None:
    """r1-3: the documented read's OPEN spelling is recognised as an open-state claim."""

    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": f"Change request {PR}: state was OPEN.",
                    "verification": "verified",
                    "evidence": "gh pr view showed state OPEN at 2026-12-24T00:00Z",
                }
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro("Orchestrated."),
    )
    section = _contradiction_section(hub_store.read_run_report())
    assert "state was OPEN" in section
    assert "merged" in section.lower()


def test_run_report_flags_disposition_only_branch_claim(hub_store: HubStore) -> None:
    """r1-4: the typed-disposition path alone supplies the flagged worker claim."""

    branch = "robomate/j2059-i1037/bob/1037"
    disposition = f"Disposition branch claim: {branch} remains on origin for operator cleanup."
    _closeout_case(
        hub_store,
        bob=_retro("Implementation finished; no branch state asserted here."),
        charlie=_retro("Reviewed."),
        alice=_retro(
            f"Deleted the remote branch {branch} after merge (verified 404); "
            "the disposition note saying it remains is stale."
        ),
        closeout_items=[
            {
                "source": "implementer",
                "action": "none",
                "summary": disposition,
                "reason": "Left for the operator",
            }
        ],
    )
    section = _contradiction_section(hub_store.read_run_report())
    assert fenced(disposition) in section
    assert "deleted" in section.lower()


def test_run_report_flags_recorded_url_only_followup(hub_store: HubStore) -> None:
    """r1-4: the recorded-URL path alone supplies the contradiction, and is named as such."""

    issue_url = "https://github.com/octo/sandbox/issues/960"
    _closeout_case(
        hub_store,
        bob=_retro(
            outstanding_items=[
                {"summary": "Follow-up #960 still unfiled", "reason": "No follow-up issue URL yet"}
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro("Orchestrated."),
        closeout_items=[
            {
                "source": "implementer",
                "action": "issue",
                "summary": "Follow-up recorded for the finding.",
                "url": issue_url,
            }
        ],
    )
    section = _contradiction_section(hub_store.read_run_report())
    assert fenced("Follow-up #960 still unfiled") in section
    assert "recorded URL" in section
    assert issue_url in section


def test_run_report_flags_worker_filed_claim_contradicting_orchestrator_unfiled(
    hub_store: HubStore,
) -> None:
    """r1-4 reverse issue: a worker 'filed' claim contradicts the orchestrator's 'unfiled' claim."""

    issue_url = "https://github.com/octo/sandbox/issues/960"
    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": f"Filed follow-up #960 at {issue_url}.",
                    "verification": "verified",
                    "evidence": "gh issue view 960 showed OPEN",
                }
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro(
            outstanding_items=[
                {"summary": "Follow-up #960 still unfiled", "reason": "No follow-up issue URL yet"}
            ]
        ),
    )
    section = _contradiction_section(hub_store.read_run_report())
    assert fenced(f"Filed follow-up #960 at {issue_url}.") in section
    assert "unfiled" in section


def test_run_report_flags_worker_merged_claim_contradicting_orchestrator_open_claim(
    hub_store: HubStore,
) -> None:
    """r1-4: orchestrator PR polarity alone flags a claim recorded delivery agrees with."""

    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": f"Change request {PR} is merged.",
                    "verification": "verified",
                    "evidence": "gh pr view showed MERGED",
                }
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro(f"Change request {PR} is still open."),
    )
    section = _contradiction_section(hub_store.read_run_report())
    assert fenced(f"Change request {PR} is merged.") in section
    assert "still open" in section


def test_run_report_flags_merged_claim_when_delivery_is_pr_open(tmp_path: Path) -> None:
    """r1-4 PR-only reverse: claiming merged contradicts a recorded pr_open delivery."""

    store = HubStore(tmp_path / "hub.db")
    initialize_database(store.path)
    workflow_id = store.start_workflow("Work", policy={"deliver": "pr"})
    run_id = str(store.get_workflow(workflow_id)["run_id"])
    for name in ("bob", "charlie"):
        store.register_worker(name, worker_instance_id=name + "-instance")
        task = store.assign_task(name, "implementer", "Work", "Work")
        store.submit_result(task.id, name, TaskState.COMPLETED, "Done")
    store.request_closeout_reports(run_id, "alice", "alice-session", 100)

    def submit(author: str, body: dict[str, object]) -> None:
        store.submit_closeout_report(
            run_id,
            author,
            "alice-session" if author == "alice" else author + "-instance",
            "orchestrator" if author == "alice" else "worker",
            body,
        )

    submit(
        "bob",
        _retro(
            claims=[
                {
                    "text": f"Change request {PR} is merged.",
                    "verification": "verified",
                    "evidence": "gh pr view showed MERGED",
                }
            ]
        ),
    )
    submit("charlie", _retro("Reviewed."))
    close = store.assign_task("bob", "closeout", "Close out", "")
    store.submit_result(
        close.id,
        "bob",
        {"outcome": "completed", "summary": "Closed", "items": [], "steps": []},
    )
    submit("alice", _retro("Orchestrated."))
    finish_run(store, "Done", actor="alice", session="alice-session")
    assert "Delivery · pr_open" in store.read_run_report(run_id)
    section = _contradiction_section(store.read_run_report(run_id))
    assert fenced(f"Change request {PR} is merged.") in section
    assert "pr_open" in section


def test_run_report_flags_shorthand_issue_claim_contradicting_url_filing(
    hub_store: HubStore,
) -> None:
    """r2-1: octo/sandbox#960 shorthand is the same subject as its full GitHub URL."""

    issue_url = "https://github.com/octo/sandbox/issues/960"
    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": "Follow-up octo/sandbox#960 still unfiled.",
                    "verification": "unverified",
                }
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro(
            claims=[
                {
                    "text": f"Filed the follow-up at {issue_url}.",
                    "verification": "verified",
                    "evidence": "gh issue view 960 showed OPEN",
                }
            ]
        ),
    )
    section = _contradiction_section(hub_store.read_run_report())
    assert fenced("Follow-up octo/sandbox#960 still unfiled.") in section
    assert issue_url in section


def test_run_report_does_not_flag_issue_open_state_as_pr_state(hub_store: HubStore) -> None:
    """r2-2: 'Follow-up issue #960 is open' is not a claim that the merged PR is open."""

    _closeout_case(
        hub_store,
        bob=_retro(
            summary=f"Change request {PR} is merged. Follow-up issue #960 is open.",
            claims=[
                {
                    "text": f"Change request {PR} is merged. Follow-up issue #960 is open.",
                    "verification": "verified",
                    "evidence": "gh pr view showed MERGED; gh issue view 960 showed OPEN",
                }
            ],
        ),
        charlie=_retro("Reviewed."),
        alice=_retro("Orchestrated."),
    )
    assert "Forge-state contradictions" not in hub_store.read_run_report()


def test_run_report_flags_json_state_spelling_for_run_pr(hub_store: HubStore) -> None:
    """r2-3: the documented read's JSON output {"state":"OPEN"} is an open-state claim."""

    payload = '{"state":"OPEN"}'
    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": f"Change request {PR} read returned {payload}.",
                    "verification": "verified",
                    "evidence": f"gh pr view returned {payload} at 2026-12-24T00:00Z",
                }
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro("Orchestrated."),
    )
    section = _contradiction_section(hub_store.read_run_report())
    assert payload in section
    assert "merged" in section.lower()


def test_run_report_does_not_flag_claim_about_a_different_gitlab_mr(
    hub_store: HubStore,
) -> None:
    """r2-3: GitLab MR !9999 is a different request from this run's PR #7, ! spelling or not."""

    _closeout_case(
        hub_store,
        bob=_retro(claims=[{"text": "MR !9999 is still open.", "verification": "unverified"}]),
        charlie=_retro("Reviewed."),
        alice=_retro("Orchestrated."),
    )
    assert "Forge-state contradictions" not in hub_store.read_run_report()


def test_run_report_does_not_flag_gitlab_mr_claim_on_github_run(hub_store: HubStore) -> None:
    """r3-1: GitLab MR !7 is not this run's GitHub PR #7, even at the same number."""

    _closeout_case(
        hub_store,
        bob=_retro(claims=[{"text": "GitLab MR !7 is still open.", "verification": "unverified"}]),
        charlie=_retro("Reviewed."),
        alice=_retro("Orchestrated."),
    )
    assert "Forge-state contradictions" not in hub_store.read_run_report()


def test_run_report_flags_gitlab_mr_claim_on_gitlab_run(tmp_path: Path) -> None:
    """r3-1 positive: MR !7 binds when the run actually delivered GitLab MR !7."""

    store = HubStore(tmp_path / "hub.db")
    initialize_database(store.path)
    workflow_id = store.start_workflow("Work")
    run_id = str(store.get_workflow(workflow_id)["run_id"])
    gitlab_mr = "https://gitlab.example.com/group/project/-/merge_requests/7"
    with database(store.path) as connection:
        row = connection.execute("SELECT id FROM workflow WHERE run_id = ?", (run_id,)).fetchone()
        connection.execute(
            "UPDATE workflow SET pr_url = ?, approved_sha = ? WHERE id = ?",
            (gitlab_mr, HEAD, row["id"]),
        )
    for name in ("bob", "charlie"):
        store.register_worker(name, worker_instance_id=name + "-instance")
        task = store.assign_task(name, "implementer", "Work", "Work")
        store.submit_result(task.id, name, TaskState.COMPLETED, "Done")
    store.request_closeout_reports(run_id, "alice", "alice-session", 100)

    def submit(author: str, body: dict[str, object]) -> None:
        store.submit_closeout_report(
            run_id,
            author,
            "alice-session" if author == "alice" else author + "-instance",
            "orchestrator" if author == "alice" else "worker",
            body,
        )

    submit(
        "bob",
        _retro(claims=[{"text": "MR !7 is still open.", "verification": "unverified"}]),
    )
    submit("charlie", _retro("Reviewed."))
    close = store.assign_task("bob", "closeout", "Close out", "")
    store.submit_result(
        close.id,
        "bob",
        {"outcome": "completed", "summary": "Closed", "items": [], "steps": []},
    )
    submit("alice", _retro("Orchestrated."))
    finish_run(store, "Done", actor="alice", session="alice-session")
    assert fenced(gitlab_mr) in store.read_run_report(run_id)
    section = _contradiction_section(store.read_run_report(run_id))
    assert fenced("MR !7 is still open.") in section
    assert "merged" in section.lower()


def test_run_report_does_not_flag_branch_claim_when_deletion_is_unverified(
    hub_store: HubStore,
) -> None:
    """r2-4: 'could not verify whether branch X was deleted' asserts nothing about deletion."""

    branch = "robomate/j2059-i1037/bob/1037"
    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": f"Branch {branch} remains on origin for the operator to clean up.",
                    "verification": "unverified",
                }
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro(f"Could not verify whether branch {branch} was deleted."),
    )
    assert "Forge-state contradictions" not in hub_store.read_run_report()


def test_run_report_does_not_flag_dotted_branch_when_deletion_is_unverified(
    hub_store: HubStore,
) -> None:
    """r3-2: a period inside release/v1.2 does not reset the uncertainty qualifier."""

    branch = "release/v1.2"
    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": f"Branch {branch} remains on origin for the operator to clean up.",
                    "verification": "unverified",
                }
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro(f"Could not verify whether branch {branch} was deleted."),
    )
    assert "Forge-state contradictions" not in hub_store.read_run_report()


def test_run_report_does_not_flag_branch_when_alternate_absence_is_unverified(
    hub_store: HubStore,
) -> None:
    """r3-2: the alternate-absence ('no longer exists') guard keeps unknown state out."""

    branch = "robomate/j2059-i1037/bob/1037"
    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": f"Branch {branch} remains on origin for the operator to clean up.",
                    "verification": "unverified",
                }
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro(f"Could not verify whether branch {branch} no longer exists."),
    )
    assert "Forge-state contradictions" not in hub_store.read_run_report()


def test_run_report_does_not_flag_when_worker_presence_claim_is_unverified(
    hub_store: HubStore,
) -> None:
    """r3-2: an uncertain worker 'remains' claim is not contradicted by a deletion claim."""

    branch = "robomate/j2059-i1037/bob/1037"
    _closeout_case(
        hub_store,
        bob=_retro(
            claims=[
                {
                    "text": f"Could not verify whether branch {branch} remains on origin.",
                    "verification": "unverified",
                }
            ]
        ),
        charlie=_retro("Reviewed."),
        alice=_retro(f"Branch {branch} was deleted after merge (verified 404)."),
    )
    assert "Forge-state contradictions" not in hub_store.read_run_report()


def test_manifest_and_run_report_use_agent_dir_mode_and_preserve_windows_acls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1064: runs/<run_id>/, manifest.json, and report.md inherit Windows ACLs."""

    import sys

    from agent_hub import closeout_export
    from agent_hub import store as store_mod
    from agent_hub_common import load_or_create_token
    from agent_hub_common.discovery import HubPlacement, create_hub_dirs
    from windows_acl import assert_windows_dacl_inherits, assert_windows_dacl_owner_only

    calls: list[tuple[Path, int]] = []
    original_mkdir = Path.mkdir

    def record_mkdir(
        path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False
    ) -> None:
        calls.append((path, mode))
        original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    probed_state = tmp_path / "probed" / "state"
    probed_state.mkdir(parents=True)
    probed_store = HubStore(probed_state / "hub.db")
    initialize_database(probed_store.path)
    with monkeypatch.context() as patch:
        patch.setattr(store_mod, "agent_dir_mode", lambda: 0o755)
        patch.setattr(closeout_export, "agent_dir_mode", lambda: 0o755)
        patch.setattr(Path, "mkdir", record_mkdir)
        probed_store.start_workflow("Work", policy={"closeout": False, "deliver": "pr"})
        probed_run_id = str(probed_store.get_state()["workflow"]["run_id"])
        probed_run_dir = probed_state / "runs" / probed_run_id
        assert (probed_run_dir, 0o755) in calls
        calls.clear()
        finish_run(probed_store, "Done", actor="alice", session=None)
    assert (probed_run_dir, 0o755) in calls

    namespace = tmp_path / "real"
    placement = HubPlacement(
        state_dir=namespace / "state",
        token_file=namespace / "token" / "token",
        new=False,
        name=None,
        worktree_root=None,
        git_common_dir=None,
    )
    create_hub_dirs(placement)
    load_or_create_token(None, placement.token_file)
    real_store = HubStore(placement.state_dir / "hub.db")
    initialize_database(real_store.path)
    real_store.start_workflow("Work", policy={"closeout": False, "deliver": "pr"})
    run_id = str(real_store.get_state()["workflow"]["run_id"])
    finish_run(real_store, "Done", actor="alice", session=None)

    run_dir = placement.state_dir / "runs" / run_id
    manifest = run_dir / "manifest.json"
    report = run_dir / "report.md"
    assert manifest.is_file() and report.is_file()
    if sys.platform == "win32":
        assert_windows_dacl_owner_only(placement.token_file.parent)
        assert_windows_dacl_inherits(run_dir)
        assert_windows_dacl_inherits(manifest)
        assert_windows_dacl_inherits(report)
    else:
        assert placement.token_file.parent.stat().st_mode & 0o777 == 0o700
        assert run_dir.stat().st_mode & 0o777 == 0o700
        assert report.stat().st_mode & 0o777 == 0o600
