"""Project typed, run-scoped evidence for the operator report and status headline."""

from __future__ import annotations

import json
import re
from contextlib import suppress
from dataclasses import dataclass, field
from sqlite3 import Connection, Row
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from agent_hub_common import (
    UNKNOWN,
    CloseoutContext,
    CloseoutResult,
    ImplementerResult,
    ReviewerResult,
    TaskResult,
    TaskRole,
    TaskState,
    WorkflowPolicy,
    WorkflowStatus,
)
from agent_hub_common.models import CloseoutItem, CloseoutStepResult
from pydantic import ValidationError

from .closeout_export import HEADER, fenced, retrospective_rows, status_projection
from .closeout_export import render as render_retrospective
from .stored_results import read_result, task_history

if TYPE_CHECKING:
    from .store import AgentRecord, HubStore

# The migration for pre-v22 workflows can append a decimal collision suffix.
_RUN_ID = re.compile(r"[0-9]{8}_[0-9a-f]{8}[0-9]*")


def validate_run_id(run_id: object) -> str:
    if not isinstance(run_id, str) or _RUN_ID.fullmatch(run_id) is None:
        raise ValueError("invalid run ID; expected YYYYMMDD_ and eight lowercase hex digits")
    return run_id


@dataclass(frozen=True, slots=True)
class TaskEvidence:
    ordinal: int
    id: str
    role: str
    state: str
    assignee: str | None
    head_sha: str | None
    result: TaskResult | None
    context: CloseoutContext | None

    @classmethod
    def from_row(cls, row: Row) -> TaskEvidence:
        context = None
        if row["closeout_context_json"] is not None:
            with suppress(ValidationError):
                context = CloseoutContext.model_validate_json(row["closeout_context_json"])
        return cls(
            row["ordinal"],
            row["id"],
            row["role"],
            row["state"],
            row["assignee"],
            row["pr_head_sha"],
            read_result(row),
            context,
        )


FindingState = Literal[
    "unresolved", "resolved by implementer", "disputed, unresolved", "disposition recorded"
]


@dataclass(frozen=True, slots=True)
class FindingObservation:
    task_id: str
    severity: str
    text: str
    review_url: str | None


@dataclass(frozen=True, slots=True)
class FindingResponse:
    task_id: str
    detail: str
    head_sha: str | None
    pr_url: str | None


@dataclass(slots=True)
class FindingHistory:
    events: list[FindingObservation | FindingResponse | CloseoutItem] = field(default_factory=list)
    state: FindingState = "unresolved"


DeliveryState = Literal["pending", "merged", "pr_open", "not_recorded", "abandoned"]


class ReportHeadline(TypedDict):
    delivery_state: DeliveryState
    unresolved_findings: int
    incomplete_closeout_steps: int | None


@dataclass(slots=True)
class RunEvidence:
    headline: ReportHeadline
    policy: WorkflowPolicy | None
    reviews: list[TaskEvidence]
    findings: dict[str, FindingHistory]
    closeout_task: TaskEvidence | None
    closeout_result: CloseoutResult | None
    other_items: list[CloseoutItem]


