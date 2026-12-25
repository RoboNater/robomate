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
    title: str
    event_id: int | None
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
            row["title"],
            row["event_id"],
            read_result(row),
            context,
        )


FindingState = Literal[
    "unresolved",
    "resolved by implementer",
    "disputed, unresolved",
    "disposition recorded",
    "operator disposition recorded",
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


@dataclass(frozen=True, slots=True)
class OperatorDisposition:
    question_id: int
    question: str
    answer: str
    answered: str | None


@dataclass(slots=True)
class FindingHistory:
    events: list[FindingObservation | FindingResponse | CloseoutItem | OperatorDisposition] = field(
        default_factory=list
    )
    state: FindingState = "unresolved"


_FOLLOW_UP_TITLE = re.compile(r"^\s*FOLLOW-UP\b", re.IGNORECASE)
_FINDING_ID = re.compile(r"(?<![A-Za-z0-9_-])(r\d+-\d+)(?![A-Za-z0-9_-])", re.IGNORECASE)


def _is_follow_up(title: str) -> bool:
    return _FOLLOW_UP_TITLE.match(title) is not None


def _finding_ids_in(text: str, known: set[str]) -> set[str]:
    return {match.group(1).lower() for match in _FINDING_ID.finditer(text)} & known


def _addressed_finding_ids(question: str, answer: str, known: set[str]) -> set[str]:
    # The operator's answer selects the finding when it names IDs; otherwise
    # the answered question's IDs identify what the disposition addresses.
    return _finding_ids_in(answer, known) or _finding_ids_in(question, known)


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
    followups: list[TaskEvidence]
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

    operator_rows = connection.execute(
        "SELECT q.id AS question_id, q.question, q.answer, q.answered, e.id AS event_id"
        " FROM operator_question q LEFT JOIN event e ON e.kind = 'user_answered'"
        " AND e.workflow_id = q.workflow_id"
        " AND json_extract(e.payload_json, '$.question_id') = q.id"
        " WHERE q.workflow_id = ? AND q.answer IS NOT NULL AND q.withdrawn IS NULL"
        " ORDER BY q.id",
        (workflow["id"],),
    ).fetchall()
    timeline: list[tuple[tuple[int, int], str, Any]] = []
    for task in history:
        order = (task.event_id, 0) if task.event_id is not None else (-1, task.ordinal)
        timeline.append((order, "task", task))
    for row in operator_rows:
        question_id = int(row["question_id"])
        order = (int(row["event_id"]), 1) if row["event_id"] is not None else (1 << 62, question_id)
        timeline.append((order, "operator", row))
    timeline.sort(key=lambda item: item[0])

    reviews = []
    followups = []
    other_items = []
    findings: dict[str, FindingHistory] = {}
    for _, kind, item in timeline:
        if kind == "operator":
            row = item
            question_id = int(row["question_id"])
            question = str(row["question"] or "")
            answer = str(row["answer"] or "")
            answered = row["answered"] if isinstance(row["answered"], str) else None
            for finding_id in sorted(
                _addressed_finding_ids(question, answer, set(findings.keys()))
            ):
                entry = findings[finding_id]
                entry.events.append(OperatorDisposition(question_id, question, answer, answered))
                entry.state = "operator disposition recorded"
            continue
        task = item
        result = task.result
        if task.role == TaskRole.REVIEWER:
            if _is_follow_up(task.title):
                followups.append(task)
            else:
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
        sorted(followups, key=lambda task: task.ordinal),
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
    branch: str | None = None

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
        branch=workflow["branch"],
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


@dataclass(frozen=True, slots=True)
class CloseoutContradiction:
    """One worker forge-state claim contradicted by a later or recorded claim (#1037)."""

    subject: str
    worker_author: str
    worker_text: str
    contrasting_claim: str


@dataclass(frozen=True, slots=True)
class _ForgeClaim:
    author: str
    kind: str
    label: str
    text: str
    match: str
    urls: tuple[str, ...] = ()
    finding_id: str | None = None
    source: str | None = None
    action: str | None = None

    def describe(self) -> str:
        return f"{self.author} ({self.kind} {self.label}): {self.text}"


# Mechanical polarity patterns for forge-state claims (#1037). These only flag a
# claim when another report, a typed disposition, or the hub's own recorded
# delivery state asserts the opposite about the same subject; they never
# certify any claim, and a claim with no identifiable subject is not flagged.
_ISSUE_ABSENT = re.compile(
    r"\b(?:still\s+)?unfiled\b"
    r"|\bnot\s+(?:yet\s+)?(?:filed|created|submitted)\b"
    r"|\bhas\s+not\s+been\s+(?:filed|created)\b"
    r"|\bno\s+follow[- ]up(?:\s+issue)?\s+(?:has\s+been\s+|was\s+)?(?:filed|created)\b"
    r"|\bstill\s+(?:needs\s+to\s+be|to\s+be)\s+(?:filed|created)\b"
    r"|\bnever\s+(?:filed|created)\b"
    r"|\bstill\s+unfiled\b"
    r"|\b(?:does\s+not|doesn't|do\s+not|don't|no\s+longer)\s+exists?\b"
)
_ISSUE_PRESENT = re.compile(r"\b(?:filed|created|exists?)\b")
# An issue subject is (project, number): a full URL keeps its host/project, a
# bare ``#960`` has project ``None`` and matches any project with that number,
# but two different projects with the same number never match (r1-1).
_ISSUE_URL_REF = re.compile(r"https?://([^\s\"'<>]+?)/(?:-/)?issues/(\d+)")
_ISSUE_PROJECT_REF = re.compile(r"\b([A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_.-]+)+)#(\d+)")
_ISSUE_BARE_REF = re.compile(r"(?<![A-Za-z0-9_./-])#(\d+)")
_BRANCH_PRESENT = re.compile(
    r"\bremains?\s+on\s+origin\b|\bstill\s+(?:exists?|present|on\s+origin)\b"
    r"|\bleft\s+in\s+place\b|\bexists?\s+on\s+origin\b"
    r"|\bnot\s+(?:been\s+)?deleted\b|\bnever\s+deleted\b"
)
_BRANCH_DELETED_WORD = re.compile(r"\b(?:deleted|removed)\b")
_BRANCH_ABSENT = re.compile(r"\bno\s+longer\s+exists?\b|\bverified\s+404\b")
_BRANCH_TOKEN = re.compile(r"\b((?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+)")
_PR_OPEN = re.compile(
    r"\bstill\s+open\b|\bremains?\s+open\b|\bis\s+open\b"
    r"|\bnot\s+(?:yet\s+)?merged\b|\bhas\s+not\s+merged\b|\bunmerged\b"
    r"|\bstate\s+(?:was|is)\s+(?:open|opened)\b|\bstate\"?\s*[:=]\s*\"?(?:open|opened)\b"
)
_PR_MERGED = re.compile(
    r"\bis\s+merged\b|\bwas\s+merged\b|\bhas\s+merged\b|\bnow\s+merged\b"
    r"|\bstate\s+(?:was|is)\s+merged\b|\bstate\"?\s*[:=]\s*\"?merged\b"
)
_PR_CONTEXT = re.compile(
    r"\bchange\s+request\b|\bpull\s+request\b|\bmerge\s+request\b|\bPR\b|\bMR\b", re.IGNORECASE
)
_PR_URL_REF = re.compile(r"https?://([^\s\"'<>]+?)/(?:-/)?(pull|merge_requests)/(\d+)")
_PR_BARE_REF = re.compile(
    r"\b(?:change\s+request|pull\s+request|merge\s+request|PR|MR)\s*([#!]?)(\d+)\b", re.IGNORECASE
)
_SENTENCE_BOUNDARY = re.compile(r"[.!?;](?=\s)|\n")
_BRANCH_UNCERTAIN = re.compile(
    r"\b(?:could\s+not|cannot|can't|can\s+not|unable|did\s+not\s+(?:verify|confirm)"
    r"|unverified|unknown|unsure|not\s+sure|whether)\b"
)
_NEGATION_TAIL = re.compile(
    r"\b(?:no\s+longer|not|never|isn't|is\s+not|aren't|are\s+not|wasn't|was\s+not"
    r"|weren't|were\s+not|doesn't|does\s+not|don't|do\s+not|hasn't|has\s+not"
    r"|haven't|have\s+not|didn't|did\s+not|won't|will\s+not|can't|cannot)\s+"
    r"(?:(?:yet|still|actually|currently|really|anymore)\s+)*$"
)


def _forge_host(pr_url: str | None) -> str | None:
    found = re.match(r"https?://([^/]+)", pr_url or "")
    return found.group(1).lower() if found else None


def _issue_subjects(text: str, host: str | None = None) -> set[tuple[str | None, str]]:
    subjects: set[tuple[str | None, str]] = set()
    for project, number in _ISSUE_URL_REF.findall(text):
        subjects.add((project.lower(), number))
    for project, number in _ISSUE_PROJECT_REF.findall(text):
        # ``octo/sandbox#960`` is the run forge's shorthand for the same issue
        # a full URL names ``github.com/octo/sandbox#960`` (r2-1); qualify it
        # with the run's forge host so the two forms are one subject, while
        # different explicit projects still never match.
        if "." in project.split("/", 1)[0] or host is None:
            qualified = project.lower()
        else:
            qualified = f"{host}/{project}".lower()
        subjects.add((qualified, number))
    for number in _ISSUE_BARE_REF.findall(text):
        subjects.add((None, number))
    return subjects


def _subjects_match(left: set[tuple[str | None, str]], right: set[tuple[str | None, str]]) -> bool:
    return any(
        left_number == right_number
        and (left_project is None or right_project is None or left_project == right_project)
        for left_project, left_number in left
        for right_project, right_number in right
    )


def _uncertain_before(lower: str, position: int) -> bool:
    """Whether the sentence segment before ``position`` explicitly leaves state unknown (r2-4).

    A period only ends a sentence when followed by whitespace, so periods
    inside a branch name (``release/v1.2``, r3-2) do not reset the segment.
    """

    start = 0
    for boundary in _SENTENCE_BOUNDARY.finditer(lower, 0, position):
        start = boundary.end()
    return bool(_BRANCH_UNCERTAIN.search(lower[start:position]))


def _negated_before(lower: str, position: int) -> bool:
    """Whether a negation right before ``position`` flips the match that follows."""

    start = 0
    for boundary in _SENTENCE_BOUNDARY.finditer(lower, 0, position):
        start = boundary.end()
    return bool(_NEGATION_TAIL.search(lower[start:position]))


def _branch_deleted(lower: str) -> bool:
    """Whether ``lower`` affirmatively asserts deletion.

    Negated mentions ("was not deleted", r1-2) and explicitly unknown ones
    ("could not verify whether ... was deleted", r2-4) are not assertions.
    """

    for match in _BRANCH_ABSENT.finditer(lower):
        if not _uncertain_before(lower, match.start()):
            return True
    for match in _BRANCH_DELETED_WORD.finditer(lower):
        if _uncertain_before(lower, match.start()):
            continue
        prefix = lower[max(0, match.start() - 24) : match.start()]
        if re.search(r"\b(?:not|never|n't)\s+(?:been\s+|be\s+)?$", prefix):
            continue
        return True
    return False


def _branch_present(lower: str) -> bool:
    """Whether ``lower`` affirmatively asserts the branch remains, ignoring uncertainty (r2-4)."""

    return any(
        not _uncertain_before(lower, match.start()) and not _negated_before(lower, match.start())
        for match in _BRANCH_PRESENT.finditer(lower)
    )


def _branch_tokens(text: str) -> set[str]:
    tokens = set()
    for token in _BRANCH_TOKEN.findall(text):
        first = token.split("/", 1)[0]
        # A dotted first segment is a host name (a URL path), not a branch.
        if "." in first or token.startswith(("http", "www.")):
            continue
        if "/issues/" in token or "/pull/" in token or "/merge_requests/" in token:
            continue
        tokens.add(token)
    return tokens


def _collect_forge_claims(report: RunReport) -> list[_ForgeClaim]:
    claims: list[_ForgeClaim] = []
    for row in report.retrospective_rows:
        if row["report_id"] is None:
            continue
        try:
            body = json.loads(row["report_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(body, dict):
            continue
        author = str(row["author"])
        kind = str(row["author_kind"])
        summary = body.get("summary")
        if isinstance(summary, str) and summary:
            claims.append(_ForgeClaim(author, kind, "summary", summary, summary))
        for item in body.get("outstanding_items") or []:
            if not isinstance(item, dict):
                continue
            text = item.get("summary")
            if not isinstance(text, str) or not text:
                continue
            reason = item.get("reason") if isinstance(item.get("reason"), str) else ""
            url = item.get("url") if isinstance(item.get("url"), str) else None
            finding_id = item.get("finding_id") if isinstance(item.get("finding_id"), str) else None
            claims.append(
                _ForgeClaim(
                    author,
                    kind,
                    "outstanding item",
                    text,
                    f"{text} {reason}".strip(),
                    (url,) if url else (),
                    finding_id,
                )
            )
        for claim in body.get("claims") or []:
            if not isinstance(claim, dict):
                continue
            text = claim.get("text")
            if not isinstance(text, str) or not text:
                continue
            evidence = claim.get("evidence") if isinstance(claim.get("evidence"), str) else ""
            claims.append(_ForgeClaim(author, kind, "claim", text, f"{text} {evidence}".strip()))
    result = report.evidence.closeout_result
    if result is not None:
        task = report.evidence.closeout_task
        author = task.assignee if task is not None and task.assignee else "closeout"
        if result.summary:
            claims.append(
                _ForgeClaim(author, "closeout", "closeout summary", result.summary, result.summary)
            )
        for item in result.items:
            match = item.summary if item.reason is None else f"{item.summary} {item.reason}"
            claims.append(
                _ForgeClaim(
                    author,
                    "closeout",
                    "disposition",
                    item.summary,
                    match,
                    (item.url,) if item.url else (),
                    source=item.source,
                    action=item.action,
                )
            )
        for step in result.steps:
            if step.note:
                claims.append(
                    _ForgeClaim(
                        author,
                        "closeout",
                        "closeout step",
                        step.note,
                        step.note,
                        (step.url,) if step.url else (),
                    )
                )
            elif step.url:
                claims.append(
                    _ForgeClaim(
                        author, "closeout", "closeout step", step.url, step.url, (step.url,)
                    )
                )
    return claims


def _issue_present(claim: _ForgeClaim) -> bool:
    lower = claim.match.lower()
    return not _ISSUE_ABSENT.search(lower) and any(
        not _negated_before(lower, match.start()) for match in _ISSUE_PRESENT.finditer(lower)
    )


def _same_issue_subject(worker: _ForgeClaim, other: _ForgeClaim, host: str | None = None) -> bool:
    if worker.finding_id and worker.finding_id in (other.finding_id, other.source):
        return True
    worker_subjects = _issue_subjects(worker.match, host) | _issue_subjects(
        " ".join(worker.urls), host
    )
    other_subjects = _issue_subjects(other.match, host) | _issue_subjects(
        " ".join(other.urls), host
    )
    return _subjects_match(worker_subjects, other_subjects)


def _is_filing_evidence(claim: _ForgeClaim) -> bool:
    """Whether a claim affirmatively records a filing, not merely links an issue (r1-1)."""

    return claim.action in ("issue", "nit") or _issue_present(claim)


def _branch_subject(worker: _ForgeClaim, other: _ForgeClaim, report: RunReport) -> str | None:
    worker_tokens = _branch_tokens(worker.match)
    other_tokens = _branch_tokens(other.match)
    shared = worker_tokens & other_tokens
    if shared:
        return next(iter(sorted(shared)))
    if worker_tokens and other_tokens:
        # Both sides name a branch and it is not the same one.
        return None
    # One side names no branch; only a generic "branch" claim on both sides
    # can then be about the same subject.
    if re.search(r"\bbranch\b", worker.match, re.IGNORECASE) and re.search(
        r"\bbranch\b", other.match, re.IGNORECASE
    ):
        return report.branch or "the remote branch"
    return None


def _pr_subjects(text: str) -> set[tuple[str | None, str | None, str]]:
    """Explicit change-request subjects as ``(forge, project, number)`` (r3-1).

    A URL's ``pull`` path is GitHub and ``merge_requests`` is GitLab; a bare
    ``#n`` is the GitHub shorthand and ``!n`` the GitLab one, so a GitLab
    ``!7`` never matches a delivered GitHub PR #7 (or the reverse).
    """

    subjects: set[tuple[str | None, str | None, str]] = set()
    for project, kind, number in _PR_URL_REF.findall(text):
        forge = "github" if kind == "pull" else "gitlab"
        subjects.add((forge, project.lower(), number))
    for sigil, number in _PR_BARE_REF.findall(text):
        bare_forge: str | None = "gitlab" if sigil == "!" else "github" if sigil == "#" else None
        subjects.add((bare_forge, None, number))
    return subjects


def _pr_subjects_match(
    left: set[tuple[str | None, str | None, str]],
    right: set[tuple[str | None, str | None, str]],
) -> bool:
    return any(
        left_number == right_number
        and (left_forge is None or right_forge is None or left_forge == right_forge)
        and (left_project is None or right_project is None or left_project == right_project)
        for left_forge, left_project, left_number in left
        for right_forge, right_project, right_number in right
    )


def _pr_context_text(text: str, report: RunReport) -> bool:
    """Whether ``text`` is about the run's change request (r1-3).

    An explicit PR/MR identifier must match the run's request (same number,
    and the same project when both are explicit); a claim naming a different
    request is not about this run's. A claim with no explicit identifier but
    generic change-request wording is about the run's request.
    """

    subjects = _pr_subjects(text)
    if not subjects:
        return _PR_CONTEXT.search(text) is not None
    return _pr_subjects_match(subjects, _pr_subjects(report.pr_url or ""))


def _pr_polarity(text: str, report: RunReport) -> tuple[bool, bool]:
    """``(open, merged)`` asserted about the run's request within ``text`` (r2-2).

    Polarity is read segment by segment (sentences and ``and``-clauses), and
    a segment counts only when it is itself about the run's request, so
    "Change request <URL> is merged. Follow-up issue #960 is open." asserts
    merged for the request and says nothing about its state in the second
    segment.
    """

    open_claim = False
    merged_claim = False
    for segment in re.split(r"(?<=[.!?;])\s+|\band\b|\n+", text):
        if not _pr_context_text(segment, report):
            continue
        lower = segment.lower()
        if any(not _negated_before(lower, match.start()) for match in _PR_OPEN.finditer(lower)):
            open_claim = True
        elif any(not _negated_before(lower, match.start()) for match in _PR_MERGED.finditer(lower)):
            merged_claim = True
    return open_claim, merged_claim and not open_claim


def find_closeout_contradictions(report: RunReport) -> list[CloseoutContradiction]:
    """Flag worker forge-state claims contradicted by the orchestrator or hub record (#1037).

    The check is purely mechanical over already-recorded text: a worker
    claim (retrospective or typed closeout disposition) asserting that a
    follow-up issue is unfiled, that a remote branch remains, or that the
    change request is still open is flagged when an orchestrator report, a
    recorded follow-up URL, or the hub's recorded delivery state asserts the
    opposite about the same subject. Nothing here queries a forge.
    """

    claims = _collect_forge_claims(report)
    host = _forge_host(report.pr_url)
    worker_claims = [c for c in claims if c.kind in ("worker", "closeout")]
    orchestrator_claims = [c for c in claims if c.kind == "orchestrator"]
    contradictions: list[CloseoutContradiction] = []
    seen: set[tuple[str, str, str]] = set()

    def add(subject: str, worker: _ForgeClaim, contrasting: str) -> None:
        key = (subject, worker.text, contrasting)
        if key not in seen:
            seen.add(key)
            contradictions.append(
                CloseoutContradiction(subject, worker.author, worker.text, contrasting)
            )

    # Follow-up issue existence: worker absence/presence vs the opposite claim.
    for worker in worker_claims:
        lower = worker.match.lower()
        absent = bool(_ISSUE_ABSENT.search(lower))
        present = _issue_present(worker)
        if not (absent or present):
            continue
        subjects = _issue_subjects(worker.match, host)
        if subjects:
            project, number = next(
                iter(sorted(subjects, key=lambda s: (s[0] is None, s[0] or "", s[1])))
            )
            subject = (
                f"follow-up issue {project}#{number}" if project else f"follow-up issue #{number}"
            )
        else:
            subject = "follow-up issue"
        for other in claims:
            if other is worker or other.author == worker.author:
                continue
            if not _same_issue_subject(worker, other, host):
                continue
            other_lower = other.match.lower()
            if (absent and _issue_present(other)) or (
                present and other.kind == "orchestrator" and _ISSUE_ABSENT.search(other_lower)
            ):
                add(subject, worker, other.describe())
        # A recorded follow-up URL for the same issue contradicts an "unfiled"
        # claim only when its source affirmatively records a filing (a typed
        # issue/nit disposition, or filing prose); a mere link is not (r1-1).
        if absent:
            for other in claims:
                if (
                    other is not worker
                    and other.urls
                    and _is_filing_evidence(other)
                    and _same_issue_subject(worker, other, host)
                ):
                    add(subject, worker, f"recorded URL {other.urls[0]} ({other.describe()})")

    # Remote branch existence: worker vs orchestrator, both directions.
    for worker in worker_claims:
        lower = worker.match.lower()
        worker_present = _branch_present(lower)
        worker_absent = _branch_deleted(lower)
        if not (worker_present or worker_absent):
            continue
        for other in orchestrator_claims:
            other_lower = other.match.lower()
            subject_token = _branch_subject(worker, other, report)
            if subject_token is None:
                continue
            subject = f"remote branch {subject_token}"
            if (worker_present and _branch_deleted(other_lower)) or (
                worker_absent
                and not worker_present
                and _branch_present(other_lower)
                and not _branch_deleted(other_lower)
            ):
                add(subject, worker, other.describe())

    # Change-request state: worker claims vs the hub's recorded delivery, and
    # worker vs orchestrator polarity on the same change request.
    delivery = report.evidence.headline["delivery_state"]
    for worker in worker_claims:
        open_claim, merged_claim = _pr_polarity(worker.match, report)
        if not open_claim and not merged_claim:
            continue
        subject = f"change request {report.pr_url}" if report.pr_url else "change request"
        if delivery == "merged" and open_claim:
            add(
                subject,
                worker,
                f"hub record: recorded delivery is merged (merged SHA {report.merged_sha})",
            )
        elif delivery == "pr_open" and merged_claim:
            add(subject, worker, "hub record: recorded delivery is pr_open (not merged)")
        for other in orchestrator_claims:
            other_open, other_merged = _pr_polarity(other.match, report)
            if (open_claim and other_merged) or (merged_claim and other_open):
                add(subject, worker, other.describe())
    return contradictions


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

    if evidence.followups:
        out.section("## Follow-up tasks")
        for index, task in enumerate(evidence.followups, 1):
            out.section(f"### Follow-up {index}")
            out.field("Task type", "FOLLOW-UP")
            out.value("Task ID", task.id)
            out.value("Task title", task.title)
            out.value("Reviewer", task.assignee)
            out.value("Assigned head", task.head_sha)
            out.value("Task state", task.state)
            result = task.result
            if isinstance(result, ReviewerResult):
                out.value("Review URL", result.review_url)
                out.value("PR/MR", result.pr_url)
            elif result is not None:
                out.section("Typed reviewer result not recorded.")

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
            elif isinstance(event, OperatorDisposition):
                out.field("Operator disposition", f"question {event.question_id}")
                out.value("Operator question", event.question)
                out.value("Operator answer", event.answer)
                out.value("Answered at", event.answered)
            else:
                _render_disposition(out, event)

    _render_closeout(out, report)
    _render_contradictions(out, report)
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
        if (
            report.abandonment
            and result is None
            and (evidence.policy is None or evidence.policy.closeout)
        ):
            out.section("Closeout steps were not run.")
        elif result is not None:
            out.section("No structured closeout steps recorded.")
        else:
            out.section("No closeout steps recorded.")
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


def _render_contradictions(out: ReportMarkdown, report: RunReport) -> None:
    contradictions = find_closeout_contradictions(report)
    if not contradictions:
        return
    out.section("## Forge-state contradictions")
    out.section(
        "Warning: a worker closeout claim below contradicts the orchestrator's closeout "
        "report, a recorded follow-up action, or the hub's recorded delivery state. "
        "Treat the worker claim as stale until the forge state is re-read live; this "
        "section flags the contradiction, it does not certify either claim."
    )
    for contradiction in contradictions:
        out.value("Contradicted subject", contradiction.subject)
        out.value("Worker claim author", contradiction.worker_author)
        out.value("Worker claim", contradiction.worker_text)
        out.value("Contrasting claim", contradiction.contrasting_claim)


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
