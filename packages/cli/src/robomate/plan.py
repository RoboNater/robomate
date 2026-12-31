"""Denise's Fitness-for-Work and Pre-Surgery Planning Engine for Robomate.

Provides pre-run examination and surgical planning for work items:
1. Fitness-for-Work Exam (Medical Clearance):
   - Assesses whether an issue is cleared for standalone PR duty (~300-500 LOC + tests),
     or presents with complexity requiring pre-surgery decomposition.
   - Categorizes issue hierarchy (Epic/Feature container vs. Story vs. Task vs. Bug).
2. Pre-Surgery Check & Decomposition:
   - Decomposes Stories into discrete, low-risk surgical steps (Foundation -> Behaviors ->
     Secondary Controls -> Electrical Dependencies -> Subsystem I/O -> Integration/Handoff).
   - Generates surgical tracking ledgers from templates with DoR/DoD and ASCII dependency graphs.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from agent_hub_common.stdio import escape_unencodable_output


class IssueHierarchy(StrEnum):
    """Jira issue hierarchy classification."""

    EPIC = "epic"
    FEATURE = "feature"
    STORY = "story"
    TASK = "task"
    SUBTASK = "subtask"
    BUG = "bug"
    UNKNOWN = "unknown"


class FitnessVerdict(StrEnum):
    """Denise's fitness-for-work examination verdict."""

    CLEARED_STANDALONE = "cleared_standalone"
    REFERRED_PRE_SURGERY = "referred_pre_surgery"
    REJECTED_OUT_OF_SCOPE = "rejected_out_of_scope"


@dataclass(frozen=True)
class FitnessExam:
    """Findings from Denise's fitness-for-work examination."""

    issue_key: str
    issue_type: str
    summary: str
    hierarchy: IssueHierarchy
    verdict: FitnessVerdict
    diagnoses: list[str]
    estimated_loc: int
    prescription: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_key": self.issue_key,
            "issue_type": self.issue_type,
            "summary": self.summary,
            "hierarchy": self.hierarchy.value,
            "verdict": self.verdict.value,
            "diagnoses": self.diagnoses,
            "estimated_loc": self.estimated_loc,
            "prescription": self.prescription,
        }


@dataclass(frozen=True)
class SurgicalStep:
    """A decomposed, bounded surgical procedure (Task)."""

    step_number: int
    title: str
    slug: str
    summary: str
    description: str
    blocked_by: list[int]
    branch_name: str
    estimated_loc: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_number": self.step_number,
            "title": self.title,
            "slug": self.slug,
            "summary": self.summary,
            "description": self.description,
            "blocked_by": self.blocked_by,
            "branch_name": self.branch_name,
            "estimated_loc": self.estimated_loc,
        }


@dataclass(frozen=True)
class SurgicalPlan:
    """Pre-surgery operational plan and decomposition for a Story."""

    story_key: str
    story_title: str
    parent_feature_key: str | None
    parent_feature_title: str | None
    steps: list[SurgicalStep]
    dependency_graph: str
    dor_checklist: list[str]
    dod_checklist: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "story_key": self.story_key,
            "story_title": self.story_title,
            "parent_feature_key": self.parent_feature_key,
            "parent_feature_title": self.parent_feature_title,
            "steps": [s.to_dict() for s in self.steps],
            "dependency_graph": self.dependency_graph,
            "dor_checklist": self.dor_checklist,
            "dod_checklist": self.dod_checklist,
        }


ARCHITECTURAL_DOMAINS: list[tuple[str, re.Pattern[str]]] = [
    (
        "state_machine",
        re.compile(r"\b(state\s+machine|mode\s+selection|states?|transitions?)\b", re.I),
    ),
    (
        "hardware_io",
        re.compile(r"\b(rotary|potentiometer|switch|knob|panel|controls?|inputs?)\b", re.I),
    ),
    (
        "electrical",
        re.compile(
            r"\b(electrical|power|bus|power-loss|restoration|voltage|unpowered)\b",
            re.I,
        ),
    ),
    (
        "intensity_dimming",
        re.compile(r"\b(dimming|intensity|brightness|variable\s+intensity)\b", re.I),
    ),
    (
        "external_interface",
        re.compile(
            r"\b(visual\s+interface|consuming\s+subsystem|fuse|cockpit\s+i/o)\b",
            re.I,
        ),
    ),
    (
        "integration_handoff",
        re.compile(r"\b(smoke\s+test|handoff|integration|full\s+test\s+suite)\b", re.I),
    ),
]