def read_evidence(connection: Connection, workflow: Row) -> RunEvidence:
    """Read one workflow's results in completion order within the caller's snapshot."""
    try:
        policy = WorkflowPolicy.model_validate_json(workflow["policy_json"])
    except ValidationError:
        policy = None
    history = [TaskEvidence.from_row(row) for row in task_history(connection, workflow["id"])]
    closeout_tasks = [task for task in history if task.role == TaskRole.CLOSEOUT]
    closeout_task = max(closeout_tasks, key=lambda task: task.ordinal, default=None)
    closeout_result = None
    for task in closeout_tasks:
        if (
            isinstance(task.result, CloseoutResult)
            and task.state == TaskState.COMPLETED
            and task.result.outcome == "completed"
        ):
            closeout_task, closeout_result = task, task.result

    reviews = []
    other_items = []
    findings: dict[str, FindingHistory] = {}
    for task in history:
        result = task.result
        if task.role == TaskRole.REVIEWER:
            reviews.append(task)
        if isinstance(result, ReviewerResult):
            for severity, group in (
                ("blocking", result.blocking_findings),
                ("nonblocking", result.nonblocking_findings),
            ):
                for finding in group:
                    entry = findings.setdefault(finding.id, FindingHistory())
                    entry.events.append(
                        FindingObservation(task.id, severity, finding.text, result.review_url)
                    )
                    entry.state = "unresolved"
        elif isinstance(result, ImplementerResult):
            resolved = set(result.resolved_finding_ids or [])
            disputed = set(result.disputed_finding_ids or [])
            for finding_id in sorted((resolved | disputed) & findings.keys()):
                entry = findings[finding_id]
                if finding_id in disputed:
                    entry.state = "disputed, unresolved"
                    detail = (
                        "resolved and disputed in the same result"
                        if finding_id in resolved
                        else "disputed"
                    )
                else:
                    entry.state = "resolved by implementer"
                    detail = "resolved"
                entry.events.append(
                    FindingResponse(task.id, detail, result.head_sha, result.pr_url)
                )
        elif task is closeout_task and closeout_result is not None:
            for item in closeout_result.items:
                if item.source in findings:
                    entry = findings[item.source]
                    entry.events.append(item)
                    entry.state = "disposition recorded"
                else:
                    other_items.append(item)

    incomplete = None
    if closeout_result is not None:
        incomplete = sum(not step.done for step in closeout_result.steps)
        if closeout_task is not None and closeout_task.context is not None:
            recorded = {step.index for step in closeout_result.steps}
            incomplete += sum(step.index not in recorded for step in closeout_task.context.steps)
    elif policy is not None and not policy.closeout:
        incomplete = 0
    elif closeout_task is not None and closeout_task.context is not None:
        incomplete = len(closeout_task.context.steps)
    delivery: DeliveryState
    if workflow["status"] == WorkflowStatus.ABANDONED:
        delivery = "abandoned"
    elif workflow["status"] != WorkflowStatus.DONE:
        delivery = "pending"
    elif workflow["delivery_verified_at"] is None:
        delivery = "not_recorded"
    elif workflow["delivery_merged_sha"] is not None:
        delivery = "merged"
    else:
        delivery = "pr_open"
    return RunEvidence(
        {
            "delivery_state": delivery,
            "unresolved_findings": sum(
                entry.state in ("unresolved", "disputed, unresolved") for entry in findings.values()
            ),
            "incomplete_closeout_steps": incomplete,
        },
        policy,
        sorted(reviews, key=lambda task: task.ordinal),
        findings,
        closeout_task,
        closeout_result,
        other_items,
    )


@dataclass(frozen=True, slots=True)
class Abandonment:
    reason: str
    actor: str
    at: str
    tasks: list[dict[str, Any]]
    canceled_task_ids: list[str]
    questions: list[dict[str, Any]]
    pr_state: str | None
    branch: str | None
    counter_obligation: str | None


@dataclass(frozen=True, slots=True)
class ModelUsage:
    harness: str
    provider: str
    model: str
    effort: str
    first_seen: str | None = None

    def key(self) -> tuple[str, str, str, str]:
        return (self.harness, self.provider, self.model, self.effort)


@dataclass(frozen=True, slots=True)
class RunReport:
    run_id: str
    status: str
    created: str
    statement_sha256: str | None
    statement_source: str | None
    statement_link: str | None
    pr_url: str | None
    approved_sha: str | None
    merged_sha: str | None
    agents: list[tuple[str, AgentRecord | None]]
    retrospectives: dict[str, Any]
    retrospective_rows: list[Row]
    evidence: RunEvidence
    abandonment: Abandonment | None
    agent_models: dict[str, list[ModelUsage]] = field(default_factory=dict)

    def abandonment_manifest(self) -> dict[str, Any]:
        abandoned = self.abandonment
        assert abandoned is not None
        expected, recorded = _closeout_steps(self.evidence)
        return {
            "completed": abandoned.at,
            "abandoned_at": abandoned.at,
            "abandoned_by": abandoned.actor,
            "abandonment_reason": abandoned.reason,
            "branch": abandoned.branch,
            "delivery_state": "abandoned",
            "pr_url": self.pr_url,
            "pr_state": abandoned.pr_state,
            "merged_sha": self.merged_sha,
            "tasks": abandoned.tasks,
            "canceled_task_ids": abandoned.canceled_task_ids,
            "retrospectives": {
                key: self.retrospectives[key] for key in ("state", "submitted", "missing")
            },
            "findings": {
                finding_id: {
                    "status": finding.state,
                    "dispositions": [
                        event.model_dump(mode="json")
                        for event in finding.events
                        if isinstance(event, CloseoutItem)
                    ],
                }
                for finding_id, finding in self.evidence.findings.items()
            },
            "closeout_steps": [
                {
                    "index": index,
                    "description": expected.get(index),
                    "result": recorded[index].model_dump(mode="json")
                    if index in recorded
                    else None,
                }
                for index in sorted(expected.keys() | recorded.keys())
            ],
            "counter_obligation": abandoned.counter_obligation,
        }


