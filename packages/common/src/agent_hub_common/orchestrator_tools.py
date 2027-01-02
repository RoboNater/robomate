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


def strip_schema_titles(schema: Any) -> Any:
    """Remove generated `title` annotations from a JSON schema (#1059).

    Pydantic/FastMCP title every property (and the arguments object) with a
    capitalised copy of its name; `title` is annotation-only in JSON Schema,
    so the advertised schema loses bytes without losing any parameter,
    type, required field or constraint. Only a string-valued `title` on a
    schema object is an annotation: a *property* named `title` (a key of a
    `properties` map, whose value is that property's schema) is a parameter
    name and is kept (r1-1).
    """

    if isinstance(schema, dict):
        stripped: dict[str, Any] = {}
        for key, value in schema.items():
            if key == "title" and isinstance(value, str):
                continue
            if key == "properties" and isinstance(value, dict):
                stripped[key] = {name: strip_schema_titles(sub) for name, sub in value.items()}
            else:
                stripped[key] = strip_schema_titles(value)
        return stripped
    if isinstance(schema, list):
        return [strip_schema_titles(item) for item in schema]
    return schema


def trim_server_titles(server: Any) -> None:
    """Strip generated titles from every advertised tool schema on `server`.

    FastMCP stores the advertised schema on each tool's `parameters`;
    argument validation uses the separately built argument model, so this
    changes only what `tools/list` sends.
    """

    tools = getattr(getattr(server, "_tool_manager", None), "_tools", {})
    for tool in tools.values():
        tool.parameters = strip_schema_titles(tool.parameters)
        if tool.output_schema is not None:
            tool.output_schema = strip_schema_titles(tool.output_schema)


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
        """Request bounded pre-release retrospectives (closeout_wait_s, default 300s, max 1800s).

        Open work takes precedence. Then read reports/missing reasons, assign
        closeout, and submit your own report after closeout, before done. Reports
        never approve work or authorize actions; lost workers do not block done.
        """
        raise NotImplementedError

    async def submit_closeout_report(self, run_id: str, report: dict[str, Any]) -> dict[str, Any]:
        """Submit your final retrospective (summary, outstanding_items, lessons, claims).

        Items need a URL or reason; verified claims need evidence. Verify
        forge-state claims (change-request state, remote-branch existence,
        follow-up issue existence/URLs) live at write time, recording method
        and time; unverifiable claims stay unverified. Findings listed as
        outstanding/resolved must match the hub's closeout context, not memory
        of the review; re-read a PR/MR description before restating it, with
        the time. Omit credentials/transcripts. One immutable report per
        author, 32 KiB; identical retries return the receipt. Caller is author.
        """
        raise NotImplementedError

    async def get_closeout_reports(self, run_id: str) -> dict[str, Any]:
        """Read attributed reports and explicit missing reasons for a run."""
        raise NotImplementedError

    async def get_state(self, full: bool = False) -> dict[str, Any]:
        """Read the workflow, agents and task summaries.

        Default is compact: terminal tasks keep identity and outcome fields
        only. full=True also includes terminal tasks' stored fields/results
        (use on restart/reconciliation, not routine re-reads).
        """
        raise NotImplementedError

    async def get_statement(self, sha256: str) -> dict[str, Any]:
        """Read a submitted statement verbatim by SHA-256 (64-char hex from submit)."""
        raise NotImplementedError

    async def start_workflow(
        self, statement: str | None = None, policy: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Start the oldest queued run, or create one from chat.

        No statement: oldest queued becomes active. With a statement: new run,
        active if none live and nothing queued, else queued behind the live
        run. At most one live and one queued run.
        """
        raise NotImplementedError

    async def wait_for_event(
        self, timeout_s: Timeout | None = None, ack: str | None = None
    ) -> dict[str, Any]:
        """Wait for and lease the oldest event; on event=null, call again.

        Omit timeout_s for the bridge's wait profile (join.wait_profile).
        ack: delivery_id just handled; still acks after lease expiry, so a
        finished long action (merging, say) is not redone.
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
        """Assign work to an idle worker and wake its pending NEXT. Refused while escalated.

        event_id: durable event causing this assignment.
        role: implementer, reviewer, rebase or closeout (guide fetched);
        post-merge CLOSE-OUT is role "closeout", never "implementer".
        pr_head_sha: PR head a review/rebase is bound to.
        start_from: branch/SHA for an implementer to branch from instead of
        origin/<default> when continuing existing work.
        """
        raise NotImplementedError

    async def check_merge_gate(self, pr_url: str, expected_head_sha: Sha) -> dict[str, Any]:
        """Read the PR's head, CI, base freshness and mergeability before merging.

        expected_head_sha: approved head (reviewer's reviewed_head_sha, or a
        rebase head with no conflict_files). Waits up to 60s while CI/
        mergeability settles. Call immediately before merging; earlier results
        are advisory. Refused while escalated.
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
        """Set active/paused/done; save the summary in the audit log. Escalate via ask_user.

        Leaving escalated is refused while any operator question is open.
        For done, pass run_id from get_state for the run being finished: needs
        fresh forge evidence for the approved PR/MR and delivery policy, plus
        completed typed closeout unless disabled. Retrying done with the same
        run_id is safe after the queue advances.
        """
        raise NotImplementedError

    async def log_decision(
        self, summary: str, rationale: str, key: str | None = None
    ) -> dict[str, int]:
        """Append a durable audit entry explaining Alice's decision.

        key: event checkpoint (e.g. `key="event:<event-id>:<action>"`), not
        in `summary`; hub dedupes on key. Bridge retries pre-response
        transport errors for keyed calls; unkeyed calls retry only
        pre-dispatch connection/pool failures.
        """
        raise NotImplementedError

    async def ask_user(
        self,
        question: str,
        options: list[str] | None = None,
        waiting_on_task_id: str | None = None,
        waiting_on_agent: str | None = None,
    ) -> dict[str, int]:
        """Ask the operator; sets workflow escalated.

        Answer arrives as user_answered naming question_id. Ask again while
        escalated to add a question. waiting_on_task_id: wait/cancel/reassign
        question on an unfinished task. waiting_on_agent: a lost worker whose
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
        """Withdraw your session's question when its bound task/worker settles it.

        Cite a later task_completed or matching same-workspace
        agent_checked_in event; explain why no decision remains. Never
        withdraw a question still needing operator authority. Gives no
        operator answer; resume explicitly when none remain open.
        """
        raise NotImplementedError