def classify_issue_type(type_name: str | None) -> IssueHierarchy:
    """Classify Jira issue type into IssueHierarchy."""
    if not type_name:
        return IssueHierarchy.UNKNOWN
    cleaned = type_name.strip().lower().replace("-", " ").replace("_", " ")
    if "epic" in cleaned:
        return IssueHierarchy.EPIC
    if "feature" in cleaned:
        return IssueHierarchy.FEATURE
    if "story" in cleaned:
        return IssueHierarchy.STORY
    if "sub task" in cleaned or "subtask" in cleaned:
        return IssueHierarchy.SUBTASK
    if "task" in cleaned:
        return IssueHierarchy.TASK
    if "bug" in cleaned or "defect" in cleaned or "incident" in cleaned:
        return IssueHierarchy.BUG
    return IssueHierarchy.UNKNOWN


def examine_fitness_for_work(
    issue_key: str,
    issue_type: str,
    summary: str,
    description: str = "",
) -> FitnessExam:
    """Conduct Denise's fitness-for-work examination on a proposed work item."""
    hierarchy = classify_issue_type(issue_type)
    diagnoses: list[str] = []

    # 1. Macro-hierarchy check: Epic or Feature
    if hierarchy in (IssueHierarchy.EPIC, IssueHierarchy.FEATURE):
        diagnoses.append(
            f"Candidate is a macro-capability container ({hierarchy.value.upper()}). "
            "Direct PR admission denied. Must be decomposed into Stories first."
        )
        return FitnessExam(
            issue_key=issue_key,
            issue_type=issue_type,
            summary=summary,
            hierarchy=hierarchy,
            verdict=FitnessVerdict.REJECTED_OUT_OF_SCOPE,
            diagnoses=diagnoses,
            estimated_loc=2000,
            prescription="Decompose Feature/Epic into deliverable Stories in Jira.",
        )

    # 2. Story-level check
    if hierarchy == IssueHierarchy.STORY:
        diagnoses.append(
            f"Candidate is a Story ({issue_key}). Standard protocol forbids "
            "working Stories in a single PR run. Pre-surgery decomposition required."
        )
        return FitnessExam(
            issue_key=issue_key,
            issue_type=issue_type,
            summary=summary,
            hierarchy=hierarchy,
            verdict=FitnessVerdict.REFERRED_PRE_SURGERY,
            diagnoses=diagnoses,
            estimated_loc=1200,
            prescription=(
                f"Perform pre-surgery check: `robomate plan --pre-op {issue_key}` "
                "to generate child tasks and surgical tracking ledger."
            ),
        )

    # 3. Tasks, Subtasks, Bugs: check for scope bloating / complexity
    detected_domains: list[str] = []
    combined_text = f"{summary}\n{description}"
    for domain_name, pattern in ARCHITECTURAL_DOMAINS:
        if pattern.search(combined_text):
            detected_domains.append(domain_name)

    ac_matches = re.findall(
        r"(?:^|\n)\s*(?:-\s*\[\s*\]|[-*]\s+|\d+\.\s+)(.*?)(?=\n|$)",
        description,
    )
    explicit_ac_count = len(ac_matches)

    base_loc = 120
    loc_per_ac = 75
    loc_per_domain = 100
    estimated_loc = (
        base_loc + (explicit_ac_count * loc_per_ac) + (len(detected_domains) * loc_per_domain)
    )

    if len(detected_domains) >= 3:
        diagnoses.append(
            f"Scope spans {len(detected_domains)} architectural domains: "
            f"{', '.join(detected_domains)}. Violates single-concern principle."
        )
    if explicit_ac_count > 5:
        diagnoses.append(
            f"Candidate carries {explicit_ac_count} acceptance criteria. "
            "Exceeds single-session focus budget (target <= 4)."
        )
    if estimated_loc > 600:
        diagnoses.append(
            f"Estimated scope (~{estimated_loc} LOC + tests) exceeds PR budget (300-500 LOC)."
        )

    if diagnoses:
        return FitnessExam(
            issue_key=issue_key,
            issue_type=issue_type,
            summary=summary,
            hierarchy=hierarchy,
            verdict=FitnessVerdict.REFERRED_PRE_SURGERY,
            diagnoses=diagnoses,
            estimated_loc=estimated_loc,
            prescription=f"Decompose Task '{issue_key}' into 2 or more focused sub-tasks.",
        )

    return FitnessExam(
        issue_key=issue_key,
        issue_type=issue_type,
        summary=summary,
        hierarchy=hierarchy,
        verdict=FitnessVerdict.CLEARED_STANDALONE,
        diagnoses=[
            f"Issue '{issue_key}' is fit for work in a single PR (~{estimated_loc} LOC est.).",
            f"Focused domain: {', '.join(detected_domains) or 'isolated task'}.",
        ],
        estimated_loc=estimated_loc,
        prescription=f"Fit for duty. Proceed with: `robomate submit --issue {issue_key}`",
    )