def snapshot(store: HubStore, connection: Connection, workflow: Row) -> RunReport:
    """Load only this workflow's facts, without reading exports or querying a forge."""
    from .store import ConflictError, DeliveryBinding, _agent, _delivery_binding, _recorded_merge

    workflow_id = workflow["id"]
    evidence = read_evidence(connection, workflow)
    source, issue = store._statement_reference(connection, workflow["statement_sha256"])
    statement_link = _statement_link(store, source, issue)
    try:
        binding = _delivery_binding(connection, workflow)
    except ConflictError:
        # Conflicting legacy results still have their own review and work references.
        binding = DeliveryBinding()
    pr_url = binding.pr_url
    abandonment = None
    if workflow["status"] == WorkflowStatus.ABANDONED:
        abandonment, pr_url = _abandoned_evidence(connection, workflow, pr_url)
    merged_sha = workflow["delivery_merged_sha"]
    if workflow["delivery_verified_at"] is None and pr_url is not None:
        merged_sha = _recorded_merge(connection, workflow_id, pr_url)
    agents = [
        (row["participant"], _agent(row) if row["name"] is not None else None)
        for row in connection.execute(
            "SELECT participant, agent.* FROM ("
            " SELECT author AS participant FROM closeout_expected WHERE workflow_id = ?"
            " UNION SELECT assignee FROM task WHERE workflow_id = ? AND assignee IS NOT NULL"
            ") LEFT JOIN agent ON agent.name = participant ORDER BY participant",
            (workflow_id, workflow_id),
        )
    ]
    agent_models = _agent_model_history(connection, workflow, agents)
    return RunReport(
        validate_run_id(workflow["run_id"]),
        workflow["status"],
        workflow["created"],
        workflow["statement_sha256"],
        source,
        statement_link,
        pr_url,
        binding.approved_sha,
        merged_sha,
        agents,
        status_projection(store, connection, workflow, store.clock()),
        retrospective_rows(connection, workflow_id),
        evidence,
        abandonment,
        agent_models,
    )


def _profile_field(value: object) -> str:
    return value.strip() if isinstance(value, str) and value.strip() else UNKNOWN


def _agent_model_history(
    connection: Connection,
    workflow: Row,
    agents: list[tuple[str, AgentRecord | None]],
) -> dict[str, list[ModelUsage]]:
    """Ordered model history per participating agent for this workflow (#263)."""

    workflow_id = str(workflow["id"])
    created = str(workflow["created"])
    participants = {name for name, _ in agents}
    if not participants:
        return {}
    pre_workflow: dict[str, ModelUsage | None] = {}
    in_workflow: dict[str, list[ModelUsage]] = {name: [] for name in participants}
    for row in connection.execute(
        "SELECT kind, payload_json, workflow_id, ts FROM event"
        " WHERE kind IN ('agent_checked_in', 'agent_released') ORDER BY id ASC"
    ):
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        name = payload.get("agent")
        if not isinstance(name, str) or name not in participants:
            continue
        row_wf = row["workflow_id"]
        ts = row["ts"] if isinstance(row["ts"], str) and row["ts"] else None
        if row["kind"] == "agent_released":
            if row_wf != workflow_id and ts is not None and ts <= created:
                pre_workflow[name] = None
            continue
        entry = ModelUsage(
            _profile_field(payload.get("harness")),
            _profile_field(payload.get("provider")),
            _profile_field(payload.get("model")),
            _profile_field(payload.get("effort")),
            ts,
        )
        if row_wf == workflow_id:
            in_workflow[name].append(entry)
        elif ts is not None and ts <= created:
            pre_workflow[name] = entry

    history: dict[str, list[ModelUsage]] = {}
    for name, agent in agents:
        raw: list[ModelUsage] = []
        initial = pre_workflow.get(name)
        if initial is not None:
            raw.append(initial)
        raw.extend(in_workflow[name])
        deduped: list[ModelUsage] = []
        for entry in raw:
            if not deduped or deduped[-1].key() != entry.key():
                deduped.append(entry)
        if not deduped and agent is not None:
            fallback = ModelUsage(
                _profile_field(agent.harness),
                _profile_field(agent.provider),
                _profile_field(agent.model),
                _profile_field(agent.effort),
            )
            if any(part != UNKNOWN for part in fallback.key()):
                deduped.append(fallback)
        if deduped:
            history[name] = deduped
    return history


