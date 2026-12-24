from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .constants import SHA_HEX_40_RE, UNKNOWN


class WorkflowStatus(StrEnum):
    QUEUED = "queued"
    ACTIVE = "active"
    PAUSED = "paused"
    DONE = "done"
    ABANDONED = "abandoned"
    ESCALATED = "escalated"


PositiveNumber = Annotated[int | float, Field(gt=0, allow_inf_nan=False)]

CLOSEOUT_WAIT_DEFAULT_S = 300
CLOSEOUT_WAIT_MAX_S = 1800

CloseoutWait = Annotated[int | float, Field(gt=0, le=CLOSEOUT_WAIT_MAX_S, allow_inf_nan=False)]


class RolePolicy(BaseModel):
    """The worker-pairing rails accepted in workflow policy (§5)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    reviewer_harness_differs: bool = True
    reviewer_provider_differs: bool = False
    implementer_capabilities: list[str] = Field(default_factory=list)
    reviewer_capabilities: list[str] = Field(default_factory=list)


class WorkflowPolicy(BaseModel):
    """Validated create-once policy; omitted fields retain the §5 defaults."""

    model_config = ConfigDict(extra="forbid", strict=True)

    max_review_rounds: int = Field(default=3, gt=0)
    deliver: Literal["merge", "pr"] = "merge"
    merge_method: Literal["merge", "squash", "rebase"] = "squash"
    # `auto` probes CI presence at submit (M2 Step 4, #241); explicit bool skips
    # the probe. Stored workflow policy holds the resolved bool; `auto` lives
    # only in configuration layers and `--policy` overrides until submit resolves it.
    allow_no_ci: bool | Literal["auto"] = False
    role_policy: RolePolicy = Field(default_factory=RolePolicy)
    pairing_wait_s: PositiveNumber = 120
    max_wall_minutes: PositiveNumber = 120
    max_task_lease_min: PositiveNumber = 120
    # Minutes without agent activity before the hub reports a stall (#144).
    stall_after_min: PositiveNumber = 20
    # Absolute eligible inactivity before asking the operator (#272). Omitted
    # derives stall_after_min + 10 (#924); an explicit 0 disables it.
    stall_action_after_min: Annotated[int | float, Field(ge=0, allow_inf_nan=False)] = 0
    # Bounded pre-release closeout collection window (#386): omitted
    # `request_closeout_reports` timeout uses this run policy value.
    closeout: bool = True
    closeout_wait_s: CloseoutWait = CLOSEOUT_WAIT_DEFAULT_S
    # What happens when a run ends with the queue empty (mvp-spec §7.2, M2 Step 3).
    # `release` releases workers; `standby` keeps them joined for the next run.
    on_done: Literal["release", "standby"] = "release"

    @model_validator(mode="after")
    def ordered_stall_thresholds(self) -> Self:
        if "stall_action_after_min" not in self.model_fields_set:
            # #924: omitted derives stall_after_min + 10. Bypass __setattr__
            # so the derived value stays out of model_fields_set: omitted
            # must remain distinguishable from an explicit 0/value when a
            # later merge (submit overrides) changes stall_after_min alone
            # and derivation runs again. Persisting a new run's derived
            # value is the store's job (_validated_workflow_policy).
            self.__dict__["stall_action_after_min"] = self.stall_after_min + 10
        if self.stall_action_after_min and self.stall_action_after_min <= self.stall_after_min:
            raise ValueError("stall_action_after_min must be 0 or greater than stall_after_min")
        return self


class AgentStatus(StrEnum):
    IDLE = "idle"
    BUSY = "busy"
    RELEASED = "released"
    LOST = "lost"


class TaskState(StrEnum):
    SUBMITTED = "submitted"
    WORKING = "working"
    INPUT_REQUIRED = "input-required"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


class EventKind(StrEnum):
    AGENT_CHECKED_IN = "agent_checked_in"
    AGENT_REPLACED = "agent_replaced"
    TASK_PROGRESS = "task_progress"
    TASK_COMPLETED = "task_completed"
    TASK_FAILED = "task_failed"
    TASK_CANCELED = "task_canceled"
    WORKER_QUESTION = "worker_question"
    LEASE_EXPIRED = "lease_expired"
    AGENT_LOST = "agent_lost"
    # The operator answered an `ask_user` question (#129); #130 emits it.
    USER_ANSWERED = "user_answered"
    # A worker stopped making hub calls or task progress while its bridge
    # kept heartbeating (#144); one per stall episode, never a lifecycle change.
    AGENT_STALLED = "agent_stalled"
    # Durable operator-question action/withdrawal, never process or task control (#272).
    STALL_ACTION = "stall_action"
    HOST_PAUSED = "host_paused"
    # The operator submitted a statement of work; the hub queued a workflow (#241).
    WORK_SUBMITTED = "work_submitted"
    WORKFLOW_ABANDONED = "workflow_abandoned"
    CLOSEOUT_REPORT_SUBMITTED = "closeout_report_submitted"
    CI_SETTLED = "ci_settled"
    CI_WATCH_EXPIRED = "ci_watch_expired"
    ORCHESTRATOR_ACTION_DUE = "orchestrator_action_due"
    # Hub-only release record for the timeline (M4 Step 6a, #723): one per
    # agent whose status changes, in the same transaction as that update,
    # attributed to the run being released. Never leased, delivered or acked.
    AGENT_RELEASED = "agent_released"


class TaskRole(StrEnum):
    """Roles with a typed result body (§4.4); the guide for each is `<role>.md`."""

    IMPLEMENTER = "implementer"
    REVIEWER = "reviewer"
    REBASE = "rebase"
    CLOSEOUT = "closeout"


class StandingRole(StrEnum):
    """Standing roles an agent joins with (mvp-spec §5)."""

    ORCHESTRATOR = "orchestrator"
    IMPLEMENTER = "implementer"
    REVIEWER = "reviewer"
    WORKER = "worker"


WORKER_STANDING_ROLES: frozenset[StandingRole] = frozenset(
    {
        StandingRole.IMPLEMENTER,
        StandingRole.REVIEWER,
        StandingRole.WORKER,
    }
)

_IMPLEMENTER_TASK_ROLES: frozenset[str] = frozenset({"implementer", "rebase", "closeout"})
_REVIEWER_TASK_ROLES: frozenset[str] = frozenset({"reviewer"})


def standing_role_accepts_task(standing_role: StandingRole, task_role: str) -> bool:
    """True when `standing_role` is allowed to take a task of `task_role` (mvp-spec §5)."""

    if standing_role is StandingRole.WORKER:
        return True
    if standing_role is StandingRole.IMPLEMENTER:
        return task_role in _IMPLEMENTER_TASK_ROLES
    if standing_role is StandingRole.REVIEWER:
        return task_role in _REVIEWER_TASK_ROLES
    return False


class EventState(StrEnum):
    QUEUED = "queued"
    DELIVERED = "delivered"
    ACKED = "acked"
    # Hub-only terminal state for audit/timeline records (M4 Step 6a, #723):
    # the delivery lease never selects it and it implies no delivery or
    # acknowledgement.
    RECORDED = "recorded"


SCHEMA_VERSION: int = 1


class ImplementerOutcome(StrEnum):
    COMPLETED = "completed"
    BLOCKED = "blocked"
    FAILED = "failed"


class ReviewerVerdict(StrEnum):
    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"
    BLOCKED = "blocked"
    FAILED = "failed"


class TestResult(BaseModel):
    __test__ = False
    command: str
    status: str


class Finding(BaseModel):
    id: str = Field(pattern=r"^r\d+-\d+$")
    text: str


class ImplementerResult(BaseModel):
    outcome: ImplementerOutcome
    pr_url: str | None = None
    head_sha: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{40}$")
    commits: list[Annotated[str, Field(pattern=r"^[0-9a-fA-F]{40}$")]] = Field(default_factory=list)
    tests: list[TestResult] = Field(default_factory=list)
    blocker: str | None = None
    resolved_finding_ids: list[str] | None = None
    disputed_finding_ids: list[str] | None = None
    summary: str

    @model_validator(mode="after")
    def validate_completed(self) -> Self:
        if self.outcome == ImplementerOutcome.COMPLETED:
            if not self.pr_url or not self.pr_url.strip():
                raise ValueError(
                    "completed implementer result requires pr_url; include the opened PR/MR URL"
                )
            if not self.head_sha or not SHA_HEX_40_RE.match(self.head_sha):
                raise ValueError(
                    "completed implementer result requires head_sha; copy the full 40-character "
                    "hex head SHA from the forge"
                )
        return self

    @model_validator(mode="after")
    def validate_finding_ids_unique(self) -> Self:
        seen: set[str] = set()
        duplicates: set[str] = set()
        for fid in (self.resolved_finding_ids or []) + (self.disputed_finding_ids or []):
            if fid in seen:
                duplicates.add(fid)
            seen.add(fid)
        if duplicates:
            dup_list = ", ".join(sorted(duplicates))
            raise ValueError(
                f"duplicate finding id(s) {dup_list} in "
                "resolved_finding_ids/disputed_finding_ids; "
                "each finding id may appear at most once"
            )
        return self


class ReviewerResult(BaseModel):
    verdict: ReviewerVerdict
    pr_url: str | None = None
    review_url: str | None = None
    reviewed_head_sha: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{40}$")
    blocking_findings: list[Finding] = Field(default_factory=list)
    nonblocking_findings: list[Finding] = Field(default_factory=list)
    tests: list[TestResult] | None = None
    summary: str

    @model_validator(mode="after")
    def validate_approved(self) -> Self:
        if self.verdict == ReviewerVerdict.APPROVED:
            if not self.reviewed_head_sha or not SHA_HEX_40_RE.match(self.reviewed_head_sha):
                raise ValueError(
                    "approved reviewer result requires reviewed_head_sha; give the full "
                    "40-character hex SHA you reviewed"
                )
            if len(self.blocking_findings) > 0:
                raise ValueError(
                    "approved reviewer result requires blocking_findings to be empty; use "
                    "verdict=changes_requested for unresolved blockers"
                )
        return self

    @model_validator(mode="after")
    def validate_finding_ids_unique(self) -> Self:
        seen: set[str] = set()
        duplicates: set[str] = set()
        for finding in (*self.blocking_findings, *self.nonblocking_findings):
            if finding.id in seen:
                duplicates.add(finding.id)
            seen.add(finding.id)
        if duplicates:
            dup_list = ", ".join(sorted(duplicates))
            raise ValueError(
                f"duplicate finding id(s) {dup_list} across "
                "blocking_findings/nonblocking_findings; "
                "each finding id may appear at most once"
            )
        return self


class RebaseResult(BaseModel):
    """Bringing an approved PR up to date with its base branch (spec §5 REBASE).

    `conflict_files` decides what follows: empty sends the new head straight
    to MERGE, anything else sends it back to review, because a resolved
    conflict is code no reviewer has read. An empty list is therefore a claim,
    not a default — it must mean git merged every file without a hand edit and
    nothing else needed changing to make the result correct.
    """

    outcome: ImplementerOutcome
    pr_url: str | None = None
    head_sha: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{40}$")
    conflict_files: list[str] = Field(default_factory=list)
    resolution_summary: str | None = None
    tests: list[TestResult] = Field(default_factory=list)
    blocker: str | None = None
    summary: str

    @model_validator(mode="after")
    def validate_completed(self) -> Self:
        if self.outcome == ImplementerOutcome.COMPLETED:
            if not self.head_sha or not SHA_HEX_40_RE.match(self.head_sha):
                raise ValueError(
                    "completed rebase result requires head_sha; copy the full 40-character hex "
                    "head SHA from the forge"
                )
            if self.conflict_files and not (self.resolution_summary or "").strip():
                raise ValueError(
                    "rebase result with conflict_files requires resolution_summary; describe "
                    "how you resolved the conflicts"
                )
        return self


class CloseoutFindingProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task_id: str
    summary: str


class CloseoutContradiction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task_id: str
    kind: Literal["resolved_and_disputed", "blocking_and_nonblocking"]


class CloseoutFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=r"^r\d+-\d+$")
    summary: str
    provenance: list[CloseoutFindingProvenance]
    contradictions: list[CloseoutContradiction] = Field(default_factory=list)


class CloseoutStep(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    index: int = Field(ge=0)
    text: str


class CloseoutContext(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    pending_findings: list[CloseoutFinding]
    steps: list[CloseoutStep]
    nits_issue: int | str | None
    followup_label: str
    pr_url: str | None
    original_instructions: str


class CloseoutItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: str = Field(min_length=1, pattern=r"\S")
    summary: str = Field(min_length=1, pattern=r"\S")
    action: Literal["issue", "nit", "none"]
    url: str | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def required_destination(self) -> Self:
        if self.action in ("issue", "nit") and not (self.url or "").strip():
            raise ValueError(
                "issue and nit require a URL in url; include the filed issue or nit comment "
                "reference"
            )
        if self.action == "none" and not (self.reason or "").strip():
            raise ValueError(
                "action=none requires a non-blank reason; explain why no follow-up was filed"
            )
        return self


class CloseoutStepResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    index: int = Field(ge=0)
    done: bool
    url: str | None = None
    note: str | None = None

    @model_validator(mode="after")
    def incomplete_note(self) -> Self:
        if not self.done and not (self.note or "").strip():
            raise ValueError(
                "done=false requires a non-blank note; explain why the step is outstanding"
            )
        return self


class CloseoutResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    outcome: Literal["completed", "blocked", "failed"]
    items: list[CloseoutItem] = Field(default_factory=list)
    steps: list[CloseoutStepResult] = Field(default_factory=list)
    summary: str = Field(min_length=1, pattern=r"\S")
    blocker: str | None = None


# The bridge advertises these result schemas for submit_result.
TaskResult = CloseoutResult | ImplementerResult | ReviewerResult | RebaseResult

IMPLEMENTER_RESULT_SCHEMA: dict[str, Any] = ImplementerResult.model_json_schema()
REVIEWER_RESULT_SCHEMA: dict[str, Any] = ReviewerResult.model_json_schema()
REBASE_RESULT_SCHEMA: dict[str, Any] = RebaseResult.model_json_schema()


class ModelSource(StrEnum):
    """Where a worker's profile field came from (spec §3, mvp-spec §5).

    `env` is the operator's launcher configuration (`HUB_MODEL`); `install` is
    the static MCP entry flag (`robomate mcp --harness <name>`); `declared` is
    the agent naming its own model/effort/harness at join or check-in. Neither
    is attested (§1 non-goals).
    """

    DECLARED = "declared"
    ENV = "env"
    INSTALL = "install"
    UNKNOWN = UNKNOWN


@dataclass(frozen=True, slots=True)
class AgentProfile:
    """A worker's self-reported identity, which role selection evaluates (§5).

    Observational only: the hub records what the worker says and verifies none
    of it. `workspace_id` stays None until the worker reports one (#28).
    `declared_model` is what the runtime itself reported, kept beside `model`
    because a configured `HUB_MODEL` wins there and would otherwise hide it (#77).
    """

    harness: str = UNKNOWN
    harness_version: str = UNKNOWN
    provider: str = UNKNOWN
    model: str = UNKNOWN
    model_source: ModelSource = ModelSource.UNKNOWN
    capabilities: tuple[str, ...] = field(default_factory=tuple)
    workspace_id: str | None = None
    declared_model: str = UNKNOWN
    harness_source: ModelSource = ModelSource.UNKNOWN
    effort: str = UNKNOWN
    effort_source: ModelSource = ModelSource.UNKNOWN


CloseoutText = Annotated[str, Field(min_length=1, max_length=8192, pattern=r"\S")]


class CloseoutOutstandingItem(BaseModel):
    """An observation, never an authoritative finding disposition."""

    model_config = ConfigDict(extra="forbid", strict=True)
    summary: CloseoutText
    finding_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    url: Annotated[str, Field(max_length=2048)] | None = None
    reason: CloseoutText | None = None

    @model_validator(mode="after")
    def destination(self) -> Self:
        from urllib.parse import urlsplit

        if self.url is not None:
            parsed = urlsplit(self.url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or re.search(r"/(?:issues|pull|merge_requests)/[0-9]+(?:/|$)", parsed.path) is None
            ):
                raise ValueError("url must be an absolute HTTPS issue or comment reference")
        if self.url is None and self.reason is None:
            raise ValueError(
                "an outstanding item needs a URL or a reason; link to the issue or comment, or "
                "explain why no URL is available"
            )
        return self


class CloseoutClaim(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: CloseoutText
    verification: Literal["verified", "unverified"]
    evidence: CloseoutText | None = None

    @model_validator(mode="after")
    def verified_evidence(self) -> Self:
        if self.verification == "verified" and self.evidence is None:
            raise ValueError(
                "a verified claim requires evidence; cite the check or source, or set "
                "verification=unverified"
            )
        return self


class AgentCloseoutReport(BaseModel):
    """One final per-author retrospective; content is untrusted agent data."""

    model_config = ConfigDict(extra="forbid", strict=True)
    summary: CloseoutText
    outstanding_items: Annotated[list[CloseoutOutstandingItem], Field(max_length=100)]
    lessons: Annotated[list[CloseoutText], Field(max_length=100)]
    claims: Annotated[list[CloseoutClaim], Field(max_length=100)]