def conduct_pre_surgery_check(
    story_key: str,
    story_summary: str,
    parent_feature_key: str | None = None,
    parent_feature_title: str | None = None,
) -> SurgicalPlan:
    """Prepare a 6-stage surgical decomposition plan and pre-op checklist for a Story."""
    steps = [
        SurgicalStep(
            step_number=1,
            title=f"{story_key} - Interface and State Foundation",
            slug="interface-foundation",
            summary="Define data structures, control inputs, and initialization/reset state.",
            description=(
                f"Define foundation interfaces and state representations for {story_summary}. "
                "Delivers the header and types required by downstream tasks."
            ),
            blocked_by=[],
            branch_name=f"feature/{story_key}-interface-foundation",
            estimated_loc=250,
        ),
        SurgicalStep(
            step_number=2,
            title=f"{story_key} - Primary Behavioral Logic",
            slug="primary-logic",
            summary="Implement primary switch and mode transition logic.",
            description=(
                f"Implement core behavioral transitions and mode selections for {story_summary}. "
                "Suppresses outputs when unpowered."
            ),
            blocked_by=[1],
            branch_name=f"feature/{story_key}-primary-logic",
            estimated_loc=320,
        ),
        SurgicalStep(
            step_number=3,
            title=f"{story_key} - Variable Controls and Scaling",
            slug="variable-controls",
            summary="Implement continuous rotary/variable controls and boundary clamping.",
            description=(
                f"Implement continuous input scaling, range normalization, and boundary clamping "
                f"for {story_summary}."
            ),
            blocked_by=[1],
            branch_name=f"feature/{story_key}-variable-controls",
            estimated_loc=280,
        ),
        SurgicalStep(
            step_number=4,
            title=f"{story_key} - Electrical and Power Lifecycle Dependencies",
            slug="electrical-dependencies",
            summary="Implement power-loss, bus drop, and restoration behaviors.",
            description=(
                f"Implement electrical power dependency, power-cycle retention, and reset behavior "
                f"for {story_summary}."
            ),
            blocked_by=[2, 3],
            branch_name=f"feature/{story_key}-electrical-dependencies",
            estimated_loc=260,
        ),
        SurgicalStep(
            step_number=5,
            title=f"{story_key} - Consuming Subsystem Interface",
            slug="subsystem-interface",
            summary="Package state output for consuming visual/cockpit subsystems.",
            description=(
                f"Format and package processed output data for visual systems or cockpit I/O "
                f"for {story_summary}."
            ),
            blocked_by=[2, 3],
            branch_name=f"feature/{story_key}-subsystem-interface",
            estimated_loc=240,
        ),
        SurgicalStep(
            step_number=6,
            title=f"{story_key} - Integration, DoD Verification, and Handoff",
            slug="integration-handoff",
            summary="Assemble final baseline, verify Story DoD, and hand off to smoke test.",
            description=(
                f"Integrate all steps, execute aggregate verification, satisfy Story DoD for "
                f"{story_summary}, and produce smoke test handoff package."
            ),
            blocked_by=[1, 2, 3, 4, 5],
            branch_name=f"feature/{story_key}-integration",
            estimated_loc=200,
        ),
    ]

    dep_graph = (
        "Task 1: Interface & State Foundation\n"
        "  |--> Task 2: Primary Behavioral Logic\n"
        "  |      |--> Task 4: Electrical Dependencies\n"
        "  |      +--> Task 5: Consuming Subsystem Interface\n"
        "  |--> Task 3: Variable Controls & Scaling\n"
        "  |      |--> Task 4: Electrical Dependencies\n"
        "  |      +--> Task 5: Consuming Subsystem Interface\n"
        "  |\n"
        "  +-----------------------------> Task 6: Integration & Handoff\n"
        "                                  (blocked by all of 1-5)"
    )

    dor_items = [
        f"Release functions and deferred items for {story_summary} explicitly identified",
        "Applicable manual revisions, TOR paragraphs, and Cameo model paths confirmed",
        "Pre-op discrepancies between sources resolved or dispositioned",
        "Initialization/reset states and electrical power restoration behavior agreed",
        "Interface data types, units, and downstream consumer contracts agreed",
    ]

    dod_items = [
        f"Behaviors and interfaces for {story_summary} implemented and traceable to agreed sources",
        "Software interfaces and ownership boundaries documented and implemented",
        "Code reviewed, merged into development baseline, and builds successfully",
        "Developer unit tests pass for all modes, boundaries, and power lifecycle states",
        "Deviations, assumptions, and limitations documented and dispositioned",
        "Build, configuration, interface docs, and test evidence handed off to smoke test",
    ]

    return SurgicalPlan(
        story_key=story_key,
        story_title=story_summary,
        parent_feature_key=parent_feature_key,
        parent_feature_title=parent_feature_title,
        steps=steps,
        dependency_graph=dep_graph,
        dor_checklist=dor_items,
        dod_checklist=dod_items,
    )