def _format_model_usage(entry: ModelUsage) -> str:
    parts = [part for part in (entry.harness, entry.provider, entry.model) if part != UNKNOWN]
    line = " / ".join(parts) if parts else UNKNOWN
    if entry.effort != UNKNOWN:
        line += f" (effort: {entry.effort})"
    if entry.first_seen is not None:
        line += f" (since {entry.first_seen})"
    return line


def _abandoned_evidence(
    connection: Connection, workflow: Row, pr_url: str | None
) -> tuple[Abandonment, str | None]:
    from .store import _pr_key

    workflow_id = workflow["id"]
    reading = next(
        (
            row
            for row in connection.execute(
                "SELECT pr_url, pr_state FROM gate_reading WHERE workflow_id = ?"
                " AND pr_state IS NOT NULL AND error_code IS NULL ORDER BY id DESC",
                (workflow_id,),
            )
            if pr_url is None or _pr_key(row["pr_url"]) == _pr_key(pr_url)
        ),
        None,
    )
    if reading is not None and pr_url is None:
        pr_url = reading["pr_url"]
    tasks = [
        dict(row)
        for row in connection.execute(
            "SELECT id, role, title, assignee, state FROM task"
            " WHERE workflow_id = ? ORDER BY rowid",
            (workflow_id,),
        )
    ]
    canceled = [
        json.loads(row["payload_json"])["task_id"]
        for row in connection.execute(
            "SELECT payload_json FROM event WHERE workflow_id = ? AND kind = 'task_canceled'"
            " ORDER BY id",
            (workflow_id,),
        )
    ]
    questions = [
        dict(row)
        for row in connection.execute(
            "SELECT id, asked, actor, question, answer, answered, answered_by, withdrawn,"
            " withdrawn_by, withdrawal_reason FROM operator_question WHERE workflow_id = ?"
            " ORDER BY id",
            (workflow_id,),
        )
    ]
    # The run records a possible reservations target in its statement. The hub
    # cannot inspect the forge to determine whether a claim is still open.
    counter_obligation = None
    if re.search(r"\breservations\b|\bshared counter\b", workflow["goal"], re.IGNORECASE):
        counter_obligation = (
            "Counter claim status is unverified. Route any outstanding claim through Alice "
            "and the operator for release or closeout."
        )
    return Abandonment(
        workflow["abandonment_reason"],
        workflow["abandoned_by"],
        workflow["abandoned_at"],
        tasks,
        canceled,
        questions,
        None if reading is None else reading["pr_state"],
        workflow["branch"],
        counter_obligation,
    ), pr_url


def _statement_link(store: HubStore, source: str | None, issue: str | None) -> str | None:
    if source is not None and source.startswith("https://"):
        return source
    # A generated issue statement names an issue of the selected repository.
    if source == "submit:issue" and store.issue_url_base is not None and issue is not None:
        return f"{store.issue_url_base}{issue}"
    return None


class ReportMarkdown:
    def __init__(self, title: str) -> None:
        self.lines = [title, "", HEADER, ""]

    def section(self, title: str) -> None:
        self.lines.extend([title, ""])

    def value(self, label: str, value: str | None) -> None:
        self.lines.extend([label, "", "not recorded" if value is None else fenced(value), ""])

    def field(self, label: str, value: str | int | None) -> None:
        # Only controlled labels and values use this inline representation.
        self.lines.extend([f"{label} · {'not recorded' if value is None else value}", ""])

    def text(self) -> str:
        return "\n".join(self.lines)


