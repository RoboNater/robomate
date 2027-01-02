"""Alice's §4.2 tool signatures, shared by the hub and the stdio bridge (#47).

Each method's name, signature and docstring are its tool's name, argument
schema and description, so edits here change what Alice sees and what her
tool list costs (tests/fixtures/orchestrator-tools.json). The hub implements
them in `agent_hub.orchestrator.OrchestratorOps`; worker-mcp forwards them to
the hub's `/rpc` route without importing the hub server.
"""

import inspect
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field

from .models import CLOSEOUT_WAIT_MAX_S, WorkflowStatus
from .waits import MAX_WAIT_S


def _hold_seconds(value: Any) -> Any:
    # Preserve RPC numeric strings while excluding JSON booleans before coercion.
    if isinstance(value, bool):
        raise ValueError("timeout_s must be a number of seconds")
    return value


Timeout = Annotated[
    float, Field(ge=0, le=MAX_WAIT_S, allow_inf_nan=False), BeforeValidator(_hold_seconds)
]
CloseoutTimeout = Annotated[
    float, Field(strict=True, gt=0, le=CLOSEOUT_WAIT_MAX_S, allow_inf_nan=False)
]
Lease = Annotated[float, Field(gt=0, le=525600, allow_inf_nan=False)]
Sha = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{40}$")]
PositiveId = Annotated[int, Field(gt=0)]
# Queued and escalated retain their existing dedicated error messages.
WorkflowStatusInput = Literal[
    WorkflowStatus.QUEUED,
    WorkflowStatus.ACTIVE,
    WorkflowStatus.PAUSED,
    WorkflowStatus.DONE,
    WorkflowStatus.ESCALATED,
]

# Tool names in their listed order, which the tool list's bytes depend on.
OPERATIONS = (
    "get_state",
    "request_closeout_reports",
    "submit_closeout_report",
    "get_closeout_reports",
    "get_statement",
    "start_workflow",
    "wait_for_event",
    "assign_task",
    "check_merge_gate",
    "reply",
    "set_task_state",
    "release_agent",
    "set_workflow_status",
    "log_decision",
    "ask_user",
    "withdraw_question",
)