def render_surgical_tracking_ledger(
    plan: SurgicalPlan,
    template_path: Path | None = None,
) -> str:
    """Render a markdown surgical tracking ledger from the surgical plan."""
    now_str = datetime.now(UTC).strftime("%Y-%m-%d")

    if template_path and template_path.is_file():
        template_text = template_path.read_text(encoding="utf-8")
        rendered = template_text.replace("{{STORY_KEY}}", plan.story_key)
        rendered = rendered.replace("{{STORY_TITLE}}", plan.story_title)
        rendered = rendered.replace("{{FEATURE_KEY}}", plan.parent_feature_key or "FEATURE-KEY")
        rendered = rendered.replace(
            "{{FEATURE_TITLE}}", plan.parent_feature_title or "Parent Feature"
        )
        rendered = rendered.replace("{{DATE}}", now_str)
        rendered = rendered.replace("{{CURRENT_STATUS}}", "Authorize Work")
        rendered = rendered.replace("{{FIX_VERSION}}", "Release 1.0")
        rendered = rendered.replace("{{LABELS}}", "")
        return rendered

    lines: list[str] = [
        f"# {plan.story_key} — {plan.story_title}: Surgical Tracking Ledger",
        "",
        "> **This pre-surgery ledger is maintained by agents working on this story. "
        "Update status, log decisions, and record blockers here as work progresses.**",
        "",
        "## Story Overview",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| **Jira Key** | {plan.story_key} |",
        f"| **Summary** | {plan.story_title} |",
        f"| **Parent Feature** | {plan.parent_feature_key or 'None'} |",
        "| **Status** | Authorize Work |",
        f"| **Examined** | {now_str} (Denise Fitness-for-Work Exam) |",
        "",
        "## Pre-Surgery Clearance (Definition of Ready)",
        "",
    ]
    for item in plan.dor_checklist:
        lines.append(f"- [ ] {item}")
    lines.extend(
        [
            "",
            "## Post-Operative Criteria (Definition of Done)",
            "",
        ]
    )
    for item in plan.dod_checklist:
        lines.append(f"- [ ] {item}")

    lines.extend(
        [
            "",
            "---",
            "",
            "## Surgical Steps (Sub-Feature Decomposition)",
            "",
        ]
    )

    for step in plan.steps:
        blocked_str = ", ".join(f"Task {b}" for b in step.blocked_by) if step.blocked_by else "None"
        lines.extend(
            [
                f"### Step {step.step_number}: {step.title.replace(f'{plan.story_key} - ', '')}",
                "",
                "| Field | Value |",
                "|---|---|",
                "| **Jira Key** | _TBD (To be created in Jira)_ |",
                "| **Status** | NOT STARTED |",
                f"| **Blocked By** | {blocked_str} |",
                f"| **Branch** | `{step.branch_name}` |",
                f"| **Est. Scope** | ~{step.estimated_loc} LOC |",
                "",
                f"**Summary:** {step.summary}",
                "",
                f"{step.description}",
                "",
                "---",
                "",
            ]
        )

    lines.extend(
        [
            "## Dependency Graph",
            "",
            "```",
            plan.dependency_graph,
            "```",
            "",
            "## Surgical Decision Log",
            "",
            "| Date | Task | Decision | Rationale |",
            "|---|---|---|---|",
            (
                f"| {now_str} | Pre-Op | Decomposed into {len(plan.steps)} steps | "
                "Denise pre-surgery clearance |"
            ),
            "",
            "## Blockers and Open Questions",
            "",
            "| ID | Task | Question / Blocker | Status | Resolution |",
            "|---|---|---|---|---|",
            "| Q1 | Task 1 | Verify baseline branch and Cameo interface contracts | OPEN | |",
            "",
            "## Agent Session Log",
            "",
            "| Date | Agent Session | Task | Action | Outcome |",
            "|---|---|---|---|---|",
            (
                f"| {now_str} | Denise Pre-Op | Story Clearance | Pre-surgery exam | "
                "Cleared for Jira task creation |"
            ),
            "",
        ]
    )

    return "\n".join(lines)