def render(report: RunReport) -> str:
    evidence = report.evidence
    phase = "Final" if report.status in (WorkflowStatus.DONE, WorkflowStatus.ABANDONED) else "Draft"
    out = ReportMarkdown(f"# {phase} run report")
    out.value("Run ID", report.run_id)
    out.value("Workflow status", report.status)
    out.value("Created", report.created)
    out.field(
        "Delivery",
        "no delivery asserted" if report.abandonment else evidence.headline["delivery_state"],
    )
    out.field("Unresolved findings", evidence.headline["unresolved_findings"])
    out.field("Incomplete closeout steps", evidence.headline["incomplete_closeout_steps"])
    out.value("PR/MR", report.pr_url)
    out.value("Approved head SHA", report.approved_sha)
    out.value("Merged SHA", report.merged_sha)
    out.value("Policy", evidence.policy.model_dump_json(indent=2) if evidence.policy else None)
    if report.abandonment:
        _render_abandonment(out, report.abandonment)

    out.section("## Statement")
    out.value("Source", report.statement_source)
    out.value("Link", report.statement_link)
    out.value("SHA-256", report.statement_sha256)

    out.section("## Agent profiles")
    out.section("Latest stored profiles for agents associated with this run.")
    if not report.agents:
        out.section("Agent profiles not recorded.")
    for name, agent in report.agents:
        out.value("Agent", name)
        history = report.agent_models.get(name, [])
        if agent is None:
            out.section("Profile not recorded.")
            if history:
                out.value(
                    "Models used",
                    "\n".join(_format_model_usage(entry) for entry in history),
                )
            continue
        for label, value in (
            ("Standing role", agent.standing_role),
            ("Harness", agent.harness),
            ("Harness source", agent.harness_source),
            ("Harness version", agent.harness_version),
            ("Provider", agent.provider),
            ("Model", agent.model),
            ("Model source", agent.model_source),
            ("Declared model", agent.declared_model),
            ("Effort", agent.effort),
            ("Effort source", agent.effort_source),
        ):
            out.value(label, None if value == UNKNOWN else value)
        out.value("Capabilities", json.dumps(agent.capabilities, ensure_ascii=False))
        if history:
            out.value(
                "Models used",
                "\n".join(_format_model_usage(entry) for entry in history),
            )

    out.section("## Review rounds")
    if not evidence.reviews:
        out.section("Review rounds not recorded.")
    for index, task in enumerate(evidence.reviews, 1):
        out.section(f"### Review {index}")
        out.value("Task ID", task.id)
        out.value("Reviewer", task.assignee)
        out.value("Assigned head", task.head_sha)
        result = task.result
        if isinstance(result, ReviewerResult):
            out.field("Verdict", result.verdict)
            out.value("Reviewed head", result.reviewed_head_sha)
            out.value("Reviewed PR/MR", result.pr_url)
            out.value("Review URL", result.review_url)
        else:
            out.value("Task state", task.state)
            out.section("Typed review result not recorded.")

    out.section("## Findings")
    if not evidence.findings:
        out.section("No typed findings recorded.")
    for finding_id, entry in evidence.findings.items():
        # Finding IDs are validated by the typed reviewer result.
        out.section(f"### {finding_id}")
        out.field("Finding status", entry.state)
        blocking = {
            event.task_id
            for event in entry.events
            if isinstance(event, FindingObservation) and event.severity == "blocking"
        }
        if any(
            isinstance(event, FindingObservation)
            and event.severity == "nonblocking"
            and event.task_id in blocking
            for event in entry.events
        ):
            out.section("A review recorded this ID as both blocking and nonblocking.")
        for event in entry.events:
            if isinstance(event, FindingObservation):
                out.value(f"{event.severity.capitalize()} finding", event.text)
                out.value("Review task ID", event.task_id)
                if event.review_url is not None:
                    out.value("Review URL", event.review_url)
            elif isinstance(event, FindingResponse):
                out.field("Implementer response", event.detail)
                out.value("Implementer task ID", event.task_id)
                out.value("Response head SHA", event.head_sha)
                out.value("Response PR/MR", event.pr_url)
            else:
                _render_disposition(out, event)

    _render_closeout(out, report)
    _render_retrospectives(out, report)
    return out.text()


