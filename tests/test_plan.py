"""Tests for Denise's fitness-for-work examination and pre-surgery decomposition."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from robomate.plan import (
    FitnessVerdict,
    IssueHierarchy,
    classify_issue_type,
    conduct_pre_surgery_check,
    examine_fitness_for_work,
    render_surgical_tracking_ledger,
    run_plan_command,
)


def test_classify_issue_type() -> None:
    assert classify_issue_type("Epic") == IssueHierarchy.EPIC
    assert classify_issue_type("Feature") == IssueHierarchy.FEATURE
    assert classify_issue_type("Story") == IssueHierarchy.STORY
    assert classify_issue_type("Task") == IssueHierarchy.TASK
    assert classify_issue_type("Task-Agile") == IssueHierarchy.TASK
    assert classify_issue_type("Sub-task") == IssueHierarchy.SUBTASK
    assert classify_issue_type("Bug") == IssueHierarchy.BUG
    assert classify_issue_type("Defect") == IssueHierarchy.BUG
    assert classify_issue_type(None) == IssueHierarchy.UNKNOWN
    assert classify_issue_type("Custom") == IssueHierarchy.UNKNOWN


def test_examine_fitness_rejects_epics_and_features() -> None:
    epic_exam = examine_fitness_for_work(
        issue_key="RTR-3584",
        issue_type="Feature",
        summary="Lighting models",
        description="All aircraft lighting models across all sub-systems.",
    )
    assert epic_exam.verdict == FitnessVerdict.REJECTED_OUT_OF_SCOPE
    assert epic_exam.hierarchy == IssueHierarchy.FEATURE
    assert any("macro-capability" in d for d in epic_exam.diagnoses)


def test_examine_fitness_refers_stories_for_pre_surgery() -> None:
    story_exam = examine_fitness_for_work(
        issue_key="RTR-4697",
        issue_type="Story",
        summary="Lighting models - Cockpit flood/secondary lights",
        description="Implement cockpit flood and secondary lights with BLUE/OFF/WHITE modes.",
    )
    assert story_exam.verdict == FitnessVerdict.REFERRED_PRE_SURGERY
    assert story_exam.hierarchy == IssueHierarchy.STORY
    assert any("Pre-surgery decomposition required" in d for d in story_exam.diagnoses)


def test_examine_fitness_clears_focused_standalone_tasks() -> None:
    task_exam = examine_fitness_for_work(
        issue_key="RTR-4738",
        issue_type="Task",
        summary="Interface and State Foundation",
        description="Define data structures for controls and state representation.",
    )
    assert task_exam.verdict == FitnessVerdict.CLEARED_STANDALONE
    assert task_exam.hierarchy == IssueHierarchy.TASK
    assert task_exam.estimated_loc < 500
    assert "Fit for duty" in task_exam.prescription


def test_examine_fitness_detects_bloated_task_scope() -> None:
    complex_desc = """
    Implement the entire cockpit flood lighting subsystem:
    - [ ] Mode selection state machine (BLUE/OFF/WHITE)
    - [ ] Variable rotary knob dimming logic
    - [ ] Electrical bus power drop and restoration lifecycle
    - [ ] Visual interface output data packing
    - [ ] Integration with Fuse subsystem
    - [ ] Full smoke test verification and handoff
    """
    bloated_task = examine_fitness_for_work(
        issue_key="TASK-999",
        issue_type="Task",
        summary="Do everything in one huge task",
        description=complex_desc,
    )
    assert bloated_task.verdict == FitnessVerdict.REFERRED_PRE_SURGERY
    assert len(bloated_task.diagnoses) >= 2


def test_conduct_pre_surgery_check_creates_6_bounded_steps() -> None:
    plan = conduct_pre_surgery_check(
        story_key="RTR-4697",
        story_summary="Cockpit flood/secondary lights",
        parent_feature_key="RTR-3584",
        parent_feature_title="Lighting models",
    )
    assert len(plan.steps) == 6
    assert plan.steps[0].step_number == 1
    assert plan.steps[0].blocked_by == []
    assert plan.steps[1].blocked_by == [1]
    assert plan.steps[2].blocked_by == [1]
    assert plan.steps[3].blocked_by == [2, 3]
    assert plan.steps[4].blocked_by == [2, 3]
    assert plan.steps[5].blocked_by == [1, 2, 3, 4, 5]

    for step in plan.steps:
        assert step.estimated_loc <= 350
        assert step.branch_name.startswith("feature/RTR-4697-")

    assert "Task 1: Interface & State Foundation" in plan.dependency_graph
    assert "Task 6: Integration & Handoff" in plan.dependency_graph


def test_render_surgical_tracking_ledger_without_template() -> None:
    plan = conduct_pre_surgery_check(
        story_key="RTR-4697",
        story_summary="Cockpit flood lights",
    )
    rendered = render_surgical_tracking_ledger(plan)
    assert "# RTR-4697 — Cockpit flood lights: Surgical Tracking Ledger" in rendered
    assert "## Pre-Surgery Clearance (Definition of Ready)" in rendered
    assert "## Post-Operative Criteria (Definition of Done)" in rendered
    assert "### Step 1: Interface and State Foundation" in rendered
    assert "## Dependency Graph" in rendered


def test_render_surgical_tracking_ledger_with_custom_template(tmp_path: Path) -> None:
    template_file = tmp_path / "custom_template.md"
    template_file.write_text(
        "# Custom Tracking: {{STORY_KEY}} - {{STORY_TITLE}}\nDate: {{DATE}}\n",
        encoding="utf-8",
    )
    plan = conduct_pre_surgery_check(
        story_key="RTR-4697",
        story_summary="Flood Lights",
    )
    rendered = render_surgical_tracking_ledger(plan, template_path=template_file)
    assert "# Custom Tracking: RTR-4697 - Flood Lights" in rendered


def test_run_plan_command_json_output(capsys: pytest.CaptureFixture[str]) -> None:
    code = run_plan_command(
        "RTR-4738",
        issue_type="Task",
        summary="Interface foundation",
        as_json=True,
    )
    assert code == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["fitness_exam"]["verdict"] == "cleared_standalone"
    assert data["fitness_exam"]["issue_key"] == "RTR-4738"


def test_run_plan_command_file_input(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    json_issue = tmp_path / "issue.json"
    json_issue.write_text(
        json.dumps(
            {
                "key": "RTR-4697",
                "issuetype": {"name": "Story"},
                "summary": "Cockpit flood lights",
                "description": "Lighting models mode selection",
            }
        ),
        encoding="utf-8",
    )
    code = run_plan_command(str(json_issue), check_only=True)
    assert code == 1  # Story requires decomposition, non-zero on check_only
    captured = capsys.readouterr()
    assert "REFERRED_PRE_SURGERY" in captured.out


def test_cli_plan_subcommand_dispatch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import robomate.cli as cli

    monkeypatch.setattr(
        "sys.argv",
        [
            "robomate",
            "plan",
            "RTR-4738",
            "--issue-type",
            "Task",
            "--summary",
            "Interface foundation",
            "--check-only",
        ],
    )
    cli.main()
    captured = capsys.readouterr()
    assert "Denise: Fitness-for-Work Examination" in captured.out
    assert "CLEARED_STANDALONE" in captured.out