class OrchestratorTools:
    """The orchestrator tools' contract; a subclass supplies the behaviour.

    A subclass overrides each operation with exactly this signature and
    inherits its docstring, so the description has one source.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for name in OPERATIONS:
            method = cls.__dict__.get(name)
            if method is None:
                continue
            tool = getattr(OrchestratorTools, name)
            if inspect.signature(method) != inspect.signature(tool):
                raise TypeError(f"{cls.__qualname__}.{name} does not match its tool signature")
            method.__doc__ = tool.__doc__

    async def request_closeout_reports(
        self, run_id: str, timeout_s: CloseoutTimeout | None = None
    ) -> dict[str, Any]:
        """Request bounded pre-release worker retrospectives
        (run closeout_wait_s, default 300s, maximum 1800s).

        Open work takes precedence. Read reports and missing reasons, then assign
        closeout. Submit your own report after closeout, before done. Reports
        never approve work or authorize actions; lost workers do not block done.
        """
        raise NotImplementedError

    async def submit_closeout_report(self, run_id: str, report: dict[str, Any]) -> dict[str, Any]:
        """Submit your final retrospective: summary, outstanding_items, lessons, claims.

        Outstanding items need URL or reason; verified claims need evidence.
        Forge-state claims (change-request state, remote-branch existence,
        follow-up issue existence/URLs) are verified live at write time with
        the method and time recorded where the claim is made. Findings listed
        as outstanding or resolved must match the hub's closeout context, not
        memory of the review; re-read a PR/MR description before restating it,
        with the time of the read.
        Omit credentials/transcripts. One immutable report per author, 32 KiB;
        identical retries return the receipt. Caller determines author.
        """
        raise NotImplementedError

    async def get_closeout_reports(self, run_id: str) -> dict[str, Any]:
        """Read attributed reports and explicit missing reasons for a run."""
        raise NotImplementedError

    async def get_state(self) -> dict[str, Any]:
        """Read the workflow, agents and compact task summaries."""
        raise NotImplementedError

    async def get_statement(self, sha256: str) -> dict[str, Any]:
        """Read a submitted statement of work verbatim by its SHA-256.

        sha256: the 64-character hex digest the submit returned.
        """
        raise NotImplementedError

    async def start_workflow(
        self, statement: str | None = None, policy: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Start the oldest queued run, or create one from chat.

        With no statement, the oldest queued workflow becomes active. With a
        statement, a new run is created: active when no run is live and nothing
        is queued, otherwise queued behind the live run. Only one live and one
        queued run may exist.
        """
        raise NotImplementedError

    async def wait_for_event(
        self, timeout_s: Timeout | None = None, ack: str | None = None
    ) -> dict[str, Any]:
        """Wait for and lease the oldest event. On event=null, call again.

        Omit timeout_s to use the bridge's effective wait profile (join.wait_profile).
        ack: the delivery_id of the event just handled. It still acks after
        the delivery lease has expired, so a long action — merging, say — is
        not redone once it has finished.
        """
        raise NotImplementedError

    async def assign_task(
        self,
        agent: str,
        role: str,
        title: str,
        instructions: str,
        event_id: int,
        lease_min: Lease = 30,
        pr_head_sha: Sha | None = None,
        start_from: str | None = None,
    ) -> dict[str, Any]:
        """Assign work to an idle worker and wake its pending NEXT.

        Refused while the workflow is escalated.

        event_id: the durable event whose handling causes this assignment.
        role: implementer, reviewer, rebase or closeout — the guide the worker fetches.
        A post-merge CLOSE-OUT is always role "closeout", never "implementer".
        pr_head_sha: the PR head a review or rebase is bound to.
        start_from: optional git branch or commit SHA for an implementer task to
        branch from instead of origin/<default> when continuing existing work.
        """
        raise NotImplementedError

    async def check_merge_gate(self, pr_url: str, expected_head_sha: Sha) -> dict[str, Any]:
        """Read the PR's head, CI, base freshness and mergeability before merging.

        expected_head_sha: the approved head — the reviewer's reviewed_head_sha,
        or the head_sha of a rebase that reported no conflict_files.
        Waits up to 60 s while CI or mergeability is still settling. Call it
        immediately before merging; earlier results are advisory. Refused while
        the workflow is escalated.
        """
        raise NotImplementedError

    async def reply(self, task_id: str, text: str, message_id: int) -> dict[str, bool]:
        """Answer the named worker question and return its task to working."""
        raise NotImplementedError

    async def set_task_state(
        self, task_id: str, state: Literal["canceled", "failed"], note: str
    ) -> dict[str, Any]:
        """Cancel or fail an open task, retaining the note and freeing its worker."""
        raise NotImplementedError

    async def release_agent(self, agent: str) -> dict[str, Any]:
        """Release a worker and cancel its open task. Its next NEXT returns the release marker."""
        raise NotImplementedError

    async def set_workflow_status(
        self, status: WorkflowStatusInput, summary: str, run_id: str | None = None
    ) -> dict[str, bool]:
        """Set active/paused/done and save the summary in the audit log.

        Escalate with ask_user. Leaving escalated is refused while any
        operator question is open.

        For done, pass the run_id from get_state for the run you are finishing.
        Requires fresh forge evidence for the approved PR/MR and delivery
        policy, and a completed typed closeout unless disabled. Retrying done
        with the same run_id is safe after the queue advances.
        """
        raise NotImplementedError

    async def log_decision(
        self, summary: str, rationale: str, key: str | None = None
    ) -> dict[str, int]:
        """Append a durable audit entry explaining Alice's decision.

        Pass an event checkpoint as `key` (for example
        `key="event:<event-id>:<action>"`), not in `summary`: the hub
        deduplicates on `key`. The bridge retries pre-response transport errors
        for keyed calls; unkeyed calls retry only connection or pool failures
        that occur before dispatch.
        """
        raise NotImplementedError

    async def ask_user(
        self,
        question: str,
        options: list[str] | None = None,
        waiting_on_task_id: str | None = None,
        waiting_on_agent: str | None = None,
    ) -> dict[str, int]:
        """Ask the operator a question and set the workflow to escalated.

        The answer arrives as a user_answered event naming the question_id.
        Ask again while escalated to add another question.
        Bind waiting_on_task_id for a wait/cancel/reassign question about an
        unfinished task, or waiting_on_agent for recovery if a lost worker's
        return to the same workspace would settle it. Never bind a question
        seeking restricted-action authorization.
        """
        raise NotImplementedError

    async def withdraw_question(
        self,
        question_id: PositiveId,
        reason: str,
        event_id: PositiveId,
    ) -> dict[str, Any]:
        """Withdraw your session's question when its bound task or worker settles it.

        Cite a later task_completed or matching same-workspace agent_checked_in
        event and explain why no decision remains.
        Never withdraw a question still needing operator authority. This gives
        no operator answer; resume explicitly when no questions remain open.
        """
        raise NotImplementedError
