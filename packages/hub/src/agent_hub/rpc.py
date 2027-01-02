"""The `/rpc` JSON-RPC route: orchestrator operations and `hub.*` operator methods (§8)."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from agent_hub_common import (
    UNKNOWN,
    AgentProfile,
    ModelSource,
    StandingRole,
    token_matches,
    validate_agent_name,
)
from agent_hub_common.accounting import CallRecord, hub_id
from agent_hub_common.grants import (
    DEFAULT_GRANT_TTL_S,
    format_join_phrase,
    format_secure_grant,
)
from agent_hub_common.orchestrator_tools import OPERATIONS, Timeout
from agent_hub_common.waits import (
    FALLBACK_WAIT_S,
    HARNESS_MODE_HEADER,
    MAX_WAIT_S,
    WAIT_ADVERTISEMENT_HEADER,
    EffectiveWaitProfile,
    WaitAdvertisement,
    negotiate_wait,
    valid_wait_mode,
)
from fastapi import BackgroundTasks, HTTPException, Request
from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError, validate_call
from pydantic_core import to_jsonable_python

from .accounting import CallAccounting
from .bridge_source import bridge_revision_warning, sanitize_bridge_source
from .guides import guide_response
from .orchestrator import CALLER, Caller, OrchestratorOps
from .rpc_errors import CONFLICT as CONFLICT
from .rpc_errors import INTERNAL_ERROR as INTERNAL_ERROR
from .rpc_errors import INVALID_PARAMS as INVALID_PARAMS
from .rpc_errors import INVALID_REQUEST as INVALID_REQUEST
from .rpc_errors import MERGE_GATE_UNAVAILABLE as MERGE_GATE_UNAVAILABLE
from .rpc_errors import METHOD_NOT_FOUND as METHOD_NOT_FOUND
from .rpc_errors import NOT_FOUND as NOT_FOUND
from .rpc_errors import OPERATOR_REQUIRED as OPERATOR_REQUIRED
from .rpc_errors import PAYLOAD_TOO_LARGE as PAYLOAD_TOO_LARGE
from .rpc_errors import error_code
from .store import Claimant, GrantSessionRecord, _robomate_revision

logger = logging.getLogger(__name__)

# Self-declared by the orchestrator bridge (§12 threat model): they identify a
# session for the one-orchestrator rule, accounting and attribution, never
# authorize. Every orchestrator operation must carry them (#128).
ACTOR_HEADER = "X-Robomate-Actor"
SESSION_HEADER = "X-Robomate-Session"
MAX_ACTOR_LENGTH = 128
# The operator credential, which agents do not hold (#128). It authorizes the
# operator-only methods on top of the bearer token every agent has.
OPERATOR_HEADER = "X-Robomate-Operator"

# Read-only or high-frequency methods, whose rows would bury the actions the
# audit exists to show (#128). Every other /rpc call leaves one rpc_audit row.
UNAUDITED_METHODS = frozenset(
    {
        "get_state",
        "get_statement",
        "wait_for_event",
        "hub.info",
        "hub.status",
        "hub.report",
        "hub.timeline",
        "hub.snapshot",
        "hub.heartbeat",
        "hub.record_calls",
        "hub.questions",
        "hub.operator_answer",
        "hub.get_statement",
        "hub.grant_list",
    }
)
# Read-only /rpc methods a non-orchestrator grant session may call (#809).
WORKER_GRANT_RPC_METHODS = frozenset(
    {
        "hub.get_statement",
        "hub.operator_answer",
        "hub.questions",
        "hub.info",
    }
)
# The audit row a takeover leaves, under the session that took over.
SUPERSEDE_METHOD = "session.supersede"


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class OrchestratorSession:
    """The latest orchestrator session seen on `/rpc`; held in memory only."""

    actor: str
    session: str
    last_seen: datetime
    harness: str = "unknown"
    harness_source: ModelSource = ModelSource.UNKNOWN
    wait_profile: EffectiveWaitProfile | None = None
    harness_mode: str | None = None


@dataclass(eq=False, slots=True)
class _HeldCall:
    work: asyncio.Task[Any]
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    detached: bool = False

    def cancel(self) -> None:
        if not self.work.cancelling():
            self.work.cancel()


def parse_caller(headers: Mapping[str, str]) -> tuple[str, str] | None:
    """Return (actor, session) from the headers, or None when neither is sent."""

    actor = headers.get(ACTOR_HEADER)
    session = headers.get(SESSION_HEADER)
    if actor is None and session is None:
        return None
    if actor is None or session is None:
        raise RpcError(INVALID_REQUEST, f"{ACTOR_HEADER} and {SESSION_HEADER} go together")
    actor = actor.strip()
    if not actor or len(actor) > MAX_ACTOR_LENGTH:
        raise RpcError(
            INVALID_REQUEST, f"{ACTOR_HEADER} must be 1 to {MAX_ACTOR_LENGTH} characters"
        )
    try:
        parsed = uuid.UUID(session)
    except ValueError:
        raise RpcError(INVALID_REQUEST, f"{SESSION_HEADER} must be a UUID") from None
    return actor, str(parsed)


def require_operator(headers: Mapping[str, str], expected: str | None) -> None:
    """Refuse an operator-only call that does not carry the operator credential.

    The bearer token says only that the caller is on this hub, and every agent
    holds it; the operator token is what says the operator sent the call. A
    hub that loaded no operator token refuses every operator-only method.
    """

    if expected is None:
        raise RpcError(
            OPERATOR_REQUIRED,
            "this hub has no operator credential loaded; ask the operator to restore operator "
            "CLI access",
        )
    candidate = headers.get(OPERATOR_HEADER)
    if candidate is None or not token_matches(candidate.strip(), expected):
        raise RpcError(
            OPERATOR_REQUIRED,
            f"{OPERATOR_HEADER} with the operator token is required; ask the operator to run "
            "the corresponding robomate CLI command",
        )


@dataclass(slots=True)
class _Audit:
    """What one call's rpc_audit row records, filled in as dispatch learns it."""

    method: str | None = None
    actor: str | None = None
    session: str | None = None


class WaitTimeout(BaseModel):
    timeout_s: Timeout | None = None


class OrchestratorJoin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    role: Literal["orchestrator"] = "orchestrator"
    takeover: StrictBool = False
    profile: AgentProfile = AgentProfile()
    workspace_path: str | None = None
    workspace_explicit: StrictBool = False
    bridge_source: dict[str, Any] | None = None