def _render_abandonment(out: ReportMarkdown, abandonment: Abandonment) -> None:
    out.section("## Abandonment")
    out.value("Reason", abandonment.reason)
    out.value("Actor", abandonment.actor)
    out.value("Time", abandonment.at)
    out.value("Branch", abandonment.branch)
    out.value("Last recorded PR/MR state", abandonment.pr_state)
    if abandonment.counter_obligation:
        out.section(abandonment.counter_obligation)

    out.section("### Partial work")
    if not abandonment.tasks:
        out.section("No tasks recorded.")
    for task in abandonment.tasks:
        out.value("Task", task["title"])
        out.value("Task ID", task["id"])
        out.value("Role", task["role"])
        out.value("Assignee", task["assignee"])
        out.value("State", task["state"])
    for task_id in abandonment.canceled_task_ids:
        out.value("Task canceled by abandonment", task_id)

    out.section("### Operator question history")
    if not abandonment.questions:
        out.section("No operator questions recorded.")
    for question in abandonment.questions:
        out.field("Question ID", question["id"])
        out.value("Question", question["question"])
        out.value("Asked by", question["actor"])
        out.value("Asked at", question["asked"])
        if question["withdrawn"]:
            out.field("Question status", "withdrawn")
            out.value("Withdrawn by", question["withdrawn_by"])
            out.value("Withdrawn at", question["withdrawn"])
            out.value("Withdrawal reason", question["withdrawal_reason"])
        elif question["answered"]:
            out.field("Question status", "answered")
            out.value("Answer", question["answer"])
            out.value("Answered by", question["answered_by"])
            out.value("Answered at", question["answered"])
        else:
            out.field("Question status", "unanswered")


def _render_closeout(out: ReportMarkdown, report: RunReport) -> None:
    evidence = report.evidence
    out.section("## Closeout")
    if evidence.policy is not None and not evidence.policy.closeout:
        out.section("Typed closeout disabled by run policy.")
    task, result = evidence.closeout_task, evidence.closeout_result
    if result is None:
        out.section("Completed typed closeout result not recorded.")
        if (
            task is not None
            and isinstance(task.result, CloseoutResult)
            and task.result.outcome in ("blocked", "failed")
        ):
            out.value("Closeout task ID", task.id)
            out.field("Closeout attempt", task.result.outcome)
            out.value("Closeout summary", task.result.summary)
            if task.result.blocker is not None:
                out.value("Closeout blocker", task.result.blocker)
    else:
        out.value("Closeout task ID", task.id if task else None)
        out.value("Closeout summary", result.summary)
        for item in evidence.other_items:
            out.value("Disposition source", item.source)
            _render_disposition(out, item)

    out.section("### Steps")
    expected, recorded = _closeout_steps(evidence)
    if not expected and not recorded:
        out.section(
            "Closeout steps were not run."
            if report.abandonment
            and result is None
            and (evidence.policy is None or evidence.policy.closeout)
            else "No closeout steps recorded."
        )
    for index in sorted(expected.keys() | recorded.keys()):
        step = recorded.get(index)
        if step is None:
            state = "not run" if report.abandonment else "not recorded"
        else:
            state = "done" if step.done else "INCOMPLETE"
        out.field(f"Step {index}", state)
        out.value("Step description", expected.get(index))
        if step is not None and step.url is not None:
            out.value("Step URL", step.url)
        if step is not None and step.note is not None:
            out.value("Step note", step.note)


def _render_retrospectives(out: ReportMarkdown, report: RunReport) -> None:
    out.section("## Agent retrospectives")
    retrospective = report.retrospectives
    if retrospective["state"] == "not_requested":
        out.section("Retrospective collection not requested.")
        return
    out.field("Collection state", retrospective["state"])
    out.field("Reports collected", retrospective["submitted_count"])
    out.field("Reports expected", retrospective["expected_count"])
    for ordinal, row in enumerate(report.retrospective_rows, 1):
        if row["report_id"] is not None:
            out.section(f"### Agent report {ordinal}")
            out.section(render_retrospective(row, heading="####").rstrip("\n"))
    if retrospective["missing"]:
        out.section("### Missing reports")
        for missing in retrospective["missing"]:
            out.value("Missing report from", missing["author"])
            out.value("Missing reason", missing["reason"])


def _closeout_steps(evidence: RunEvidence) -> tuple[dict[int, str], dict[int, CloseoutStepResult]]:
    task, result = evidence.closeout_task, evidence.closeout_result
    expected = (
        {step.index: step.text for step in task.context.steps} if task and task.context else {}
    )
    recorded = {step.index: step for step in result.steps} if result else {}
    return expected, recorded


def _render_disposition(out: ReportMarkdown, item: CloseoutItem) -> None:
    out.field("Disposition", item.action)
    out.value("Disposition summary", item.summary)
    if item.url is not None:
        out.value("Disposition URL", item.url)
    if item.reason is not None:
        out.value("Disposition reason", item.reason)