def run_plan_command(
    issue_identifier: str,
    *,
    issue_type: str | None = None,
    summary: str | None = None,
    description: str | None = None,
    check_only: bool = False,
    as_json: bool = False,
    output_tracking: str | None = None,
    template_path: str | None = None,
) -> int:
    """Execute Denise's plan command for an issue or statement."""
    escape_unencodable_output()
    path = Path(issue_identifier)
    if path.is_file():
        content = path.read_text(encoding="utf-8")
        if path.suffix == ".json":
            try:
                data = json.loads(content)
                issue_key = str(data.get("key") or path.stem)
                issue_type = str(
                    data.get("issuetype", {}).get("name")
                    or data.get("issue_type")
                    or issue_type
                    or "Task"
                )
                summary = str(data.get("summary") or summary or issue_key)
                description = str(data.get("description") or description or "")
            except Exception:
                issue_key = path.stem
                summary = summary or path.stem
                description = content
        else:
            issue_key = path.stem
            summary = summary or path.stem
            description = content
    else:
        issue_key = issue_identifier
        summary = summary or issue_identifier
        description = description or ""

    eff_issue_type = issue_type or "Task"
    exam = examine_fitness_for_work(
        issue_key=issue_key,
        issue_type=eff_issue_type,
        summary=summary,
        description=description,
    )

    plan: SurgicalPlan | None = None
    if exam.verdict == FitnessVerdict.REFERRED_PRE_SURGERY or not check_only:
        plan = conduct_pre_surgery_check(story_key=issue_key, story_summary=summary)

    if as_json:
        payload: dict[str, Any] = {
            "fitness_exam": exam.to_dict(),
        }
        if plan:
            payload["surgical_plan"] = plan.to_dict()
        print(json.dumps(payload, indent=2))
        return 0 if exam.verdict == FitnessVerdict.CLEARED_STANDALONE else 1

    print(f"=== Denise: Fitness-for-Work Examination ({exam.issue_key}) ===")
    print(f"Candidate:     {exam.issue_key} [{exam.issue_type}] ({exam.hierarchy.value})")
    print(f"Summary:       {exam.summary}")
    print(f"Exam Verdict:  {exam.verdict.value.upper()}")
    print(f"Est. Size:     ~{exam.estimated_loc} LOC + tests")
    print("\nClinical Diagnoses:")
    for diagnosis in exam.diagnoses:
        print(f"  * {diagnosis}")
    print(f"\nPrescription:\n  {exam.prescription}")

    if output_tracking and plan:
        tmpl = Path(template_path) if template_path else None
        rendered = render_surgical_tracking_ledger(plan, template_path=tmpl)
        out_path = Path(output_tracking)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        print(f"\nGenerated surgical tracking ledger: {out_path}")

    elif plan and not check_only and exam.verdict == FitnessVerdict.REFERRED_PRE_SURGERY:
        print("\n=== Pre-Surgery Plan & Sub-Feature Decomposition ===")
        for step in plan.steps:
            blocked = (
                f"(blocked by {', '.join(str(b) for b in step.blocked_by)})"
                if step.blocked_by
                else "(unblocked)"
            )
            print(f"  Step {step.step_number}: {step.title} {blocked} [~{step.estimated_loc} LOC]")
        print("\nDependency Graph:")
        print(plan.dependency_graph)

    return 0 if exam.verdict == FitnessVerdict.CLEARED_STANDALONE else 1
