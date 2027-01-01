"""Worker MCP tools (§4.3) exposed to LLM runtimes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from functools import wraps
from types import MethodType
from typing import Annotated, Any, TypeVar

from agent_hub_common import StandingRole, TaskResult
from agent_hub_common.orchestrator_tools import OPERATIONS, OrchestratorTools
from mcp.server.fastmcp import FastMCP
from pydantic import BeforeValidator, Field

from .client import WorkerHubClient
from .guide_pages import PAGE_MINIMUM_ERROR, guide_page
from .telemetry import GuideText, HttpIO, current_http_io

Timeout = Annotated[float, Field(ge=0, le=1800, allow_inf_nan=False)]
# Advertise the typed result schemas while forwarding the original fields.
# The hub selects the validator from the assigned task's role.
ResultPayload = Annotated[
    dict[str, Any], BeforeValidator(lambda payload: payload, json_schema_input_type=TaskResult)
]
T = TypeVar("T")


def create_worker_mcp(
    client: WorkerHubClient | Callable[[], Awaitable[WorkerHubClient]],
    *,
    server_name: str = "worker-mcp",
    include_orchestrator: bool = False,
) -> FastMCP:
    server = FastMCP(
        server_name,
        instructions=(
            "Worker-side MCP tools for coordinating with the orchestrator through the hub. "
            "Follow the workflow: join -> await_assignment -> do work -> submit_result."
        ),
    )

    async def resolve() -> WorkerHubClient:
        return client if isinstance(client, WorkerHubClient) else await client()

    async def invoke(
        resolved: WorkerHubClient,
        tool: str,
        call: Awaitable[T],
        arguments: Mapping[str, Any],
        *,
        task_id: str | None = None,
    ) -> T:
        # Mid-Task Circuit Breaker check
        if resolved.circuit_breaker_tripped and tool not in (
            "get_operator_answer",
            "whoami",
            "join",
        ):
            raise RuntimeError(
                f"Circuit breaker tripped for {resolved.settings.agent_name}: "
                f"{resolved.circuit_breaker_reason}. Bridge paused for operator approval."
            )

        call_id, started = resolved.telemetry.start_tool(tool, task_id=task_id)
        http = HttpIO()
        token = current_http_io.set(http)
        try:
            result = await call
        except BaseException as exc:
            resolved.consecutive_tool_failures += 1
            if resolved.consecutive_tool_failures >= resolved.max_consecutive_failures:
                resolved.circuit_breaker_tripped = True
                resolved.circuit_breaker_reason = (
                    f"Exceeded {resolved.max_consecutive_failures} consecutive tool failures "
                    f"(last error on '{tool}': {type(exc).__name__})"
                )
            resolved.telemetry.finish_tool(
                tool, call_id, started, error=exc, task_id=task_id, arguments=arguments, http=http
            )
            raise
        finally:
            current_http_io.reset(token)

        # Successful tool call execution
        if isinstance(result, dict) and result.get("outcome") in ("failed", "error"):
            resolved.consecutive_tool_failures += 1
            if resolved.consecutive_tool_failures >= resolved.max_consecutive_failures:
                resolved.circuit_breaker_tripped = True
                resolved.circuit_breaker_reason = (
                    f"Exceeded {resolved.max_consecutive_failures} consecutive tool failures"
                )
        else:
            resolved.consecutive_tool_failures = 0

        # Accumulated budget tracking
        if tool == "await_assignment":
            resolved.accumulated_task_credits = 0.0
            resolved.consecutive_tool_failures = 0
            resolved.circuit_breaker_tripped = False
        else:
            turn_tokens = (http.request_bytes + http.response_bytes) // 4
            from agent_hub_common.cost_accounting import compute_credits

            turn_credits = compute_credits(
                input_tokens=0,
                output_tokens=turn_tokens,
                model_name=resolved.settings.profile.model,
            )
            resolved.accumulated_task_credits += turn_credits
            if (
                resolved.task_credit_cap
                and resolved.accumulated_task_credits > resolved.task_credit_cap * 1.5
            ):
                resolved.circuit_breaker_tripped = True
                consumed = resolved.accumulated_task_credits
                resolved.circuit_breaker_reason = (
                    f"Task {task_id or 'current'} consumed {consumed:.2f} credits "
                    f"(exceeding 150% of cap {resolved.task_credit_cap:.2f})"
                )

        resolved.telemetry.finish_tool(
            tool, call_id, started, result=result, task_id=task_id, arguments=arguments, http=http
        )
        return result

    def require_joined(resolved: WorkerHubClient) -> None:
        if resolved.standing_role is StandingRole.ORCHESTRATOR:
            raise RuntimeError(
                "this tool requires a worker role; as orchestrator use wait_for_event or "
                "get_state to follow the run"
            )
        if not resolved.is_joined:
            raise RuntimeError("Worker has not joined yet; call join(name=..., role=...) first")

    @server.tool(
        description=(
            "Call when the user asks you to join robomate. Use the name, role, and optional "
            "join_grant the user gives."
        )
    )
    async def join(
        name: str,
        role: str,
        model: str | None = None,
        effort: str | None = None,
        harness: str | None = None,
        hub: str | None = None,
        takeover: bool = False,
        capabilities: list[str] | None = None,
        join_grant: str | None = None,
    ) -> dict[str, Any]:
        """Join the hub under the given agent name and standing role."""
        resolved = await resolve()
        return await invoke(
            resolved,
            "join",
            resolved.join(
                name,
                role,
                model=model,
                effort=effort,
                harness=harness,
                hub=hub,
                takeover=takeover,
                capabilities=capabilities,
                join_grant=join_grant,
            ),
            {
                "name": name,
                "role": role,
                "model": model,
                "effort": effort,
                "harness": harness,
                "hub": hub,
                "takeover": takeover,
                "capabilities": capabilities,
                "join_grant": "<redacted>" if join_grant else None,
            },
        )

    @server.tool()
    async def whoami() -> dict[str, Any]:
        """Return the connected hub's identity and this bridge's join state."""
        resolved = await resolve()
        return await invoke(resolved, "whoami", resolved.whoami(), {})

    @server.tool()
    async def get_role_guide(role: str, page: int | None = None, force: bool = False) -> str:
        """Fetch a role guide. For the orchestrator, request pages starting at 1.

        Each page reports the total; read every page, including the forge appendix.
        Worker calls without a page retain the full guide response, except that
        with `force=False` (the default) a guide already delivered this session
        is fetched conditionally: an unchanged guide returns the compact
        `unchanged (<sha256>)` text, which satisfies the fresh-guide check.
        Pass `force=True` to always receive the full text (for example after
        compaction). Paged fetches validate the session copy on page 1 and
        serve later pages from it without re-downloading (#22 Step 4).
        """
        resolved = await resolve()
        if resolved.standing_role is StandingRole.ORCHESTRATOR:
            if not resolved.is_joined:
                raise RuntimeError(
                    "orchestrator has not joined; call join with the operator-assigned name and "
                    "role before fetching the guide"
                )
            if role != "orchestrator":
                raise RuntimeError(
                    "orchestrator may only fetch its own guide; call "
                    'get_role_guide(role="orchestrator", page=1)'
                )
            if page is None:
                raise ValueError(
                    "request orchestrator guide pages starting at 1; call "
                    'get_role_guide(role="orchestrator", page=1)'
                )
        else:
            require_joined(resolved)
        if page is not None and page < 1:
            raise ValueError(PAGE_MINIMUM_ERROR)
        arguments = {"role": role, "page": page, "force": force}
        if page is None:
            return await invoke(
                resolved, "get_role_guide", resolved.get_role_guide(role, force=force), arguments
            )

        async def render_page() -> GuideText:
            # #927 review r1-1: render inside the observed call so a rejected
            # page is recorded as an error, while a success keeps the full
            # guide's digest.
            guide = await resolved.get_role_guide_full(role, force=force, validate=(page == 1))
            return GuideText(guide_page(guide, page), guide.guide_sha256)

        return await invoke(resolved, "get_role_guide", render_page(), arguments)

    @server.tool()
    async def await_assignment(
        timeout_s: Timeout | None = None, include_instructions: bool = False
    ) -> dict[str, Any]:
        """Poll the hub for the next task assignment.

        Returns {task_id, role, title, instructions}, {release: true}, {timeout: true},
        or {closeout_requested: true, run_id, deadline, instructions}. On a
        closeout request submit_closeout_report, then await again; do not exit.
        A closeout assignment carries closeout_context, the stored obligations and settings.
        A review or rebase assignment also carries pr_head_sha, the head it is bound to.
        An implementer assignment carries branch (`robomate/<hub>/<agent>/<label>`)
        named in the run's first implementer assignment and reused afterwards, plus
        run_id and statement_sha256 for the run's identity and statement (and
        optional start_from when continuing from an existing branch or commit).
        A redelivery of a task you already hold carries already_held true: it is not
        new work, so continue it instead of starting over (#326). Compare its
        task_id with your local ID. Repeat reminders hold for timeout_s and contain
        only task_id, title and already_held; the first recovery after a bridge
        restart includes the full assignment again (#434). Set include_instructions=true
        to recover the full text and assignment fields again without restarting.
        On timeout, call again.
        timeout_s: Optional seconds; omit to use join.wait_profile.default_wait_s.
        """
        resolved = await resolve()
        require_joined(resolved)
        return await invoke(
            resolved,
            "await_assignment",
            resolved.await_assignment(timeout_s, include_instructions=include_instructions),
            {"timeout_s": timeout_s, "include_instructions": include_instructions},
        )

    @server.tool()
    async def submit_closeout_report(run_id: str, report: dict[str, Any]) -> dict[str, Any]:
        """Submit one final AgentCloseoutReport before release, when requested.

        Required fields: summary, outstanding_items (summary and URL or reason,
        optional finding_id), lessons, claims (text, verification verified or
        unverified, evidence required for verified). Forge-state claims
        (change-request state, remote-branch existence, follow-up issue
        existence/URLs) must be verified live at write time with the forge
        appendix's read for that state, recording the method and time where
        the claim is made; unverifiable claims stay unverified. A finding_id must be recorded
        in a typed review result; cite findings added later only as PR comments by
        URL. Empty lists are explicit.
        Omit credentials and transcripts. Maximum 32 KiB; identical retries
        return the same receipt, conflicting retries are rejected. Author is
        inferred from your session. Then return to await_assignment.
        """
        resolved = await resolve()
        if resolved.orchestrator is not None and resolved.orchestrator.joined:
            return await invoke(
                resolved,
                "submit_closeout_report",
                resolved.orchestrator.call(
                    "submit_closeout_report", {"run_id": run_id, "report": report}
                ),
                {"run_id": run_id, "report": report},
            )
        require_joined(resolved)
        return await invoke(
            resolved,
            "submit_closeout_report",
            resolved.submit_closeout_report(run_id, report),
            {"run_id": run_id, "report": report},
        )

    @server.tool()
    async def report_progress(task_id: str, note: str) -> dict[str, Any]:
        """Send a non-blocking progress update note to Alice."""
        resolved = await resolve()
        require_joined(resolved)
        return await invoke(
            resolved,
            "report_progress",
            resolved.report_progress(task_id, note),
            {"task_id": task_id, "note": note},
            task_id=task_id,
        )

    @server.tool()
    async def ask_orchestrator(
        task_id: str, question: str, timeout_s: Timeout | None = None
    ) -> dict[str, Any]:
        """Ask the orchestrator a clarifying question and hold for a response.

        Returns {reply: text}, {timeout: true}, or {task_ended: true, state, note}.
        On timeout, call ask_orchestrator again to continue waiting.
        """
        resolved = await resolve()
        require_joined(resolved)
        return await invoke(
            resolved,
            "ask_orchestrator",
            resolved.ask_orchestrator(task_id, question, timeout_s),
            {"task_id": task_id, "question": question, "timeout_s": timeout_s},
            task_id=task_id,
        )

    @server.tool()
    async def get_operator_answer(question_id: int) -> dict[str, Any]:
        """Read an operator question and its answer straight from the hub.

        Returns {question_id, question, status, answer, answered}; status is
        answered, unanswered or withdrawn. Only answered confirms an operator
        decision; withdrawn grants no authority.
        """
        resolved = await resolve()
        require_joined(resolved)
        return await invoke(
            resolved,
            "get_operator_answer",
            resolved.get_operator_answer(question_id),
            {"question_id": question_id},
        )

    @server.tool()
    async def get_statement(sha256: str) -> dict[str, Any]:
        """Read a submitted statement of work verbatim by its SHA-256.

        Returns {sha256, statement, size, source, created}; bytes are stored
        verbatim (CRLF and trailing newline preserved). Unknown SHA is -32001.
        Assignments carry statement_sha256; call this when you need the text.
        """
        resolved = await resolve()
        if resolved.orchestrator is not None and resolved.orchestrator.joined:
            return await invoke(
                resolved,
                "get_statement",
                resolved.orchestrator.call("get_statement", {"sha256": sha256}),
                {"sha256": sha256},
            )
        require_joined(resolved)
        return await invoke(
            resolved,
            "get_statement",
            resolved.get_statement(sha256),
            {"sha256": sha256},
        )

    @server.tool()
    async def submit_result(
        task_id: str,
        result: ResultPayload,
    ) -> dict[str, Any]:
        """Submit the final result for a task, validated against the role's schema."""
        resolved = await resolve()
        require_joined(resolved)
        return await invoke(
            resolved,
            "submit_result",
            resolved.submit_result(task_id, result),
            {"task_id": task_id, "result": result},
            task_id=task_id,
        )

    if include_orchestrator:

        def forward_operation(name: str) -> Any:
            @wraps(getattr(OrchestratorTools, name))
            async def forward(_self: Any, **kwargs: Any) -> dict[str, Any]:
                resolved = await resolve()
                if resolved.orchestrator is None or not resolved.orchestrator.joined:
                    non_orchestrator = resolved.is_joined and (
                        resolved.standing_role is not StandingRole.ORCHESTRATOR
                    )
                    if non_orchestrator:
                        # A joined worker must not be told to re-join as orchestrator (#594).
                        raise RuntimeError(
                            f"{name} is orchestrator-only; workers read the forge or use "
                            "await_assignment(include_instructions=true) instead"
                        )
                    raise RuntimeError("call join(name=..., role='orchestrator') first")
                # The shared `invoke` wrapper writes the same tool_call records
                # a worker's calls leave, so her telemetry never stops at the
                # join (#786); `create_orchestrator_mcp` does the same via `_observed`.
                return await invoke(
                    resolved, name, resolved.orchestrator.call(name, kwargs), kwargs
                )

            return forward

        for operation in OPERATIONS:
            if operation in {"submit_closeout_report", "get_statement"}:
                continue  # The shared tool above dispatches by the joined role.
            server.add_tool(MethodType(forward_operation(operation), server))
    return server