class RpcDispatcher:
    """Validate and route one JSON-RPC request body."""

    def __init__(
        self,
        ops: OrchestratorOps,
        *,
        hub_info: Mapping[str, Any] | None = None,
        shutdown: Callable[[], None] | None = None,
        accounting: CallAccounting | None = None,
        guides_dir: Path | None = None,
        worktree_manager: Any | None = None,
        worker_wait_profiles: Callable[[], Mapping[str, Mapping[str, Any]]] | None = None,
    ) -> None:
        self.ops = ops
        self.hub_info = hub_info
        self.shutdown = shutdown
        self.accounting = accounting
        self.guides_dir = guides_dir
        self.worktree_manager = worktree_manager
        # The hub's in-memory per-worker negotiation (#775); absent on a bare
        # dispatcher, which then reports no wait profile.
        self.worker_wait_profiles = worker_wait_profiles
        self._guide_hashes: dict[str, str] = {}
        # Set by the app's lifespan from the operator token file (#128).
        self.operator_token: str | None = None
        self.orchestrator: OrchestratorSession | None = None
        self._superseded_sessions: set[str] = set()
        self._held_calls: dict[str, set[_HeldCall]] = {}
        self._operations: dict[str, Callable[..., Awaitable[Any]]] = {
            name: validate_call(
                config=ConfigDict(hide_input_in_errors=True) if "closeout_report" in name else None,
            )(getattr(ops, name))
            for name in OPERATIONS
        }
        self._params = {
            name: frozenset(inspect.signature(getattr(ops, name)).parameters) for name in OPERATIONS
        }

    async def dispatch(
        self,
        payload: Any,
        request: Request,
        background: BackgroundTasks,
        *,
        grant_session: GrantSessionRecord | None = None,
    ) -> dict[str, Any]:
        request_id = payload.get("id") if isinstance(payload, dict) else None
        audit = _Audit()
        try:
            result = await self._dispatch(
                payload, request, background, audit, grant_session=grant_session
            )
        except RpcError as exc:
            self._audit(audit, f"error {exc.code}")
            return _error(request_id, exc.code, exc.message)
        except Exception as exc:
            code = error_code(exc)
            message = str(exc)
            if code == INTERNAL_ERROR:
                logger.exception("Unhandled error serving /rpc")
                message = "internal hub error; report the failed call to the operator"
            elif isinstance(exc, ValidationError):
                error = exc.errors(include_input=False, include_context=False)[0]
                field = ".".join(str(part) for part in error["loc"])
                message = f"{field}: {error['msg']}" if field else error["msg"]
                message = (
                    f"Argument validation error: {message}. "
                    "Correct the arguments using the tool schema"
                )
            self._audit(audit, f"error {code}")
            return _error(request_id, code, message)
        self._audit(audit, "ok")
        if _is_terminal_transition(payload):
            self._flush_accounting()
        return {"jsonrpc": "2.0", "id": request_id, "result": to_jsonable_python(result)}

    def _flush_accounting(self) -> None:
        """Write buffered call_log rows when a run reaches a terminal status (#23)."""

        if self.accounting is None or not self.accounting.enabled:
            return
        self.accounting.flush()

    def _audit(self, audit: _Audit, outcome: str) -> None:
        method = audit.method if audit.method is not None else "invalid"
        if method in UNAUDITED_METHODS:
            return
        self._record_audit(audit.actor, audit.session, method, outcome)

    def _record_audit(
        self, actor: str | None, session: str | None, method: str, outcome: str
    ) -> None:
        # The call itself has already happened, so a failed audit write is
        # logged loudly rather than turned into an error for an applied call.
        try:
            self.ops.store.record_rpc_audit(actor, session, method, outcome)
        except Exception:
            logger.exception("Could not record the rpc_audit row for %s", method)

    async def _dispatch(
        self,
        payload: Any,
        request: Request,
        background: BackgroundTasks,
        audit: _Audit,
        *,
        grant_session: GrantSessionRecord | None = None,
    ) -> Any:
        if isinstance(payload, dict) and isinstance(payload.get("method"), str):
            audit.method = payload["method"]
        if (
            not isinstance(payload, dict)
            or payload.get("jsonrpc") != "2.0"
            or not isinstance(payload.get("method"), str)
            or "id" not in payload
            or not _valid_id(payload["id"])
        ):
            raise RpcError(
                INVALID_REQUEST,
                "Invalid Request; send a JSON-RPC 2.0 object with a method string and a valid id",
            )
        headers = request.headers
        caller = parse_caller(headers)
        if caller is not None:
            audit.actor, audit.session = caller
        method = payload["method"]
        if grant_session is not None:
            if grant_session.standing_role is not StandingRole.ORCHESTRATOR:
                if method not in WORKER_GRANT_RPC_METHODS:
                    raise RpcError(
                        INVALID_REQUEST,
                        f"grant session for worker {grant_session.agent_name} "
                        f"({grant_session.standing_role.value}) cannot call {method}",
                    )
            elif caller is not None and caller[0] != grant_session.agent_name:
                raise RpcError(
                    INVALID_REQUEST,
                    "orchestrator grant session is scoped to a different agent name",
                )
        if method == "hub.info" and self.hub_info is not None:
            return dict(self.hub_info)
        if method == "hub.status" and self.hub_info is not None:
            params = payload.get("params", {})
            if not isinstance(params, dict) or params:
                raise RpcError(INVALID_PARAMS, "hub.status takes no params")
            summary = self.ops.store.status_summary()
            session = self.orchestrator
            if self.worker_wait_profiles is not None:
                profiles = self.worker_wait_profiles()
                for agent in summary["agents"]:
                    worker_profile = profiles.get(agent["name"])
                    if worker_profile is not None:
                        agent["wait_profile"] = dict(worker_profile)
            orchestrator: dict[str, Any] | None = None
            if session is not None:
                orchestrator = {
                    "name": session.actor,
                    "session": session.session,
                    "last_seen": session.last_seen.isoformat(),
                }
                if session.wait_profile is not None:
                    orchestrator_profile = asdict(session.wait_profile)
                    # Always name the launch mode: a session restored from a
                    # re-advertisement after a restart declared none, so it is
                    # unknown. A fallback then prints an informational status
                    # line instead of a warning (#852).
                    orchestrator_profile["launch_mode"] = session.harness_mode or UNKNOWN
                    orchestrator["wait_profile"] = orchestrator_profile
            return {
                "repo_root": self.hub_info["repo_root"],
                # Additive since checkout scope (#147); absent from older hub.json.
                "hub_id": self.hub_info.get("hub_id"),
                "name": self.hub_info.get("name"),
                "checkout": self.hub_info.get("checkout") or self.hub_info["repo_root"],
                "git_common_dir": self.hub_info.get("git_common_dir"),
                "origin": self.hub_info["origin"],
                "forge": self.hub_info["forge"],
                "url": self.hub_info["url"],
                "default_branch": self.hub_info["default_branch"],
                "orchestrator": orchestrator,
                **summary,
            }
        if method == "hub.report":
            require_operator(headers, self.operator_token)
            params = payload.get("params", {})
            if not isinstance(params, dict) or params.keys() - {"run_id"}:
                raise RpcError(INVALID_PARAMS, "hub.report takes an optional run_id")
            from .run_report import validate_run_id

            run_id = validate_run_id(params["run_id"]) if "run_id" in params else None
            return {"markdown": self.ops.store.read_run_report(run_id)}
        if method == "hub.replace_agent":
            require_operator(headers, self.operator_token)
            audit.actor, audit.session = "operator", None
            params = payload.get("params")
            if (
                not isinstance(params, dict)
                or not {"agent", "model"} <= params.keys() <= {"agent", "model", "harness"}
                or any(not isinstance(value, str) for value in params.values())
            ):
                raise RpcError(
                    INVALID_PARAMS, "hub.replace_agent takes agent, model and optional harness"
                )
            return self.ops.store.replace_agent(
                params["agent"], params["model"], params.get("harness")
            )
        if method == "hub.abandon":
            require_operator(headers, self.operator_token)
            audit.actor, audit.session = "operator", None
            params = payload.get("params", {})
            if (
                not isinstance(params, dict)
                or params.keys() - {"run_id", "reason"}
                or not isinstance(params.get("run_id"), str)
                or ("reason" in params and not isinstance(params["reason"], str))
            ):
                raise RpcError(INVALID_PARAMS, "hub.abandon takes a run_id and optional reason")
            return self.ops.store.abandon(params["run_id"], params.get("reason"))
        if method == "hub.timeline":
            require_operator(headers, self.operator_token)
            params = payload.get("params", {})
            allowed_keys = {
                "run_id",
                "cursor",
                "after_watermarks",
                "tail",
                "limit",
                "notes",
                "wait_s",
            }
            if not isinstance(params, dict) or params.keys() - allowed_keys:
                raise RpcError(
                    INVALID_PARAMS,
                    "hub.timeline accepts only run_id, cursor, after_watermarks,"
                    " tail, limit, notes, wait_s",
                )
            from .timeline import (
                validate_limit,
                validate_tail,
                validate_wait_s,
                validate_watermarks,
            )

            run_id = params.get("run_id")
            cursor = params.get("cursor")
            raw_watermarks = params.get("after_watermarks")
            raw_tail = params.get("tail")
            tail = validate_tail(raw_tail) if raw_tail is not None else None
            page_limit = validate_limit(params.get("limit"))
            notes = params.get("notes", False)
            if not isinstance(notes, bool):
                raise RpcError(INVALID_PARAMS, "notes must be a boolean")
            wait_s = validate_wait_s(params.get("wait_s"))
            if wait_s > 0 and raw_watermarks is None:
                raise RpcError(INVALID_PARAMS, "wait_s requires after_watermarks")
            if raw_watermarks is not None and cursor is not None:
                raise RpcError(INVALID_PARAMS, "give either cursor or after_watermarks, not both")
            if tail is not None and (cursor is not None or raw_watermarks is not None):
                raise RpcError(INVALID_PARAMS, "give tail without cursor or after_watermarks")
            watermarks = validate_watermarks(raw_watermarks) if raw_watermarks is not None else None
            if wait_s > 0 and watermarks is not None:
                return await self._run_timeline_hold(
                    request,
                    run_id=run_id,
                    after_watermarks=watermarks,
                    limit=page_limit,
                    notes=notes,
                    wait_s=wait_s,
                )
            return self.ops.store.timeline_page(
                run_id=run_id,
                cursor=cursor,
                after_watermarks=watermarks,
                tail=tail,
                limit=page_limit,
                notes=notes,
            )
        # The operator's before-snapshot (#146): bearer-only and read-only. It
        # names the current session without accepting or superseding any.
        if method == "hub.snapshot":
            params = payload.get("params", {})
            if not isinstance(params, dict) or params:
                raise RpcError(INVALID_PARAMS, "hub.snapshot takes no params")
            snapshot = self.ops.store.snapshot()
            session = self.orchestrator
            return {
                "hub_id": None if self.hub_info is None else self.hub_info.get("hub_id"),
                "orchestrator": None
                if session is None
                else {
                    "name": session.actor,
                    "session": session.session,
                    "last_seen": session.last_seen.isoformat(),
                },
                **snapshot,
            }
        # Operator questions (#129) are readable with the bearer token alone,
        # so a worker can check an answer the orchestrator says it received.
        if method == "hub.questions":
            params = payload.get("params", {})
            if not isinstance(params, dict) or params:
                raise RpcError(INVALID_PARAMS, "hub.questions takes no params")
            questions: dict[str, Any] = {"questions": self.ops.store.open_operator_questions()}
            notices = self.ops.store.open_operator_notices()
            if notices:
                questions["notices"] = notices
            return questions
        # Launcher notices (#1160): bearer-only so a launcher can raise and
        # clear one without owning an orchestrator session. They display in
        # status and inbox and never change workflow state.
        if method == "hub.raise_operator_notice":
            params = payload.get("params")
            required = {
                "workflow_id",
                "agent",
                "kind",
                "exit_code",
                "attempts",
                "next_retry_at",
            }
            if (
                not isinstance(params, dict)
                or not required <= params.keys()
                or params.keys() - (required | {"last_harness_error"})
                or any(
                    not isinstance(params[key], str)
                    for key in ("workflow_id", "agent", "kind", "next_retry_at")
                )
                or any(type(params[key]) is not int for key in ("exit_code", "attempts"))
                or (
                    params.get("last_harness_error") is not None
                    and not isinstance(params.get("last_harness_error"), str)
                )
            ):
                raise RpcError(
                    INVALID_PARAMS,
                    "hub.raise_operator_notice takes workflow_id, agent, kind, exit_code,"
                    " last_harness_error, attempts and next_retry_at",
                )
            try:
                agent = validate_agent_name(params["agent"])
            except ValueError as exc:
                raise RpcError(INVALID_PARAMS, str(exc)) from exc
            return self.ops.store.raise_operator_notice(
                params["workflow_id"],
                agent,
                params["kind"],
                exit_code=params["exit_code"],
                last_harness_error=params.get("last_harness_error"),
                attempts=params["attempts"],
                next_retry_at=params["next_retry_at"],
            )
        if method == "hub.clear_operator_notice":
            params = payload.get("params")
            required = {"workflow_id", "agent", "kind"}
            if (
                not isinstance(params, dict)
                or not required <= params.keys()
                or params.keys() - (required | {"reason"})
                or any(not isinstance(params[key], str) for key in required)
                or ("reason" in params and not isinstance(params["reason"], str))
            ):
                raise RpcError(
                    INVALID_PARAMS,
                    "hub.clear_operator_notice takes workflow_id, agent, kind and optional reason",
                )
            try:
                agent = validate_agent_name(params["agent"])
            except ValueError as exc:
                raise RpcError(INVALID_PARAMS, str(exc)) from exc
            return self.ops.store.clear_operator_notice(
                params["workflow_id"],
                agent,
                params["kind"],
                params.get("reason", "recovered"),
            )
        if method == "hub.operator_answer":
            params = payload.get("params")
            question_id = params.get("question_id") if isinstance(params, dict) else None
            if (
                not isinstance(params, dict)
                or set(params) != {"question_id"}
                or type(question_id) is not int
            ):
                raise RpcError(INVALID_PARAMS, "hub.operator_answer takes an integer question_id")
            return self.ops.store.operator_answer(question_id)
        # Workers read a submitted statement verbatim by its SHA-256 (#9, #241).
        # Bearer-only like `hub.operator_answer`: the bridge calls it for the
        # `get_statement` MCP tool. Unknown SHA is -32001.
        if method == "hub.get_statement":
            params = payload.get("params")
            sha = None
            if isinstance(params, dict):
                sha = params.get("sha256", params.get("sha"))
            if not isinstance(params, dict) or not isinstance(sha, str) or not sha.strip():
                raise RpcError(INVALID_PARAMS, "hub.get_statement takes a string sha256")
            return self.ops.store.get_statement(sha.strip())
        # Only the operator answers (#130): an agent holding the bearer token
        # must not be able to stand in for an operator decision.
        if method == "hub.answer":
            require_operator(headers, self.operator_token)
            audit.actor, audit.session = "operator", None
            params = payload.get("params")
            if (
                not isinstance(params, dict)
                or set(params) != {"question_id", "answer"}
                or type(params["question_id"]) is not int
                or not isinstance(params["answer"], str)
            ):
                raise RpcError(
                    INVALID_PARAMS, "hub.answer takes an integer question_id and a string answer"
                )
            return self.ops.store.answer_operator_question(params["question_id"], params["answer"])
        # Operator-only work intake (M2 Step 4, #241): stores bytes verbatim,
        # queues a workflow and emits `work_submitted`. Without the operator
        # credential it is refused with -32005.
        if method == "hub.submit":
            require_operator(headers, self.operator_token)
            audit.actor, audit.session = "operator", None
            params = payload.get("params")
            if not isinstance(params, dict):
                raise RpcError(INVALID_PARAMS, "hub.submit takes an object params")
            statement = params.get("statement")
            policy = params.get("policy")
            source = params.get("source", "submit")
            if not isinstance(statement, str):
                raise RpcError(INVALID_PARAMS, "hub.submit takes a string statement")
            if policy is not None and not isinstance(policy, dict):
                raise RpcError(INVALID_PARAMS, "hub.submit policy must be an object")
            if not isinstance(source, str):
                raise RpcError(INVALID_PARAMS, "hub.submit source must be a string")
            from .submit import submit_statement

            return await submit_statement(
                self.ops.store,
                self.hub_info,
                statement,
                dict(policy) if isinstance(policy, dict) else None,
                source.strip() or "submit",
            )
        if method == "hub.shutdown" and self.shutdown is not None:
            require_operator(headers, self.operator_token)
            audit.actor, audit.session = "operator", None
            background.add_task(self.shutdown)
            return {"stopping": True}
        # Operator-only worktree creation ahead of join (M2 Step 7b, #314):
        # `robomate workspace <name>` and `robomate up --agents …` go through
        # here. The hub creates or reuses `<root>/<hub>/<agent>/` with its lock
        # and binding; a later join reuses it. Workers never call `/rpc` (#132).
        if method == "hub.workspace":
            require_operator(headers, self.operator_token)
            audit.actor, audit.session = "operator", None
            params = payload.get("params")
            if not isinstance(params, dict):
                raise RpcError(INVALID_PARAMS, "hub.workspace takes an object params")
            raw_agent = params.get("agent", params.get("name"))
            if not isinstance(raw_agent, str) or not raw_agent.strip():
                raise RpcError(INVALID_PARAMS, "hub.workspace takes a string agent name")
            try:
                agent_name = validate_agent_name(raw_agent.strip())
            except ValueError as exc:
                raise RpcError(INVALID_PARAMS, str(exc)) from exc
            if self.worktree_manager is None:
                raise RpcError(
                    INVALID_PARAMS,
                    "hub has no repository context; worktree creation needs a checkout hub",
                )
            from .worktrees import WorktreeError

            try:
                _wt_path, _wt_id = self.worktree_manager.ensure(agent_name)
            except WorktreeError as exc:
                raise RpcError(INVALID_PARAMS, str(exc)) from exc
            return {
                "agent": agent_name,
                "path": str(_wt_path),
                "workspace_id": _wt_id,
            }
        # Operator-only join-grant lifecycle (#809): mint, list, and revoke.
        if method == "hub.grant_create":
            require_operator(headers, self.operator_token)
            audit.actor, audit.session = "operator", None
            params = payload.get("params")
            if not isinstance(params, dict):
                raise RpcError(INVALID_PARAMS, "hub.grant_create takes an object params")
            allowed_keys = {
                "name",
                "role",
                "secure",
                "ttl_s",
                "adopt_workspace",
                "start_from",
                "allow_takeover",
            }
            if params.keys() - allowed_keys:
                extra = sorted(params.keys() - allowed_keys)
                raise RpcError(
                    INVALID_PARAMS,
                    f"unexpected params for hub.grant_create: {extra}",
                )
            raw_name = params.get("name")
            raw_role = params.get("role")
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise RpcError(INVALID_PARAMS, "hub.grant_create requires a string name")
            if not isinstance(raw_role, str) or not raw_role.strip():
                raise RpcError(INVALID_PARAMS, "hub.grant_create requires a string role")
            secure = params.get("secure", False)
            adopt_workspace = params.get("adopt_workspace", False)
            allow_takeover = params.get("allow_takeover", False)
            if not isinstance(secure, bool):
                raise RpcError(INVALID_PARAMS, "secure must be a boolean")
            if not isinstance(adopt_workspace, bool):
                raise RpcError(INVALID_PARAMS, "adopt_workspace must be a boolean")
            if not isinstance(allow_takeover, bool):
                raise RpcError(INVALID_PARAMS, "allow_takeover must be a boolean")
            ttl_s = params.get("ttl_s", DEFAULT_GRANT_TTL_S)
            if isinstance(ttl_s, bool) or not isinstance(ttl_s, int):
                raise RpcError(INVALID_PARAMS, "ttl_s must be an integer number of seconds")
            start_from = params.get("start_from")
            if start_from is not None and not isinstance(start_from, str):
                raise RpcError(INVALID_PARAMS, "start_from must be a string when present")
            created = self.ops.store.create_join_grant(
                raw_name,
                raw_role,
                secure=secure,
                ttl_s=ttl_s,
                adopt_workspace=adopt_workspace,
                start_from=start_from,
                allow_takeover=allow_takeover,
            )
            current_hub_id = (
                str(self.hub_info.get("hub_id"))
                if self.hub_info is not None and self.hub_info.get("hub_id")
                else str(getattr(request.app.state, "hub_id", "") or "hub")
            )
            current_hub_name = (
                str(self.hub_info.get("name") or self.hub_info.get("hub_name") or "")
                if self.hub_info is not None
                else ""
            ) or None
            secret = str(created.pop("secret"))
            grant_token = format_secure_grant(current_hub_id, secret) if secure else secret
            join_phrase = format_join_phrase(
                grant_token, created["agent_name"], created["standing_role"]
            )
            logger.info(
                "Join grant %s minted for %s (%s, kind=%s, ttl=%ss, adopt_workspace=%s, "
                "start_from=%s)",
                created["grant_id"],
                created["agent_name"],
                created["standing_role"],
                created["token_kind"],
                created["ttl_s"],
                created["adopt_workspace"],
                created["start_from"] or "-",
            )
            return {
                **created,
                "hub_id": current_hub_id,
                "hub_name": current_hub_name,
                "grant": grant_token,
                "join_phrase": join_phrase,
            }
        if method == "hub.grant_list":
            require_operator(headers, self.operator_token)
            params = payload.get("params", {})
            if not isinstance(params, dict) or params.keys() - {"include_inactive"}:
                raise RpcError(
                    INVALID_PARAMS, "hub.grant_list accepts only optional include_inactive"
                )
            include_inactive = params.get("include_inactive", False)
            if not isinstance(include_inactive, bool):
                raise RpcError(INVALID_PARAMS, "include_inactive must be a boolean")
            return {"grants": self.ops.store.list_join_grants(include_inactive=include_inactive)}
        if method == "hub.grant_revoke":
            require_operator(headers, self.operator_token)
            audit.actor, audit.session = "operator", None
            params = payload.get("params")
            if (
                not isinstance(params, dict)
                or set(params) != {"grant"}
                or not isinstance(params["grant"], str)
                or not params["grant"].strip()
            ):
                raise RpcError(INVALID_PARAMS, "hub.grant_revoke takes a string grant id or code")
            revoked = self.ops.store.revoke_join_grant(params["grant"])
            logger.info(
                "Join grant %s revoked for %s (%s)",
                revoked["grant_id"],
                revoked["agent_name"],
                revoked["standing_role"],
            )
            return revoked
        if method == "join":
            if caller is None:
                raise RpcError(INVALID_REQUEST, "orchestrator session headers are required")
            params = OrchestratorJoin.model_validate(payload.get("params", {}))
            ad = self._wait_advertisement(request)
            harness_mode = self._harness_mode(request)
            name = validate_agent_name(params.name)
            if name != caller[0]:
                raise RpcError(INVALID_PARAMS, "join name must match the actor header")
            # Load the guide before changing ownership: a missing appendix must
            # not fence the current session after a failed join.
            if self.guides_dir is None:
                raise RpcError(
                    NOT_FOUND,
                    "orchestrator guide is unavailable; ask the operator to check the hub "
                    "installation before retrying join",
                )
            forge = str((self.hub_info or {}).get("forge", "github"))
            try:
                guide = bytes(guide_response(self.guides_dir, "orchestrator", forge).body).decode(
                    "utf-8"
                )
            except HTTPException as exc:
                raise RpcError(NOT_FOUND, str(exc.detail)) from exc
            digest = hashlib.sha256(guide.encode("utf-8")).hexdigest()
            # M2 Step 7b (#314): `setup` and agent pins from the layers (Step 5).
            # An invalid layer file refuses the join naming the file and key.
            # Shared with the worker join via `join_config` (r1-4).
            from pathlib import Path as _Path

            from agent_hub_common import ModelSource
            from agent_hub_common.config_layers import ConfigLayerError

            from .join_config import load_join_config

            try:
                _common_raw = (self.hub_info or {}).get("git_common_dir")
                _common: _Path | None = _Path(str(_common_raw)) if _common_raw else None
                if _common is None and self.worktree_manager is not None:
                    _common = self.worktree_manager.common
                _state_raw = (self.hub_info or {}).get("state_dir")
                if _state_raw is not None:
                    _store_state = _Path(str(_state_raw))
                else:
                    try:
                        _store_state = self.ops.store._state_dir()
                    except Exception:
                        _store_state = None
                _join_setup, _pin_model, _pin_effort = load_join_config(
                    state_dir=_store_state,
                    git_common_dir=_common,
                    agent_name=name,
                )
            except ConfigLayerError as exc:
                raise RpcError(INVALID_PARAMS, str(exc)) from exc
            if _pin_model is not None:
                from dataclasses import replace as _replace

                params = params.model_copy(
                    update={
                        "profile": _replace(
                            params.profile,
                            model=_pin_model,
                            model_source=ModelSource.ENV,
                        )
                    }
                )
            if _pin_effort is not None:
                from dataclasses import replace as _replace_effort

                params = params.model_copy(
                    update={
                        "profile": _replace_effort(
                            params.profile,
                            effort=_pin_effort,
                            effort_source=ModelSource.ENV,
                        )
                    }
                )
            reported_path = (params.workspace_path or "").strip() or None
            claimant = Claimant(
                bridge_path=reported_path,
                bridge_workspace_id=params.profile.workspace_id,
                explicit=params.workspace_explicit,
            )
            workspace_path: str | None
            workspace_kind: str | None
            workspace_id: str | None
            join_route = "grant" if grant_session is not None else "bearer"
            skip_claimant_check = bool(grant_session is not None and grant_session.allow_takeover)
            if grant_session is not None and grant_session.adopt_workspace:
                raise RpcError(
                    INVALID_PARAMS,
                    "adopt_workspace is only supported for implementer and worker grants",
                )
            if params.workspace_explicit:
                if params.profile.workspace_id is None:
                    raise RpcError(
                        INVALID_PARAMS,
                        f"explicit HUB_WORKSPACE {reported_path or '(unset)'} has no matching "
                        f"identity for agent {name!r}; provision a clone with "
                        "robomate workspace --clone for that agent, or unset HUB_WORKSPACE "
                        "to use a generated worktree",
                    )
                if reported_path is None:
                    raise RpcError(
                        INVALID_PARAMS, "explicit orchestrator join names no workspace_path"
                    )
                workspace_path = reported_path
                workspace_kind = "clone"
                workspace_id = params.profile.workspace_id
            elif self.worktree_manager is not None:
                from .worktrees import WorktreeError

                try:
                    worktree_path, worktree_id = self.worktree_manager.ensure(name)
                except WorktreeError as exc:
                    raise RpcError(INVALID_PARAMS, str(exc)) from exc
                from dataclasses import replace as _replace

                params = params.model_copy(
                    update={"profile": _replace(params.profile, workspace_id=worktree_id)}
                )
                workspace_path = str(worktree_path)
                workspace_kind = "worktree"
                workspace_id = worktree_id
            else:
                workspace_path = None
                workspace_kind = None
                workspace_id = params.profile.workspace_id
            try:
                bridge_source = sanitize_bridge_source(params.bridge_source)
            except ValueError as exc:
                raise RpcError(INVALID_PARAMS, str(exc)) from exc
            current = self._check_session(*caller, takeover=params.takeover)
            self.ops.store.join_orchestrator(
                name,
                caller[1],
                params.profile,
                workspace_path=workspace_path,
                workspace_kind=workspace_kind,
                claimant=claimant,
                superseding=current is not None and current.session != caller[1],
                bridge_source=bridge_source,
                join_route=join_route,
                skip_claimant_check=skip_claimant_check,
            )
            if warning := bridge_revision_warning(bridge_source, _robomate_revision()):
                logger.warning("Orchestrator %s join: %s", name, warning)
            self.orchestrator = current
            profile = self._negotiate_wait(
                params.profile.harness, params.profile.harness_source, ad
            )
            self._accept_session(
                *caller,
                takeover=params.takeover,
                joined=OrchestratorSession(
                    name,
                    caller[1],
                    self.ops.store.clock(),
                    params.profile.harness,
                    params.profile.harness_source,
                    profile,
                    harness_mode=harness_mode,
                ),
            )
            self.ops.store.renew_event_leases()
            unchanged = self._guide_hashes.get(caller[1]) == digest
            self._guide_hashes[caller[1]] = digest
            state = self.ops.store.get_state()
            workflow = state.get("workflow")
            active = workflow is not None and workflow["status"] in (
                "active",
                "paused",
                "escalated",
            )
            return {
                "status": "registered",
                "agent": name,
                "role": "orchestrator",
                "standing_role": "orchestrator",
                "session": caller[1],
                "wait_profile": asdict(profile),
                "hub": dict(self.hub_info or {}) | {"forge": forge},
                "guide": f"unchanged ({digest})" if unchanged else guide,
                "guide_sha256": digest,
                "state": state,
                "unacked_delivered": state["unacked_delivered"],
                "workspace_path": workspace_path,
                "workspace_id": workspace_id,
                "workspace_kind": workspace_kind,
                "join_route": join_route,
                "setup": _join_setup,
                "model": params.profile.model,
                "model_source": params.profile.model_source.value,
                "effort": params.profile.effort,
                "effort_source": params.profile.effort_source.value,
                "resume_procedure": (
                    "Call get_state first; independently read the known change request "
                    "and its head, state, base and merge commit using the forge appendix. "
                    "Compare stored tasks/results and unacknowledged deliveries; "
                    "log discrepancies, then route one safe next action under the "
                    "guide's On resume procedure. Never duplicate an active task."
                )
                if active
                else None,
                "next_call": "get_state",
            }
        if method == "hub.heartbeat":
            if caller is None:
                raise RpcError(INVALID_REQUEST, "orchestrator session headers are required")
            params = payload.get("params", {})
            if not isinstance(params, dict) or set(params) - {"detach"}:
                raise RpcError(INVALID_PARAMS, "hub.heartbeat accepts only detach")
            detach = params.get("detach", False)
            if not isinstance(detach, bool):
                raise RpcError(INVALID_PARAMS, "detach must be a boolean")
            if detach:
                await self._detach_session(*caller)
            else:
                ad = self._wait_advertisement(request)
                self._accept_session(*caller, resume=ad, harness_mode=self._harness_mode(request))
                # Bridge liveness only: never activity (#144).
                self.ops.store.note_orchestrator_heartbeat(caller[1])
            return {"ok": True}
        if method == "hub.record_calls":
            if caller is None:
                raise RpcError(INVALID_REQUEST, "orchestrator session headers are required")
            params = payload.get("params")
            rows = params.get("calls") if isinstance(params, dict) else None
            if not isinstance(rows, list) or len(rows) > 32:
                raise RpcError(INVALID_PARAMS, "calls must be a list of at most 32 rows")
            records = []
            rejected = 0
            for row in rows:
                try:
                    records.append(self._call_record(row, caller[0]))
                except RpcError as exc:
                    if exc.code != INVALID_PARAMS:
                        raise
                    rejected += 1
            # These rows describe completed calls. A bridge superseded during
            # restart still needs to flush them, but accounting must never
            # change which orchestrator session owns future operations.
            if self.accounting is None or not self.accounting.enabled:
                return {"recorded": 0, "rejected": rejected, "disabled": True}
            recorded = sum(self.accounting.record(record) for record in records)
            return {"recorded": recorded, "rejected": rejected}
        operation = self._operations.get(method)
        if operation is None:
            raise RpcError(
                METHOD_NOT_FOUND,
                "Method not found; use the tool name supplied by the robomate bridge or the "
                "matching robomate CLI command",
            )
        # Omitted params mean no arguments; an explicit null is not an object.
        params = payload.get("params", {})
        if not isinstance(params, dict):
            raise RpcError(INVALID_PARAMS, "params must be an object")
        unexpected = sorted(params.keys() - self._params[method])
        if unexpected:
            raise RpcError(
                INVALID_PARAMS,
                (
                    "unexpected closeout params"
                    if "closeout_report" in method
                    else f"unexpected params for {method}: {unexpected}"
                ),
            )
        if caller is None:
            raise RpcError(
                INVALID_REQUEST,
                f"{method} requires the {ACTOR_HEADER} and {SESSION_HEADER} headers",
            )
        wait_timeout_s = None
        if method == "wait_for_event":
            # Validate before clamping. RPC continues to accept numeric strings.
            requested = WaitTimeout.model_validate({"timeout_s": params.get("timeout_s")})
            current = self._accept_session(
                *caller,
                resume=self._wait_advertisement(request),
                harness_mode=self._harness_mode(request),
            )
            limit = current.wait_profile.max_hold_s if current.wait_profile else FALLBACK_WAIT_S
            wait_timeout_s = self.ops.bounded_wait(requested.timeout_s, max_hold_s=limit)
        else:
            self._accept_session(*caller)
        hold_s = 75.0 if wait_timeout_s is None else wait_timeout_s
        token = CALLER.set(Caller(*caller, wait_timeout_s=wait_timeout_s))
        try:
            with self.ops.store.orchestrator_call(caller[1], method, hold_s):
                result = await self._run_held(request, caller, method, operation, params)
        finally:
            CALLER.reset(token)
        if self.orchestrator is not None and caller[1] != self.orchestrator.session:
            self._expire_wait_delivery(method, result)
            raise RpcError(CONFLICT, "superseded by a newer orchestrator session")
        return result

    async def _run_timeline_hold(
        self,
        request: Request,
        *,
        run_id: str | None,
        after_watermarks: dict[str, int],
        limit: int,
        notes: bool,
        wait_s: float,
    ) -> dict[str, Any]:
        """Hold a read-only timeline follow request and cancel it on disconnect."""

        work = asyncio.create_task(
            self.ops.store.wait_for_timeline(
                run_id=run_id,
                after_watermarks=after_watermarks,
                limit=limit,
                notes=notes,
                wait_s=wait_s,
            )
        )

        async def watch_disconnect() -> None:
            while (await request.receive())["type"] != "http.disconnect":
                pass
            work.cancel()

        disconnected = asyncio.create_task(watch_disconnect())
        try:
            done, _ = await asyncio.wait((disconnected, work), return_when=asyncio.FIRST_COMPLETED)
            disconnected.cancel()
            await asyncio.gather(disconnected, return_exceptions=True)
            if disconnected in done and not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                raise RpcError(CONFLICT, "timeline follow cancelled")
            return work.result()
        except BaseException:
            work.cancel()
            disconnected.cancel()
            await asyncio.gather(disconnected, work, return_exceptions=True)
            raise

    async def _run_held(
        self,
        request: Request,
        caller: tuple[str, str],
        method: str,
        operation: Callable[..., Awaitable[Any]],
        params: dict[str, Any],
    ) -> Any:
        session = caller[1]

        async def operate() -> Any:
            # A replacement may have registered before this task started.
            self._check_session(*caller)
            return await operation(**params)

        work = asyncio.create_task(operate())
        held = _HeldCall(work)
        calls = self._held_calls.setdefault(session, set())
        calls.add(held)

        async def watch_disconnect() -> None:
            # The route has already consumed the full request body.
            while (await request.receive())["type"] != "http.disconnect":
                pass
            held.cancel()

        disconnected = asyncio.create_task(watch_disconnect())
        try:
            # Only substantive RPCs reach here. The bridge's automatic
            # heartbeat and accounting calls must let a silent holder expire.
            renew_after = self.ops.store.default_event_lease_s / 2
            renew = self.ops.store.renew_event_leases()
            while True:
                done, _ = await asyncio.wait(
                    (disconnected, work),
                    timeout=renew_after if renew else None,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if done:
                    break
                # A connected pacing wait can itself outlast the lease. A
                # superseded or detached call cannot renew another session's lease.
                renew = (
                    not held.detached
                    and session not in self._superseded_sessions
                    and self.ops.store.renew_event_leases()
                )
            disconnected.cancel()
            await asyncio.gather(disconnected, return_exceptions=True)
            if disconnected in done or held.detached:
                raise RpcError(CONFLICT, "orchestrator call cancelled")
            return work.result()
        except BaseException:
            held.cancel()
            disconnected.cancel()
            results = await asyncio.gather(disconnected, work, return_exceptions=True)
            # The event poll can lease and return in the same turn as the
            # disconnect. Only its delivery ID belongs to this cancelled call.
            self._expire_wait_delivery(method, results[1])
            raise
        finally:
            calls.remove(held)
            if not calls:
                del self._held_calls[session]
            held.finished.set()

    def _expire_wait_delivery(self, method: str, result: Any) -> None:
        if method == "wait_for_event" and isinstance(result, dict):
            event = result.get("event")
            if isinstance(event, dict) and isinstance(event.get("delivery_id"), str):
                self.ops.store.expire_event_leases(event["delivery_id"])

    async def _detach_session(self, actor: str, session: str) -> None:
        self.orchestrator = self._check_session(actor, session, detaching=True)
        # Keep ownership and the explicit takeover requirement. Detach may
        # also arrive before the bridge's first operation reached this hub.
        self.ops.store.activity.orchestrator_detached(session)
        calls = tuple(self._held_calls.get(session, ()))
        for call in calls:
            call.detached = True
            call.cancel()
        await asyncio.gather(*(call.finished.wait() for call in calls))

    @staticmethod
    def _call_record(row: Any, actor: str) -> CallRecord:
        if not isinstance(row, dict) or set(row) != {
            "boundary",
            "actor",
            "tool",
            "outcome",
            "bytes_in",
            "bytes_out",
            "started",
            "finished",
            "status",
            "content_bytes",
            "repeat_bytes",
            "task_id",
        }:
            raise RpcError(INVALID_PARAMS, "invalid call record")
        if row["boundary"] != "mcp" or row["actor"] != actor:
            raise RpcError(INVALID_PARAMS, "call record actor or boundary mismatch")
        if row["tool"] not in (
            *OPERATIONS,
            "join",
            "whoami",
            "get_role_guide",
            "initialize",
            "tools/list",
            "ping",
            "resources/list",
            "prompts/list",
            "unknown",
            "other",
        ):
            raise RpcError(INVALID_PARAMS, "invalid call tool")
        if row["outcome"] not in ("ok", "error", "null_event", "event"):
            raise RpcError(INVALID_PARAMS, "invalid call outcome")
        for key in ("bytes_in", "bytes_out", "content_bytes", "repeat_bytes"):
            value = row[key]
            if (key in ("bytes_in", "bytes_out") and value is None) or (
                value is not None and (type(value) is not int or value < 0)
            ):
                raise RpcError(INVALID_PARAMS, f"invalid {key}")
        if row["status"] is not None or (
            row["task_id"] is not None and hub_id(row["task_id"]) is None
        ):
            raise RpcError(INVALID_PARAMS, "invalid call status or task_id")
        for key in ("tool", "outcome", "started", "finished"):
            if not isinstance(row[key], str) or len(row[key]) > 128:
                raise RpcError(INVALID_PARAMS, f"invalid {key}")
        try:
            started = datetime.fromisoformat(row["started"].replace("Z", "+00:00"))
            finished = datetime.fromisoformat(row["finished"].replace("Z", "+00:00"))
        except ValueError:
            raise RpcError(INVALID_PARAMS, "invalid call timestamps") from None
        if started.tzinfo is None or finished.tzinfo is None:
            raise RpcError(INVALID_PARAMS, "invalid call timestamps")
        if row["repeat_bytes"] is not None and (
            row["content_bytes"] is None or row["repeat_bytes"] > row["content_bytes"]
        ):
            raise RpcError(INVALID_PARAMS, "invalid repeat_bytes")
        return CallRecord(**row)

    @staticmethod
    def _wait_advertisement(request: Request) -> WaitAdvertisement | None:
        raw = request.headers.get(WAIT_ADVERTISEMENT_HEADER)
        if raw is None:
            return None
        try:
            return WaitAdvertisement.from_wire(json.loads(raw))
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, f"wait_advertisement: {exc}") from exc

    @staticmethod
    def _harness_mode(request: Request) -> str | None:
        """The launch mode the orchestrator bridge declared, if it sent one (#775)."""

        raw = request.headers.get(HARNESS_MODE_HEADER)
        if raw is None:
            return None
        if not valid_wait_mode(raw):
            raise RpcError(INVALID_REQUEST, f"{HARNESS_MODE_HEADER} must be a lowercase identifier")
        return raw

    def _negotiate_wait(
        self, harness: str, source: ModelSource, ad: WaitAdvertisement | None
    ) -> EffectiveWaitProfile:
        settings = self.ops.settings
        return negotiate_wait(harness, source, ad, settings.max_wait_s if settings else MAX_WAIT_S)

    def _check_session(
        self, actor: str, session: str, *, takeover: bool = False, detaching: bool = False
    ) -> OrchestratorSession | None:
        if session in self._superseded_sessions:
            raise RpcError(CONFLICT, "superseded by a newer orchestrator session")
        current = self.orchestrator
        if current is None:
            recorded = self.ops.store.joined_orchestrator()
            if recorded is not None:
                current = OrchestratorSession(
                    recorded.name,
                    recorded.worker_instance_id,
                    datetime.fromisoformat(recorded.last_seen),
                    recorded.harness,
                    recorded.harness_source,
                )
        if current is not None:
            if current.session == session:
                if current.actor != actor:
                    raise RpcError(
                        CONFLICT,
                        "orchestrator session belongs to another actor; use the "
                        "operator-assigned name and session or ask the operator to recover the "
                        "bridge",
                    )
                activity = self.ops.store.activity.orchestrator()
                if not detaching and activity is not None and activity.detached:
                    raise RpcError(
                        CONFLICT,
                        "orchestrator session detached; ask the operator to resume the assigned "
                        "orchestrator bridge",
                    )
            elif not takeover:
                raise RpcError(
                    CONFLICT,
                    "an orchestrator is already attached; ask the operator to confirm recovery "
                    "before using join with takeover=true",
                )
        return current

    def _accept_session(
        self,
        actor: str,
        session: str,
        *,
        takeover: bool = False,
        joined: OrchestratorSession | None = None,
        resume: WaitAdvertisement | None = None,
        harness_mode: str | None = None,
    ) -> OrchestratorSession:
        current = self._check_session(actor, session, takeover=takeover)
        if current is not None and current.session != session:
            self._superseded_sessions.add(current.session)
            self.ops.store.expire_event_leases()
            self._record_audit(actor, session, SUPERSEDE_METHOD, "ok")
            current = None
        now = self.ops.store.clock()
        current = joined or current or OrchestratorSession(actor, session, now)
        if resume is not None and current.wait_profile is None:
            current = replace(
                current,
                wait_profile=self._negotiate_wait(current.harness, current.harness_source, resume),
            )
        if harness_mode is not None and current.harness_mode != harness_mode:
            current = replace(current, harness_mode=harness_mode)
        self.orchestrator = replace(current, last_seen=now)
        self.ops.store.note_orchestrator_session(actor, session)
        return self.orchestrator


def _is_terminal_transition(payload: Any) -> bool:
    """Whether this RPC moves a workflow to `done` or `abandoned` (#23)."""

    if not isinstance(payload, dict):
        return False
    method = payload.get("method")
    if method == "hub.abandon":
        return True
    if method != "set_workflow_status":
        return False
    params = payload.get("params")
    return isinstance(params, dict) and params.get("status") in ("done", "abandoned")


def _valid_id(request_id: Any) -> bool:
    """JSON-RPC 2.0 ids are a string, a number, or null.

    Python's parser reads `1e400` as inf and accepts `NaN`; neither can be
    echoed as JSON, so such an id is as unusable as an object would be.
    """

    if isinstance(request_id, float):
        return math.isfinite(request_id)
    return request_id is None or (
        isinstance(request_id, str | int) and not isinstance(request_id, bool)
    )


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    if not _valid_id(request_id):
        request_id = None
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
