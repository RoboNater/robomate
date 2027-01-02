"""Durable hub state and the blocking reads layered on top of it.

Every worker intent in spec §4.1 and every Alice action in §4.2 that a worker
can observe lands here. The A2A wire format stays in `protocol`; this module
deals only in records and in the wakeups that release a held request.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import tempfile
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from sqlite3 import Connection, Row
from time import monotonic
from typing import Any, TypeVar, cast
from uuid import uuid4

from agent_hub_common import (
    DEFAULT_EVENT_LEASE_S,
    MAX_MESSAGE_PART_BYTES,
    MAX_STATEMENT_BYTES,
    MAX_TYPED_RESULT_BYTES,
    SHA_HEX_40_RE,
    UNKNOWN,
    WORKER_STANDING_ROLES,
    AgentProfile,
    AgentStatus,
    CloseoutContext,
    CloseoutResult,
    EventKind,
    EventState,
    ImplementerOutcome,
    ImplementerResult,
    MetaKeys,
    ModelSource,
    RebaseResult,
    ReviewerResult,
    ReviewerVerdict,
    StandingRole,
    TaskResult,
    TaskRole,
    TaskState,
    WorkflowPolicy,
    WorkflowStatus,
    standing_role_accepts_task,
    to_iso,
    utcnow,
    validate_agent_name,
)
from agent_hub_common.agent_dirs import agent_dir_mode
from agent_hub_common.compatibility import source_revision
from agent_hub_common.grants import (
    DEFAULT_GRANT_TTL_S,
    MAX_GRANT_TTL_S,
    MIN_GRANT_TTL_S,
    generate_secure_secret,
    generate_session_token,
    generate_short_code,
    hash_grant_secret,
    hash_session_token,
    parse_grant_token,
    validate_start_from,
)
from pydantic import ValidationError

from .activity import (
    ACTIVE,
    BRIDGE_CONNECTED_S,
    CONNECTED,
    DISCONNECTED,
    EVENT_BACKLOG,
    FINISHED,
    HOLDING,
    IDLE,
    IDLE_AFTER_S,
    NO_HUB_CALL,
    NO_TASK_PROGRESS,
    NOT_SEEN,
    PAUSED,
    Activity,
    ActivityTracker,
)
from .database import database
from .guides import guide_digests
from .merge_gate import CiStatus, GateReport, Mergeable, PrState, ci_may_resolve
from .signals import EVENT_KEY, TIMELINE_KEY, Signals, context_key, task_key
from .stored_results import read_result, task_history

logger = logging.getLogger(__name__)

DEFAULT_GOAL = "Drive the assigned GitHub issue to a merged pull request."
DEFAULT_LEASE_MIN = 30.0
DEFAULT_MAX_TASK_LEASE_MIN = 120.0
DEFAULT_STALL_AFTER_MIN = 20.0
# How many of the oldest unconsumed events a stall assessment names.
STALL_EVENT_SAMPLE = 5
DEFAULT_PROFILE = AgentProfile()
LOST_REASON = "worker_lost"
MAX_CHECK_NAME_CHARS = 256
# Ignore small wall/monotonic differences from sampling and clock correction.
CLOCK_JUMP_TOLERANCE_S = 5.0

TERMINAL_STATES = (TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELED)
_TERMINAL_REPLY = object()
_CURRENT_WORKFLOW = object()
_UNSET_WORKFLOW_ID = object()
OPEN_STATES = (TaskState.SUBMITTED, TaskState.WORKING, TaskState.INPUT_REQUIRED)
# A hub runs one live workflow at a time; `queued` waits behind it (M2 Step 3).
LIVE_STATUSES = (WorkflowStatus.ACTIVE, WorkflowStatus.PAUSED, WorkflowStatus.ESCALATED)
LIVE_STATUS_VALUES = tuple(status.value for status in LIVE_STATUSES)
TERMINAL_WORKFLOW_STATUSES = (WorkflowStatus.DONE, WorkflowStatus.ABANDONED)
_LIVE_STATUS_SQL = ", ".join(f"'{status}'" for status in LIVE_STATUSES)
_TERMINAL_STATUS_SQL = ", ".join(f"'{status}'" for status in TERMINAL_WORKFLOW_STATUSES)
_ACTIONABLE_EVENT = f"""(
    event.workflow_id IS NULL
    OR workflow.status IN ({_LIVE_STATUS_SQL})
    OR (workflow.status = 'queued' AND event.kind = 'work_submitted')
    OR (workflow.status = 'abandoned' AND event.kind = 'workflow_abandoned')
) AND (
    event.kind != 'orchestrator_action_due'
    OR (workflow.status = 'active' AND NOT EXISTS (
        SELECT 1 FROM operator_question
        WHERE workflow_id = workflow.id AND answered IS NULL AND withdrawn IS NULL
    ))
)"""
_EVENT_WORKFLOW_JOIN = " FROM event LEFT JOIN workflow ON workflow.id = event.workflow_id"
_OPEN_OPERATOR_QUESTION = (
    " FROM operator_question JOIN workflow ON workflow.id = operator_question.workflow_id"
    f" WHERE answered IS NULL AND withdrawn IS NULL AND workflow.status IN ({_LIVE_STATUS_SQL})"
)
_WORKER_RETURN_MATCH = (
    f"checkin.kind = '{EventKind.AGENT_CHECKED_IN.value}'"
    " AND checkin.workflow_id = operator_question.workflow_id"
    " AND checkin.id > operator_question.asked_after_event_id"
    " AND json_extract(checkin.payload_json, '$.agent') = operator_question.waiting_on_agent"
    " AND json_extract(checkin.payload_json, '$.workspace_id')"
    " = operator_question.waiting_on_workspace_id"
)
_WORKER_REJOINED_AT = (
    "CASE WHEN waiting_on_agent IS NOT NULL THEN"
    f" (SELECT checkin.ts FROM event AS checkin WHERE {_WORKER_RETURN_MATCH}"
    " ORDER BY checkin.id DESC LIMIT 1) END AS worker_rejoined_at"
)
# Diagnostic recency is deliberately independent of the workflow's stall
# thresholds: tuning when to report a stall should not erase recent bad IDs.
FAILED_TASK_CALL_WINDOW = timedelta(minutes=20)


@dataclass(frozen=True, slots=True)
class CiWatch:
    id: int
    pr_url: str
    head_sha: str
    deadline: datetime | None


def _live_placeholders() -> str:
    return ", ".join("?" * len(LIVE_STATUSES))


def _new_run_id(now: datetime) -> str:
    """A new run ID: `<YYYYMMDD>_<8 hex>`, unique per hub (mvp-spec §7.2)."""

    return f"{now.strftime('%Y%m%d')}_{uuid4().hex[:8]}"


def _statement_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _robomate_version() -> str:
    """The installed robomate version for run manifests (r1-3)."""

    try:
        from importlib.metadata import PackageNotFoundError, version

        for dist in ("robomate-cli", "agent-hub", "robomate"):
            try:
                return version(dist)
            except PackageNotFoundError:
                continue
    except Exception:
        pass
    return UNKNOWN


_GIT_REVISION: str | None = None
_GIT_REVISION_PATH: str | None = None
_GIT_REVISION_DIRTY: bool | None = None


def _robomate_source() -> tuple[str, str | None, bool | None]:
    """Where and how clean the robomate checkout manifest writes describe is.

    Returns `(revision, source_path, dirty)`. An installed Git distribution
    supplies its recorded commit when there is no checkout; otherwise the
    revision is `unknown`. `source_path` names
    the directory `git_revision` was read from, and `dirty` is whether that
    checkout had uncommitted *tracked* changes (`--untracked-files=no`; harness
    scratch is not part of the code revision).

    Computed once per process (r1-4): manifest writes must not shell out on
    every call, and a non-checkout install must not attribute an unrelated
    repository's HEAD to robomate.
    """

    global _GIT_REVISION, _GIT_REVISION_PATH, _GIT_REVISION_DIRTY
    if _GIT_REVISION is not None:
        return _GIT_REVISION, _GIT_REVISION_PATH, _GIT_REVISION_DIRTY
    try:
        repo_root = Path(__file__).resolve().parents[4]
        # Only a robomate checkout has both markers; an installed wheel's
        # ancestor could be any directory.
        if (repo_root / ".git").exists() and (repo_root / "pyproject.toml").is_file():
            revision = source_revision(repo_root)
            if revision != UNKNOWN:
                _GIT_REVISION = revision
                _GIT_REVISION_PATH = str(repo_root)
                # A status failure cannot invalidate a revision already read:
                # keep it and leave `dirty` unknown (#814 review r1-2).
                try:
                    status = subprocess.run(
                        ["git", "status", "--porcelain", "--untracked-files=no"],
                        cwd=repo_root,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        stdin=subprocess.DEVNULL,
                        timeout=5,
                    )
                except Exception:
                    return _GIT_REVISION, _GIT_REVISION_PATH, _GIT_REVISION_DIRTY
                if status.returncode == 0:
                    _GIT_REVISION_DIRTY = bool(status.stdout.strip())
                return _GIT_REVISION, _GIT_REVISION_PATH, _GIT_REVISION_DIRTY
    except Exception:
        pass
    _GIT_REVISION = source_revision(None)
    return _GIT_REVISION, _GIT_REVISION_PATH, _GIT_REVISION_DIRTY


def _robomate_revision() -> str:
    """The robomate source revision for run manifests; `unknown` when unreadable."""

    return _robomate_source()[0]


def _read_hub_json_for_manifest(state_dir: Path) -> dict[str, Any]:
    """Best-effort hub identity for manifests; missing files read as unknown."""

    try:
        raw = (state_dir / "hub.json").read_text(encoding="utf-8")
        value = json.loads(raw)
        if isinstance(value, dict):
            return value
    except Exception:
        pass
    return {}


def _previous_manifest(runs_dir: Path) -> dict[str, Any] | None:
    """The manifest this run already wrote, when it is readable JSON.

    The start write records the code and guides the run was served from (#814)
    and the done write must not replace them with a post-run disk state.
    """

    try:
        value = json.loads((runs_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


T = TypeVar("T")


class StoreError(RuntimeError):
    """Base class for refusals that the protocol layer maps onto A2A errors."""


class NotFoundError(StoreError):
    """Raised when an addressed agent or task does not exist."""


class ConflictError(StoreError):
    """Raised when an operation contradicts the current state."""


SUPERSEDED_WORKER_RECOVERY = "stop using this session and ask the operator which session to resume"


class IdempotencyConflictError(ConflictError):
    """Raised when an operation is retried with a conflicting payload."""


class DuplicateAgentError(ConflictError):
    """Raised when a second live worker claims an existing agent name."""


class TakeoverRefusedError(DuplicateAgentError):
    """Raised when a different claimant would inherit an open task or workflow."""


# The remedy a refused claimant is told, and that #512's launcher matches on the
# `takeover refused:` marker above it. Never add holder- or claimant-specific
# text here: the mismatch details go before it.
TAKEOVER_REFUSED_REMEDY = (
    "This seat belongs to another session. Do not retry or take over again: stop and "
    "report blocked to the operator. The operator can release the agent (release_agent) "
    "or stop the other session before a fresh join."
)


@dataclass(frozen=True, slots=True)
class Claimant:
    """Where a re-registering bridge actually is, as reported at check-in (#510).

    `bridge_path` is the cwd the bridge reports (`MetaKeys.WORKSPACE_PATH`);
    `bridge_workspace_id` is the explicit clone identity it sent *before* the
    hub replaces it with a worktree id; `explicit` records whether it named
    `HUB_WORKSPACE`. `None` as a whole means a legacy/prepared check-in with
    no gate.
    """

    bridge_path: str | None
    bridge_workspace_id: str | None
    explicit: bool


class PayloadTooLargeError(StoreError):
    """Raised when transcript or typed-result data exceeds the contract cap."""


class InvalidPolicyError(StoreError):
    """Raised before an invalid create-once workflow policy is persisted."""


class JoinGrantError(StoreError):
    """Raised when redeeming a join grant fails with an actionable refusal (#809)."""

    def __init__(self, code: str, status_code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.message = message


@dataclass(frozen=True, slots=True)
class GrantSessionRecord:
    """In-memory session credential minted when an operator join grant is redeemed (#809)."""

    grant_id: str
    agent_name: str
    standing_role: StandingRole
    adopt_workspace: bool = False
    start_from: str | None = None
    allow_takeover: bool = False


@dataclass(frozen=True, slots=True)
class AgentRecord:
    name: str
    capabilities: list[str]
    status: AgentStatus
    context_id: str
    last_seen: str
    worker_instance_id: str
    last_heartbeat: str
    last_progress_at: str | None
    current_task_id: str | None
    # The identity profile (§3), flat so `get_state` shows it per agent.
    harness: str = UNKNOWN
    harness_version: str = UNKNOWN
    provider: str = UNKNOWN
    model: str = UNKNOWN
    model_source: ModelSource = ModelSource.UNKNOWN
    workspace_id: str | None = None
    # Where the agent works (M2 Step 7a, #244): the worktree path with kind
    # `worktree`, an explicit `HUB_WORKSPACE` clone path with kind `clone`, or
    # an operator-authorized adopted checkout with kind `adopted` (#809).
    # NULL for rows written before v25.
    workspace_path: str | None = None
    workspace_kind: str | None = None
    # How the agent joined (`bearer` or `grant`) and any starting ref carried
    # from a join grant (#809). NULL for rows written before v40.
    join_route: str | None = None
    start_from: str | None = None
    # What the runtime reported, kept even when a configured `model` won (#77).
    declared_model: str = UNKNOWN
    # The peer address the hub saw at check-in and most recently (#126). An
    # observation, never identity: None when the hub did not see one.
    checkin_remote_addr: str | None = None
    last_remote_addr: str | None = None
    standing_role: StandingRole = StandingRole.WORKER
    harness_source: ModelSource = ModelSource.UNKNOWN
    effort: str = UNKNOWN
    effort_source: ModelSource = ModelSource.UNKNOWN
    # Where the joining bridge said its code came from (#814); None when it
    # reported nothing.
    bridge_source: dict[str, Any] | None = None
    reattached_task: dict[str, Any] | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class TaskRecord:
    id: str
    workflow_id: str
    assignee: str | None
    role: str
    title: str
    instructions: str
    state: TaskState
    lease_expires: str | None
    lease_duration_s: float
    result: dict[str, Any] | None
    created: str
    updated: str
    # The PR head a review or rebase is bound to (#27, #41); None when unbound.
    pr_head_sha: str | None = None
    # The durable event whose handling created this task (#51); direct tasks are unbound.
    source_event_id: int | None = None
    # The run this task belongs to (M2 Step 3, #240); None only for rows read
    # without their workflow join.
    run_id: str | None = None
    # The statement this run was started from, if any.
    statement_sha256: str | None = None
    # The run's branch `robomate/<hub>/<agent>/<label>` (M2 Step 7c, #315);
    # None until the first implementer assignment names it.
    branch: str | None = None
    # Optional branch or SHA to branch from instead of origin/<default> (#809).
    start_from: str | None = None
    # Transient redelivery marker (#326): True only when `await_assignment`
    # returns a task the caller already holds. Never persisted; `_task()`
    # always reads False and `get_state()` omits it. Additive metadata, so
    # wire `hub.schema_version` stays 1 (mvp-spec §3).
    closeout_context: dict[str, Any] | None = None
    already_held: bool = field(default=False, compare=False)


@dataclass(frozen=True, slots=True)
class MessageRecord:
    id: int
    task_id: str | None
    context_id: str
    sender: str
    direction: str
    parts: list[dict[str, Any]]
    ts: str
    # Nullable run attribution (M4 Step 6a, #723): the workflow that owns the
    # record, or None for true hub-level records.
    workflow_id: str | None = None


@dataclass(frozen=True, slots=True)
class EventRecord:
    id: int
    kind: EventKind
    payload: dict[str, Any]
    ts: str
    state: EventState = EventState.QUEUED
    delivery_id: str | None = None
    delivery_attempts: int = 0
    delivered_at: str | None = None
    delivery_expires: str | None = None
    acked_at: str | None = None
    # Nullable run attribution (M4 Step 6a, #723), exposed additively in
    # records and re-briefing. `run_id` is derived from the workflow row and
    # never stored on the event itself.
    workflow_id: str | None = None
    run_id: str | None = None


@dataclass(frozen=True, slots=True)
class Released:
    """Sentinel returned instead of a task when Alice has released the agent."""

    agent: str


def _json_object(raw: str | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    loaded: Any = json.loads(raw)
    return loaded if isinstance(loaded, dict) else None


def _ids(ids: Sequence[int]) -> str:
    return ", ".join(str(i) for i in ids)


def _json_size_bytes(value: Any) -> int:
    """Return the compact UTF-8 JSON size used by the wire payload caps."""

    encoded = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return len(encoded)


def _agent(row: Row) -> AgentRecord:
    capabilities: Any = json.loads(row["capabilities_json"])
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    return AgentRecord(
        name=row["name"],
        capabilities=[str(item) for item in capabilities] if isinstance(capabilities, list) else [],
        status=AgentStatus(row["status"]),
        context_id=row["context_id"],
        last_seen=row["last_seen"],
        worker_instance_id=row["worker_instance_id"],
        last_heartbeat=row["last_heartbeat"],
        last_progress_at=row["last_progress_at"],
        current_task_id=row["current_task_id"],
        harness=row["harness"],
        harness_version=row["harness_version"],
        provider=row["provider"],
        model=row["model"],
        model_source=ModelSource(row["model_source"]),
        workspace_id=row["workspace_id"],
        workspace_path=str(row["workspace_path"])
        if "workspace_path" in keys and row["workspace_path"] is not None
        else None,
        workspace_kind=str(row["workspace_kind"])
        if "workspace_kind" in keys and row["workspace_kind"] is not None
        else None,
        join_route=str(row["join_route"])
        if "join_route" in keys and row["join_route"] is not None
        else None,
        start_from=str(row["start_from"])
        if "start_from" in keys and row["start_from"] is not None
        else None,
        declared_model=row["declared_model"] or UNKNOWN,
        checkin_remote_addr=row["checkin_remote_addr"],
        last_remote_addr=row["last_remote_addr"],
        standing_role=StandingRole(row["standing_role"]),
        harness_source=ModelSource(row["harness_source"]),
        effort=row["effort"],
        effort_source=ModelSource(row["effort_source"]),
        bridge_source=_json_object(row["bridge_source_json"])
        if "bridge_source_json" in keys
        else None,
    )


def _model_mismatch(model_source: ModelSource, model: str, declared_model: str) -> bool:
    """True when the operator's configured model and the runtime's own claim differ.

    Only a configured model can disagree with a declaration: a declared one is
    the same string by construction, and a runtime that reported nothing is not
    contradicting anyone. Recorded, never enforced (§3), and pairing still reads
    `model`.
    """

    return model_source is ModelSource.ENV and declared_model not in (UNKNOWN, model)


def _profile_fields(
    profile: AgentProfile, standing_role: StandingRole = StandingRole.WORKER
) -> dict[str, Any]:
    """The profile as an event payload: what Alice pairs workers on (§5)."""

    return {
        "standing_role": standing_role.value,
        "harness": profile.harness,
        "harness_source": profile.harness_source.value,
        "harness_version": profile.harness_version,
        "provider": profile.provider,
        "model": profile.model,
        "model_source": profile.model_source.value,
        "declared_model": profile.declared_model,
        "effort": profile.effort,
        "effort_source": profile.effort_source.value,
        "model_mismatch": _model_mismatch(
            profile.model_source, profile.model, profile.declared_model
        ),
        "capabilities": list(profile.capabilities),
        "workspace_id": profile.workspace_id,
    }


def _task(row: Row) -> TaskRecord:
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    return TaskRecord(
        id=row["id"],
        workflow_id=row["workflow_id"],
        assignee=row["assignee"],
        role=row["role"],
        title=row["title"],
        instructions=row["instructions"],
        state=TaskState(row["state"]),
        lease_expires=row["lease_expires"],
        lease_duration_s=float(row["lease_duration_s"]),
        result=_json_object(row["result_json"]),
        created=row["created"],
        updated=row["updated"],
        pr_head_sha=row["pr_head_sha"],
        source_event_id=row["source_event_id"],
        run_id=str(row["run_id"]) if "run_id" in keys and row["run_id"] is not None else None,
        statement_sha256=str(row["statement_sha256"])
        if "statement_sha256" in keys and row["statement_sha256"] is not None
        else None,
        branch=str(row["branch"]) if "branch" in keys and row["branch"] is not None else None,
        start_from=str(row["start_from"])
        if "start_from" in keys and row["start_from"] is not None
        else None,
        closeout_context=_json_object(row["closeout_context_json"])
        if "closeout_context_json" in keys
        else None,
    )


# Outcome fields kept for a terminal task in compact `get_state` (#1059):
# verdict/outcome, head SHAs, blocker, and the review URL. Dropped, because
# a routine read already carries them elsewhere or `full=True` restores
# them: stored result lists (tests, commits, findings, items), `pr_url`
# (also `workflow.pr_url`), and a typed result's `summary` (already in the
# acked task_completed event payload).
_COMPACT_RESULT_KEYS = (
    "outcome",
    "verdict",
    "status",
    "head_sha",
    "reviewed_head_sha",
    "review_url",
    "blocker",
)


def _compact_task_summary(summary: dict[str, Any]) -> dict[str, Any]:
    """Trim a terminal task summary for the default `get_state` read (#1059)."""

    if summary["state"] not in TERMINAL_STATES:
        return summary
    result = summary.get("result")
    compact_result: Any = result
    if isinstance(result, dict):
        compact_result = {
            key: result[key] for key in _COMPACT_RESULT_KEYS if result.get(key) is not None
        }
        # A synthetic failed/canceled result carries only status+summary;
        # its summary is the note, so keep it. Typed results repeat theirs
        # in the task_completed event Alice already acked.
        if "outcome" not in result and "verdict" not in result and result.get("summary"):
            compact_result["summary"] = result["summary"]
    return {
        "id": summary["id"],
        "assignee": summary["assignee"],
        "role": summary["role"],
        # Title stays (r1-2): the orchestrator guide matches and scans
        # titles before every assign_task.
        "title": summary["title"],
        "state": summary["state"],
        "result": compact_result,
        "pr_head_sha": summary["pr_head_sha"],
        "source_event_id": summary["source_event_id"],
    }


_LEGACY_KEY_MAP: dict[str, str] = {
    "kind": MetaKeys.KIND.value,
    "agent": MetaKeys.AGENT.value,
    "capabilities": MetaKeys.CAPABILITIES.value,
    "status": MetaKeys.STATUS.value,
    "timeout": MetaKeys.TIMEOUT.value,
    "timeout_s": MetaKeys.TIMEOUT_S.value,
    "retry_as_message_id": MetaKeys.RETRY_AS_MESSAGE_ID.value,
    "message_id": MetaKeys.RETRY_AS_MESSAGE_ID.value,
    "release": MetaKeys.RELEASE.value,
    "result": MetaKeys.RESULT.value,
    "role": MetaKeys.ROLE.value,
    "title": MetaKeys.TITLE.value,
    "assignee": MetaKeys.ASSIGNEE.value,
    "lease_expires": MetaKeys.LEASE_EXPIRES.value,
    "artifacts": MetaKeys.ARTIFACTS.value,
    "state": MetaKeys.STATE.value,
    "sender": MetaKeys.SENDER.value,
    "ts": MetaKeys.TS.value,
    "worker_instance_id": MetaKeys.WORKER_INSTANCE_ID.value,
    "current_task_id": MetaKeys.CURRENT_TASK_ID.value,
}


def _normalize_metadata(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize legacy unprefixed metadata keys to the hub.* namespace."""
    normalized: dict[str, Any] = {}
    for k, v in metadata.items():
        if k in _LEGACY_KEY_MAP:
            normalized[_LEGACY_KEY_MAP[k]] = v
        elif not k.startswith("hub."):
            normalized[f"hub.{k}"] = v
        else:
            normalized[k] = v
    return normalized


def _normalize_part(part: dict[str, Any]) -> dict[str, Any]:
    """Ensure part metadata uses the hub.* namespace."""
    metadata = part.get("metadata")
    if not isinstance(metadata, dict):
        return part
    new_part = dict(part)
    new_part["metadata"] = _normalize_metadata(metadata)
    return new_part


def _message(row: Row) -> MessageRecord:
    parts: Any = json.loads(row["parts_json"])
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    return MessageRecord(
        id=row["id"],
        task_id=row["task_id"],
        context_id=row["context_id"],
        sender=row["sender"],
        direction=row["direction"],
        parts=[_normalize_part(part) for part in parts if isinstance(part, dict)]
        if isinstance(parts, list)
        else [],
        ts=row["ts"],
        workflow_id=str(row["workflow_id"])
        if "workflow_id" in keys and row["workflow_id"] is not None
        else None,
    )


def _event(row: Row) -> EventRecord:
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    return EventRecord(
        id=row["id"],
        kind=EventKind(row["kind"]),
        payload=_json_object(row["payload_json"]) or {},
        ts=row["ts"],
        state=EventState(row["state"]),
        delivery_id=row["delivery_id"],
        delivery_attempts=row["delivery_attempts"],
        delivered_at=row["delivered_at"],
        delivery_expires=row["delivery_expires"],
        acked_at=row["acked_at"],
        workflow_id=str(row["workflow_id"])
        if "workflow_id" in keys and row["workflow_id"] is not None
        else None,
        run_id=str(row["run_id"]) if "run_id" in keys and row["run_id"] is not None else None,
    )


def text_part(text: str, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build the A2A text part shape the transcript stores."""

    part: dict[str, Any] = {"kind": "text", "text": text}
    if metadata:
        part["metadata"] = _normalize_metadata(metadata)
    return part


def _validated_workflow_policy(policy: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate only supplied rails and retain their compact stored shape."""

    try:
        validated = WorkflowPolicy.model_validate(dict(policy or {}))
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(item) for item in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
        raise InvalidPolicyError(
            f"invalid workflow policy: {details}. Correct the policy and retry "
            "start_workflow before assigning work."
        ) from exc
    # `auto` is resolved to bool by `hub.submit` before storage (M2 Step 4, r1-2);
    # the chat path must not store it unresolved, since the merge rule reads a bool.
    if validated.allow_no_ci == "auto":
        raise InvalidPolicyError(
            "invalid workflow policy: allow_no_ci 'auto' must be resolved to a bool "
            "via `robomate submit` (pass an explicit bool from chat)"
        )
    stored = validated.model_dump(mode="json", exclude_unset=True)
    # #924: persist the derived stall_action_after_min for new runs.
    # exclude_unset omits it (derivation leaves it unset on the model), and
    # rows written before #924 without the key stay disabled in _assess.
    stored.setdefault("stall_action_after_min", validated.stall_action_after_min)
    return stored


def _result_transcript_part(summary: str, status: TaskState) -> dict[str, Any]:
    """Keep internal transcript echoes within the part cap without shrinking results."""

    metadata: dict[str, Any] = {
        MetaKeys.KIND.value: "result",
        MetaKeys.STATUS.value: status.value,
    }
    part = text_part(summary, metadata=metadata)
    if _json_size_bytes(part) <= MAX_MESSAGE_PART_BYTES:
        return part
    return text_part(
        "Typed result recorded; full summary is retained in the task result.",
        metadata=metadata,
    )


@dataclass(frozen=True, slots=True)
class DeliveryBinding:
    pr_url: str | None = None
    approved_sha: str | None = None


@dataclass(frozen=True, slots=True)
class DoneTarget:
    workflow_id: str
    run_id: str
    pr_url: str
    approved_sha: str
    policy: WorkflowPolicy


def _pr_key(url: str) -> str:
    # Both forge gates accept an explicit default HTTPS port and normalize
    # project spelling. The gate itself still validates the URL against origin.
    scheme, separator, rest = url.strip().rstrip("/").partition("://")
    authority, slash, path = rest.partition("/")
    return (scheme + separator + authority.removesuffix(":443") + slash + path).casefold()


def _binding_after_result(
    binding: DeliveryBinding,
    role: str,
    body: dict[str, Any],
    state: str,
    assigned_head: str | None,
) -> DeliveryBinding:
    result: ImplementerResult | ReviewerResult | RebaseResult
    try:
        if role == TaskRole.IMPLEMENTER:
            result = ImplementerResult.model_validate(body)
        elif role == TaskRole.REVIEWER:
            result = ReviewerResult.model_validate(body)
        elif role == TaskRole.REBASE:
            result = RebaseResult.model_validate(body)
        else:
            return binding
    except ValidationError:
        # Raw status results and malformed historical results carry no binding.
        return binding
    url = _pr_key(result.pr_url) if result.pr_url else None
    if binding.pr_url and url and _pr_key(binding.pr_url) != url:
        raise ConflictError(
            f"workflow is already bound to {binding.pr_url}; "
            f"result reports a different PR/MR ({url}). Use one PR/MR per run."
        )
    if state != TaskState.COMPLETED:
        return binding
    url = binding.pr_url or url
    approved = binding.approved_sha
    if isinstance(result, ReviewerResult):
        reviewed = (result.reviewed_head_sha or "").lower()
        if result.verdict == ReviewerVerdict.APPROVED and reviewed == assigned_head:
            approved = reviewed
        elif result.verdict == ReviewerVerdict.CHANGES_REQUESTED and approved == assigned_head:
            approved = None
    else:
        assert result.head_sha is not None
        head = result.head_sha.lower()
        if isinstance(result, RebaseResult):
            carries_approval = (
                approved is not None and approved == assigned_head and not result.conflict_files
            )
            approved = head if carries_approval else None
        elif approved != head:
            approved = None
    return DeliveryBinding(url, approved)


def _delivery_binding(connection: Connection, workflow: Row) -> DeliveryBinding:
    binding = DeliveryBinding(workflow["pr_url"], workflow["approved_sha"])
    if binding.pr_url is not None:
        return binding
    # A live run can span a schema upgrade. Replay typed evidence in completion
    # order and fail closed if historical results identify different PRs.
    rows = connection.execute(
        "SELECT task.role, task.state, task.pr_head_sha, task.result_json FROM task "
        "LEFT JOIN event ON event.kind IN ('task_completed', 'task_failed') "
        "AND json_extract(event.payload_json, '$.task_id') = task.id "
        "WHERE task.workflow_id = ? AND task.result_json IS NOT NULL "
        "ORDER BY event.id, task.rowid",
        (workflow["id"],),
    )
    for row in rows:
        binding = _binding_after_result(
            binding,
            row["role"],
            _json_object(row["result_json"]) or {},
            row["state"],
            row["pr_head_sha"],
        )
    return binding


def _recorded_merge(connection: Connection, workflow_id: str, pr_url: str | None) -> str | None:
    key = _pr_key(pr_url) if pr_url else None
    readings = connection.execute(
        "SELECT pr_url, merged_sha FROM gate_reading WHERE workflow_id = ?"
        " AND pr_state = 'merged' AND merged_sha IS NOT NULL AND error_code IS NULL"
        " ORDER BY id DESC",
        (workflow_id,),
    )
    return next(
        (
            str(row["merged_sha"])
            for row in readings
            if key is None or _pr_key(row["pr_url"]) == key
        ),
        None,
    )


def _pending_closeout_findings(
    connection: Connection, workflow_id: str
) -> tuple[list[dict[str, Any]], str | None]:
    """Pending findings and latest PR URL from typed task results."""
    pending: dict[str, dict[str, Any]] = {}
    history: dict[str, dict[str, Any]] = {}
    contradictions: dict[str, list[dict[str, str]]] = {}
    pr_url = None
    for row in task_history(connection, workflow_id):
        result = read_result(row)
        if isinstance(result, ReviewerResult):
            if result.pr_url:
                pr_url = result.pr_url
            for finding in result.nonblocking_findings:
                entry = history.setdefault(
                    finding.id,
                    {
                        "id": finding.id,
                        "summary": finding.text,
                        "provenance": [],
                        "contradictions": contradictions.setdefault(finding.id, []),
                    },
                )
                entry["provenance"].append({"task_id": row["id"], "summary": finding.text})
                pending[finding.id] = entry
            nonblocking_ids = {finding.id for finding in result.nonblocking_findings}
            flagged: set[str] = set()
            for finding in result.blocking_findings:
                if finding.id in nonblocking_ids:
                    entry = history[finding.id]
                    entry["provenance"].append({"task_id": row["id"], "summary": finding.text})
                    if finding.id not in flagged:
                        entry["contradictions"].append(
                            {"task_id": row["id"], "kind": "blocking_and_nonblocking"}
                        )
                        flagged.add(finding.id)
        elif isinstance(result, ImplementerResult):
            if result.pr_url:
                pr_url = result.pr_url
            disputed = set(result.disputed_finding_ids or [])
            for finding_id in set(result.resolved_finding_ids or []):
                if finding_id in disputed:
                    contradictions.setdefault(finding_id, []).append(
                        {"task_id": row["id"], "kind": "resolved_and_disputed"}
                    )
                    if finding_id in history:
                        pending[finding_id] = history[finding_id]
                else:
                    pending.pop(finding_id, None)
        elif isinstance(result, RebaseResult) and result.pr_url:
            pr_url = result.pr_url
    return list(pending.values()), pr_url


def closeout_pending_findings(connection: Connection, workflow_id: str) -> list[dict[str, Any]]:
    """The pending-findings snapshot sent with a retrospective request."""
    return _pending_closeout_findings(connection, workflow_id)[0]


def _closeout_context(
    store: HubStore, connection: Connection, workflow_id: str, instructions: str
) -> dict[str, Any]:
    """Capture typed obligations and effective repository settings at assignment."""
    from agent_hub_common import load_config_layers

    config = load_config_layers(state_dir=store._state_dir(), git_common_dir=store.git_common_dir)
    pending_findings, pr_url = _pending_closeout_findings(connection, workflow_id)
    workflow = connection.execute("SELECT * FROM workflow WHERE id = ?", (workflow_id,)).fetchone()
    binding = _delivery_binding(connection, workflow)
    return CloseoutContext.model_validate(
        {
            "pending_findings": pending_findings,
            "steps": [{"index": i, "text": step} for i, step in enumerate(config.closeout_steps)],
            "nits_issue": config.nits_issue,
            "followup_label": config.followup_label,
            "pr_url": binding.pr_url or pr_url,
            "original_instructions": instructions,
        }
    ).model_dump(mode="json")


# Free-text sources are truncated and capped so a payload cannot flood the
# rejection (#594). Pending finding IDs are identifiers the worker must act on:
# _closeout_list always renders them whole, in every clause.
_CLOSEOUT_SOURCE_CHARS = 40
_CLOSEOUT_FREE_ITEMS = 8


def _closeout_source_text(value: str) -> str:
    if len(value) <= _CLOSEOUT_SOURCE_CHARS:
        return value
    return value[:_CLOSEOUT_SOURCE_CHARS] + "..."


def _closeout_list(values: Sequence[str], pending: set[str]) -> str:
    unique = sorted(dict.fromkeys(values))
    parts = [repr(value) for value in unique if value in pending]
    free = [value for value in unique if value not in pending]
    parts.extend(repr(_closeout_source_text(value)) for value in free[:_CLOSEOUT_FREE_ITEMS])
    if len(free) > _CLOSEOUT_FREE_ITEMS:
        parts.append(f"+{len(free) - _CLOSEOUT_FREE_ITEMS} more")
    return ", ".join(parts)


def _closeout_accepted(pending: set[str]) -> str:
    if not pending:
        return "implementer, orchestrator, or none pending"
    ids = _closeout_list(sorted(pending), pending)
    return f"implementer, orchestrator, or pending finding IDs {ids}"


def _validate_closeout(result: CloseoutResult, context: dict[str, Any] | None) -> None:
    if context is None:
        raise ValueError(
            "closeout task has no stored context; report this internal error to Alice with the "
            "task ID"
        )
    pending = {item["id"] for item in context["pending_findings"]}
    sources = [
        item.source for item in result.items if item.source not in ("implementer", "orchestrator")
    ]
    counts: dict[str, int] = {}
    for source in sources:
        counts[source] = counts.get(source, 0) + 1
    problems = []
    unknown = [source for source in sources if source not in pending]
    duplicated = [source for source, count in counts.items() if count > 1]
    missing = sorted(pending - set(sources))
    if unknown:
        problems.append(f"unknown source {_closeout_list(unknown, pending)}")
    if duplicated:
        problems.append(f"duplicate source {_closeout_list(duplicated, pending)}")
    if missing:
        problems.append(f"missing pending ID {_closeout_list(missing, pending)}")
    if problems:
        raise ValueError(
            "closeout items rejected: "
            + "; ".join(problems)
            + f'; accepted: {_closeout_accepted(pending)}; see get_role_guide("closeout")'
        )
    if any(item.action == "nit" for item in result.items) and context["nits_issue"] is None:
        raise ValueError(
            'nit requires a configured nits_issue; use action="issue" with the filed issue URL or '
            'action="none" with a reason, following get_role_guide("closeout")'
        )
    indices = [step.index for step in result.steps]
    expected = {step["index"] for step in context["steps"]}
    supplied = set(indices)
    if len(indices) != len(supplied) or supplied != expected:
        raise ValueError(
            "closeout steps must cover each step index exactly once; "
            f"{len(expected - supplied)} missing, {len(supplied - expected)} unexpected, "
            f"{len(indices) - len(supplied)} duplicate entries. "
            "Remove duplicate indices and use the assigned list from "
            'await_assignment(include_instructions=true); see get_role_guide("closeout")'
        )


@dataclass(slots=True)
class HubStore:
    """SQLite-backed hub state, plus the waits that hold a worker's request."""

    path: Path
    known_credentials: tuple[str, ...] = field(default=(), repr=False, kw_only=True)
    signals: Signals = field(default_factory=Signals)
    clock: Callable[[], datetime] = utcnow
    default_event_lease_s: float = DEFAULT_EVENT_LEASE_S
    # Hub calls and holds per agent, in memory only (#144).
    activity: ActivityTracker = field(default_factory=ActivityTracker)
    monotonic_clock: Callable[[], float] = monotonic
    # Durable state directory for runs/ and hub.json (mvp-spec §11, r1-8).
    # Defaults to the database's parent, which is the state directory for
    # every layout except the `hub` entry point with a custom HUB_DB_PATH.
    state_dir: Path | None = None
    # Branch naming context (M2 Step 7c, #315): the hub's name for
    # `robomate/<hub>/<agent>/<label>`, and the git common directory whose
    # refs decide whether a label is already taken. None for hubs without a
    # repository context (test hubs, the `hub` entry point): no branch is
    # named there; the first implementer assignment with a hub name records it
    # and reuses it afterwards, with no ref check when the common dir is None.
    hub_name: str | None = None
    git_common_dir: Path | None = None
    detect_host_pauses: bool = True
    # Role guides the hub serves (#814): the manifest records their directory,
    # how it was chosen and a digest of each served guide. None means this
    # store has no guide context (bare test hubs).
    guides_dir: Path | None = None
    guides_source: str = UNKNOWN
    issue_url_base: str | None = field(default=None, kw_only=True)
    _sweep_sample: tuple[datetime, float] | None = field(default=None, init=False)
    _sweep_lost_after_s: float | None = field(default=None, init=False)
    _resume_grace_until: float = field(default=0.0, init=False)
    # Cached workflow attribution for call accounting (#23), invalidated on
    # every workflow status or row change that can move the live/newest run.
    _attributed_workflow_id: str | None | object = field(
        default=_UNSET_WORKFLOW_ID, init=False, repr=False
    )

    # In-memory recovery pacing, scoped to the worker instance and task (#434).
    _redeliveries: dict[tuple[str, str], tuple[str, int, str]] = field(
        default_factory=dict, init=False
    )
    _failed_task_calls: dict[tuple[str, str], deque[datetime]] = field(
        default_factory=dict, init=False
    )

    closeout_export_errors: dict[str, str] = field(default_factory=dict, init=False)

    def retry_closeout_exports(self) -> None:
        from .closeout_export import export_run

        with database(self.path) as connection:
            runs = connection.execute(
                f"SELECT run_id FROM workflow WHERE status IN ({_TERMINAL_STATUS_SQL})"
                " AND exported_at IS NULL"
            ).fetchall()
        for run in runs:
            export_run(self, str(run["run_id"]))

    def _now(self) -> datetime:
        return self.clock()

    def _now_iso(self) -> str:
        return to_iso(self._now())

    def _state_dir(self) -> Path:
        return self.state_dir if self.state_dir is not None else self.path.parent

    def request_closeout_reports(
        self, run_id: str, author: str, session: str, timeout_s: float | None = None
    ) -> dict[str, Any]:
        from .closeout import request

        self._detect_pause(self._now(), self.monotonic_clock())
        return request(self, run_id, author, session, timeout_s)

    def submit_closeout_report(
        self, run_id: str, author: str, session: str, kind: str, report: Any
    ) -> dict[str, Any]:
        from .closeout import submit

        self._detect_pause(self._now(), self.monotonic_clock())
        return submit(self, run_id, author, session, kind, report)

    def get_closeout_reports(self, run_id: str) -> dict[str, Any]:
        from .closeout import read

        self._detect_pause(self._now(), self.monotonic_clock())
        return read(self, run_id)

    # -- workflow -----------------------------------------------------------

    def _live_row(self, connection: Connection) -> Row | None:
        """The single live workflow, if any (M2 Step 3, #240)."""

        # Durable insertion order (#209): wall-clock `created` can step
        # backwards on WSL2, so run order is `rowid`, never a timestamp.
        row: Row | None = connection.execute(
            f"SELECT * FROM workflow WHERE status IN ({_live_placeholders()})"
            " ORDER BY rowid LIMIT 1",
            tuple(status.value for status in LIVE_STATUSES),
        ).fetchone()
        return row

    def _queued_rows(self, connection: Connection) -> list[Row]:
        # Durable insertion order (#209): see _live_row.
        return list(
            connection.execute(
                "SELECT * FROM workflow WHERE status = ? ORDER BY rowid",
                (WorkflowStatus.QUEUED.value,),
            ).fetchall()
        )

    def _most_recent_row(self, connection: Connection) -> Row | None:
        # Durable insertion order (#209): see _live_row.
        row: Row | None = connection.execute(
            "SELECT * FROM workflow ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        return row

    def _most_recent_terminal_row(self, connection: Connection) -> Row | None:
        # Durable insertion order (#209): see _live_row.
        row: Row | None = connection.execute(
            f"SELECT * FROM workflow WHERE status IN ({_TERMINAL_STATUS_SQL})"
            " ORDER BY rowid DESC LIMIT 1",
        ).fetchone()
        return row

    def attributed_workflow_id(self) -> str | None:
        """The live workflow, else the most recent one, for call attribution.

        Cached in memory for the request path (#23); every transition that can
        move the live or newest run invalidates it so the next call resolves
        fresh.
        """

        cached = self._attributed_workflow_id
        if cached is not _UNSET_WORKFLOW_ID:
            return cast(str | None, cached)
        with database(self.path) as connection:
            # Sequential workflows (M2 Step 3): attribute to the live run,
            # else the most recent one; calls before any run have none.
            # Durable insertion order (#209): `created` can step backwards.
            row = connection.execute(
                "SELECT id FROM workflow"
                f" ORDER BY CASE WHEN status IN ({_LIVE_STATUS_SQL}) THEN 0 ELSE 1 END,"
                f" CASE WHEN status IN ({_LIVE_STATUS_SQL}) THEN rowid ELSE -rowid END"
                " LIMIT 1"
            ).fetchone()
        value = None if row is None else str(row["id"])
        self._attributed_workflow_id = value
        return value

    def _invalidate_attributed_workflow_id(self) -> None:
        self._attributed_workflow_id = _UNSET_WORKFLOW_ID

    def _unique_run_id(self, connection: Connection, now: datetime) -> str:
        """A `<YYYYMMDD>_<8 hex>` run ID not used by any workflow on this hub."""

        for _ in range(100):
            candidate = _new_run_id(now)
            if (
                connection.execute(
                    "SELECT 1 FROM workflow WHERE run_id = ?", (candidate,)
                ).fetchone()
                is None
            ):
                return candidate
        # Practically unreachable; the date plus 32 bits makes a collision
        # vanishingly unlikely, but a bounded loop must not spin forever.
        raise ConflictError("could not allocate a unique run_id; retry start_workflow")

    def _store_statement(
        self, connection: Connection, text: str, source: str, now_iso: str
    ) -> tuple[str, bytes]:
        """Store a statement of work verbatim and return its SHA-256 and bytes."""

        data = text.encode("utf-8")
        if len(data) > MAX_STATEMENT_BYTES:
            raise PayloadTooLargeError(
                f"statement is {len(data)} bytes; maximum is {MAX_STATEMENT_BYTES} bytes "
                "so it fits in one 16 KiB message part with its envelope. Shorten the "
                "statement, or put the detail in an issue and submit that instead."
            )
        sha256 = _statement_sha256(data)
        connection.execute(
            "INSERT OR IGNORE INTO statement (sha256, bytes, size, source, created)"
            " VALUES (?, ?, ?, ?, ?)",
            (sha256, data, len(data), source, now_iso),
        )
        return sha256, data

    def get_statement(self, sha256: str) -> dict[str, Any]:
        """Return a stored statement of work verbatim by its SHA-256 (M2 Step 4, #241).

        Bytes are stored verbatim (CRLF and trailing newline preserved) and
        returned unchanged as text. Unknown SHA raises `NotFoundError`
        (mapped to -32001 on `/rpc`).
        """

        canonical = sha256.strip().lower()
        if len(canonical) != 64 or any(ch not in "0123456789abcdef" for ch in canonical):
            raise ValueError(
                "sha256 must be a 64-character hex digest; copy statement_sha256 from the "
                "assignment or work_submitted event"
            )
        with database(self.path) as connection:
            row = connection.execute(
                "SELECT sha256, bytes, size, source, created FROM statement WHERE sha256 = ?",
                (canonical,),
            ).fetchone()
            if row is None:
                raise NotFoundError(
                    f"unknown statement: {canonical}; use statement_sha256 from the assignment or "
                    "work_submitted event for this hub"
                )
            raw = bytes(row["bytes"])
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(
                    "stored statement is not valid UTF-8; report this internal error to the "
                    "operator with the statement SHA"
                ) from exc
            return {
                "sha256": str(row["sha256"]),
                "statement": text,
                "size": int(row["size"]),
                "source": str(row["source"]),
                "created": str(row["created"]),
            }

    def get_workflow(self, workflow_id: str) -> dict[str, Any]:
        """Return one workflow row by id (run identity for submit, #291).

        `submit_statement` just created the row in the same process, with
        `work_submitted` in the same transaction, so a missing row is an
        internal error, not an empty-string fallback.
        """

        with database(self.path) as connection:
            row = connection.execute(
                "SELECT id, run_id, statement_sha256, status FROM workflow WHERE id = ?",
                (workflow_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"unknown workflow: {workflow_id}")
            return {
                "id": str(row["id"]),
                "run_id": str(row["run_id"]),
                "statement_sha256": (
                    None if row["statement_sha256"] is None else str(row["statement_sha256"])
                ),
                "status": str(row["status"]),
            }

    def _clear_stale_releases(self, connection: Connection) -> None:
        """Make a newly live run take returning workers (r1-1).

        A new live run marks previously released workers `lost` (unavailable)
        without a loss event or task failure. Free the old instance slot so it
        cannot serve the new run; a fresh check-in makes the worker idle (#279).
        """

        connection.execute(
            "UPDATE agent SET status = ?, worker_instance_id = ''"
            " WHERE status = ? AND standing_role != 'orchestrator'",
            (AgentStatus.LOST.value, AgentStatus.RELEASED.value),
        )

        from .closeout import remember

        remember(self, connection)

    def start_workflow(
        self,
        statement: str | None = None,
        policy: Mapping[str, Any] | None = None,
        *,
        source: str = "chat",
        force_queued: bool = False,
        emit_work_submitted: bool = False,
    ) -> str:
        """Start the oldest queued run, or create one from chat (mvp-spec §7.1).

        With no `statement`, the oldest `queued` workflow becomes `active`. With
        a `statement`, a new workflow is created: `active` when no run is live
        and nothing is queued, otherwise `queued` behind the live run. Only one
        live (`active`, `paused`, `escalated`) run and one `queued` run may
        exist; a further `start_workflow` while both exist is refused.

        `force_queued` (for `hub.submit`, M2 Step 4) queues even when idle:
        the orchestrator starts it with a later `start_workflow()` call.
        `emit_work_submitted` appends `work_submitted` in the same transaction
        (r1-5), so a queued run never lands without its event.
        """

        self._invalidate_attributed_workflow_id()
        requested_policy = _validated_workflow_policy(policy)
        encoded_policy = json.dumps(requested_policy, sort_keys=True)
        now = self._now()
        now_iso = to_iso(now)
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            live = self._live_row(connection)
            queued = self._queued_rows(connection)
            if statement is None:
                if live is not None:
                    raise ConflictError(
                        f"workflow {live['run_id']} is {live['status']}; "
                        "wait for it to finish before starting the queued run, "
                        "or call start_workflow(statement) to queue behind it"
                    )
                if not queued:
                    raise ConflictError(
                        "no queued workflow to start; call start_workflow(statement, policy) "
                        "with a statement of work to create one"
                    )
                oldest = queued[0]
                connection.execute(
                    "UPDATE workflow SET status = ?, activated_at = ? WHERE id = ?",
                    (WorkflowStatus.ACTIVE.value, now_iso, oldest["id"]),
                )
                self._clear_stale_releases(connection)
                workflow_id = str(oldest["id"])
                row = connection.execute(
                    "SELECT * FROM workflow WHERE id = ?", (workflow_id,)
                ).fetchone()
                assert row is not None
            else:
                if not statement.strip():
                    raise ValueError(
                        "statement must not be empty; supply a non-empty statement of work or "
                        "call start_workflow() with no statement to start a queued run"
                    )
                statement_sha256, _ = self._store_statement(connection, statement, source, now_iso)
                goal = statement
                if live is not None:
                    if queued:
                        raise ConflictError(
                            f"workflow {live['run_id']} is {live['status']} and workflow "
                            f"{queued[0]['run_id']} is already queued; only one queued run "
                            "is kept (use get_state to see the queue)"
                        )
                    status = WorkflowStatus.QUEUED.value
                else:
                    if queued:
                        raise ConflictError(
                            f"workflow {queued[0]['run_id']} is queued; call start_workflow() "
                            "with no statement to start it before queueing another run"
                        )
                    status = (
                        WorkflowStatus.QUEUED.value if force_queued else WorkflowStatus.ACTIVE.value
                    )
                workflow_id = uuid4().hex
                run_id = self._unique_run_id(connection, now)
                connection.execute(
                    "INSERT INTO workflow (id, run_id, goal, status, policy_json,"
                    " statement_sha256, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        workflow_id,
                        run_id,
                        goal,
                        status,
                        encoded_policy,
                        statement_sha256,
                        now_iso,
                    ),
                )
                if status == WorkflowStatus.ACTIVE.value:
                    self._clear_stale_releases(connection)
                if emit_work_submitted:
                    if statement is None:
                        raise ValueError("emit_work_submitted needs a statement")
                    self._add_event(
                        connection,
                        EventKind.WORK_SUBMITTED,
                        {
                            "workflow_id": workflow_id,
                            "run_id": run_id,
                            "statement_sha256": statement_sha256,
                            "source": source,
                        },
                        workflow_id,
                    )
                row = connection.execute(
                    "SELECT * FROM workflow WHERE id = ?", (workflow_id,)
                ).fetchone()
                assert row is not None
        self._write_manifest(row)
        if emit_work_submitted:
            self.signals.notify(EVENT_KEY)
        else:
            self.signals.notify(TIMELINE_KEY)
        return workflow_id

    def _require_workflow(self, connection: Connection, operation: str) -> str:
        row = self._live_row(connection)
        if row is None:
            raise ConflictError(
                "workflow is not initialized; call start_workflow(statement, policy) "
                f"before {operation}"
            )
        return str(row["id"])

    def _require_live_or_recent(self, connection: Connection) -> Row | None:
        """The live workflow, else the most recent one, for read-only views."""

        live = self._live_row(connection)
        if live is not None:
            return live
        return self._most_recent_row(connection)

    def _workflow_pr_summary(
        self, connection: Connection, workflow_id: str
    ) -> dict[str, Any | None]:
        """PR/MR facts from typed task results and forge-backed gate evidence."""

        workflow = connection.execute(
            "SELECT * FROM workflow WHERE id = ?", (workflow_id,)
        ).fetchone()
        pr_url: str | None = workflow["pr_url"]
        approved_sha: str | None = workflow["approved_sha"]
        if workflow["delivery_verified_at"] is not None:
            return {
                "pr_url": pr_url,
                "approved_sha": approved_sha,
                "merged_sha": workflow["delivery_merged_sha"],
            }
        # Durable insertion order (#209): wall-clock `created` can step backwards.
        if pr_url is None:
            for row in connection.execute(
                "SELECT result_json FROM task WHERE workflow_id = ?"
                " AND result_json IS NOT NULL ORDER BY rowid",
                (workflow_id,),
            ):
                result = _json_object(row["result_json"]) or {}
                if isinstance(result.get("pr_url"), str) and result["pr_url"]:
                    pr_url = result["pr_url"]
                if result.get("verdict") == "approved" and isinstance(
                    result.get("reviewed_head_sha"), str
                ):
                    approved_sha = result["reviewed_head_sha"]
        # Bind evidence to this run AND its reported PR, never another PR's
        # reading or a task's head SHA. Errors/open readings do not erase a
        # successful post-merge observation (#281).
        return {
            "pr_url": pr_url,
            "approved_sha": approved_sha,
            "merged_sha": _recorded_merge(connection, workflow_id, pr_url) if pr_url else None,
        }

    def _previous_run_summary(
        self, connection: Connection, exclude_id: str | None = None
    ) -> dict[str, Any] | None:
        """The previous run's summary (run ID, PR/MR, merged SHA), nothing else."""

        row = connection.execute(
            f"SELECT * FROM workflow WHERE status IN ({_TERMINAL_STATUS_SQL})"
            " AND id != ? ORDER BY rowid DESC LIMIT 1",
            (exclude_id or "",),
        ).fetchone()
        if row is None:
            return None
        summary: dict[str, Any] = {
            "run_id": str(row["run_id"]),
            "workflow_id": str(row["id"]),
            "status": str(row["status"]),
            "goal": str(row["goal"]),
        }
        summary.update(self._workflow_pr_summary(connection, str(row["id"])))
        return summary

    def _latest_abandoned_run(self, connection: Connection) -> dict[str, Any] | None:
        row = connection.execute(
            "SELECT id, run_id, status, policy_json FROM workflow WHERE status = 'abandoned'"
            " ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        policy = _json_object(row["policy_json"]) or {}
        return {
            "workflow_id": row["id"],
            "run_id": row["run_id"],
            "status": row["status"],
            "on_done": policy.get("on_done", "release"),
        }

    def _queued_summaries(self, connection: Connection) -> list[dict[str, Any]]:
        """Queued workflows, oldest first, for `get_state` and `status`."""

        return [
            {
                "workflow_id": str(row["id"]),
                "run_id": str(row["run_id"]),
                "goal": str(row["goal"]),
                "statement_sha256": row["statement_sha256"],
                "created": str(row["created"]),
            }
            for row in self._queued_rows(connection)
        ]

    def _write_manifest(
        self, workflow_row: Row, *, terminal_evidence: Mapping[str, Any] | None = None
    ) -> Path:
        """Write `runs/<run_id>/manifest.json` atomically for a workflow row.

        The manifest is written at start (active or queued) and rewritten at
        `done`: robomate version and git revision, hub identity, statement
        SHA-256 and source, policy, agent profiles that held a task, and at the
        end the status, PR/MR URL and approved/merged SHAs. A hub restart
        between start and done leaves valid JSON because the write is atomic.
        """

        workflow_id = str(workflow_row["id"])
        run_id = str(workflow_row["run_id"])
        state_dir = self._state_dir()
        runs_dir = state_dir / "runs" / run_id
        runs_dir.mkdir(mode=agent_dir_mode(), parents=True, exist_ok=True)
        with database(self.path) as connection:
            policy = _json_object(str(workflow_row["policy_json"])) or {}
            statement_sha256 = workflow_row["statement_sha256"]
            statement_source: str | None = None
            statement_size: int | None = None
            if statement_sha256 is not None:
                prow = connection.execute(
                    "SELECT source, size FROM statement WHERE sha256 = ?",
                    (str(statement_sha256),),
                ).fetchone()
                if prow is not None:
                    statement_source = str(prow["source"])
                    statement_size = int(prow["size"])
            pr_summary = self._workflow_pr_summary(connection, workflow_id)
            # Profiles of every agent that held a task in this run.
            agents: list[dict[str, Any]] = []
            bridges: dict[str, dict[str, Any]] = {}
            assignees = [
                str(r["assignee"])
                for r in connection.execute(
                    "SELECT DISTINCT assignee FROM task WHERE workflow_id = ?"
                    " AND assignee IS NOT NULL",
                    (workflow_id,),
                ).fetchall()
            ]
            for name in sorted(assignees):
                arow = connection.execute("SELECT * FROM agent WHERE name = ?", (name,)).fetchone()
                if arow is None:
                    agents.append({"name": name})
                    continue
                agent = _agent(arow)
                agents.append(
                    {
                        "name": agent.name,
                        "standing_role": agent.standing_role.value,
                        "harness": agent.harness,
                        "harness_version": agent.harness_version,
                        "provider": agent.provider,
                        "model": agent.model,
                        "model_source": agent.model_source.value,
                        "declared_model": agent.declared_model,
                        "effort": agent.effort,
                        "effort_source": agent.effort_source.value,
                        "capabilities": list(agent.capabilities),
                        "workspace_id": agent.workspace_id,
                        "workspace_kind": agent.workspace_kind,
                        "workspace_path": agent.workspace_path,
                        "join_route": agent.join_route,
                        "start_from": agent.start_from,
                        "bridge": agent.bridge_source,
                    }
                )
                if agent.bridge_source is not None:
                    bridges[agent.name] = agent.bridge_source
            join_grants = [
                {
                    "id": str(grow["id"]),
                    "token_kind": str(grow["token_kind"]),
                    "agent_name": str(grow["agent_name"]),
                    "standing_role": str(grow["standing_role"]),
                    "adopt_workspace": bool(grow["adopt_workspace"]),
                    "start_from": grow["start_from"],
                    "allow_takeover": bool(grow["allow_takeover"]),
                    "created_at": str(grow["created_at"]),
                    "expires_at": str(grow["expires_at"]),
                    "redeemed_at": grow["redeemed_at"],
                    "revoked_at": grow["revoked_at"],
                }
                for grow in connection.execute(
                    "SELECT id, token_kind, agent_name, standing_role, adopt_workspace,"
                    " start_from, allow_takeover, created_at, expires_at, redeemed_at,"
                    " revoked_at FROM join_grant WHERE workflow_id = ? ORDER BY created_at, id",
                    (workflow_id,),
                ).fetchall()
            ]
        # The orchestrator holds no task, so `agents` omits her; at the end of
        # the run her bridge is the one that fetched the guide text she acted
        # on (#814). Do not attribute a queued run's manifest to the previous
        # run's orchestrator row before this run has ended.
        if str(workflow_row["status"]) in (
            WorkflowStatus.DONE.value,
            WorkflowStatus.ABANDONED.value,
        ):
            orchestrator = self.joined_orchestrator()
            if orchestrator is not None and orchestrator.bridge_source is not None:
                bridges.setdefault(orchestrator.name, orchestrator.bridge_source)
        hub_info = _read_hub_json_for_manifest(state_dir)
        revision, source_path, dirty = _robomate_source()
        robomate_manifest: dict[str, Any] = {
            "version": _robomate_version(),
            "revision": revision,
            "path": source_path,
            "dirty": dirty,
            "guides": None,
        }
        if self.guides_dir is not None:
            robomate_manifest["guides"] = {
                "path": str(self.guides_dir),
                "source": self.guides_source,
                "digests": guide_digests(self.guides_dir, hub_info),
            }
        # The start write is the served snapshot (#814); the done rewrite keeps
        # it rather than recording a guides checkout read after the run.
        previous_robomate = (_previous_manifest(runs_dir) or {}).get("robomate")
        if isinstance(previous_robomate, dict) and isinstance(
            previous_robomate.get("revision"), str
        ):
            robomate_manifest = {**robomate_manifest, **previous_robomate}
            revision = str(robomate_manifest["revision"])
        manifest = {
            "run_id": run_id,
            "workflow_id": workflow_id,
            "goal": str(workflow_row["goal"]),
            "status": str(workflow_row["status"]),
            "created": str(workflow_row["created"]),
            "completed": None
            if str(workflow_row["status"]) != WorkflowStatus.DONE.value
            else to_iso(self._now()),
            "statement_sha256": statement_sha256,
            "statement_source": statement_source,
            "statement_size": statement_size,
            "policy": policy,
            "deliver": policy.get("deliver", "merge"),
            "hub": {
                "hub_id": hub_info.get("hub_id"),
                "name": hub_info.get("name"),
                "checkout": hub_info.get("checkout") or hub_info.get("repo_root"),
                "origin": hub_info.get("origin"),
                "forge": hub_info.get("forge"),
                "default_branch": hub_info.get("default_branch"),
                "url": hub_info.get("url"),
            },
            "robomate_version": str(robomate_manifest.get("version") or _robomate_version()),
            "git_revision": revision,
            # #814: make the hub code the manifest describes checkable without
            # the operator's machine: where the revision was read, whether that
            # tree had tracked changes, and which guides were served with which
            # digests. Top-level `git_revision`/`robomate_version` stay for
            # existing readers.
            "robomate": robomate_manifest,
            "agents": agents,
            "bridges": bridges,
            "join_grants": join_grants,
            "pr_url": pr_summary["pr_url"],
            "approved_sha": pr_summary["approved_sha"],
            "merged_sha": pr_summary["merged_sha"],
        }
        if terminal_evidence is not None:
            manifest.update(terminal_evidence)
        # Atomic: write beside the target, then replace, so a crash never
        # leaves a half-written manifest behind.
        descriptor, temporary = tempfile.mkstemp(prefix=".manifest-", dir=runs_dir, text=True)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(manifest, stream, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, runs_dir / "manifest.json")
        except BaseException:
            with suppress(OSError):
                os.unlink(temporary)
            raise
        return runs_dir / "manifest.json"

    def get_state(self, full: bool = False) -> dict[str, Any]:
        """Return state without task instructions or transcripts.

        By default a terminal (`completed`/`failed`/`canceled`) task is
        compact: identity fields plus the outcome fields of its stored
        result. `full=True` returns every task summary verbatim, for
        restart/reconciliation reads that need a completed task's stored
        result. Open tasks are never trimmed (#22 Step 5 / #1059).
        """
        now = self._now()
        with database(self.path) as connection:
            # SELECT alone does not start a transaction in sqlite3's legacy mode.
            connection.execute("BEGIN")
            live = self._live_row(connection)
            queue = self._queued_summaries(connection)
            workflow: dict[str, Any] | None
            tasks: list[dict[str, Any]]
            previous_run: dict[str, Any] | None
            if live is not None:
                live_dict = dict(live)
                live_dict["policy"] = json.loads(live_dict.pop("policy_json"))
                workflow = live_dict
                tasks = []
                for row in connection.execute(
                    "SELECT task.*, workflow.run_id, workflow.statement_sha256, workflow.branch"
                    " FROM task JOIN workflow ON task.workflow_id = workflow.id"
                    # Durable insertion order (#209): `created` can step backwards.
                    " WHERE task.workflow_id = ? ORDER BY task.rowid",
                    (str(live["id"]),),
                ).fetchall():
                    summary = asdict(_task(row))
                    summary.pop("instructions")
                    # Transient redelivery marker (#326): never persisted.
                    summary.pop("already_held", None)
                    if not full:
                        summary = _compact_task_summary(summary)
                    tasks.append(summary)
                previous_run = self._previous_run_summary(connection)
            elif queue:
                # Queued runs wait behind no live run: no active workflow, but
                # the queue and the previous summary say what is next.
                workflow = None
                tasks = []
                previous_run = self._previous_run_summary(connection)
            else:
                # No live and nothing queued: show the most recent terminal run as
                # the workflow, so a completed run still reports its status;
                # the previous summary is the one before it.
                recent = self._most_recent_terminal_row(connection)
                if recent is None:
                    workflow = None
                    tasks = []
                    previous_run = None
                else:
                    recent_dict = dict(recent)
                    recent_dict.pop("abandonment_reason")
                    recent_dict["policy"] = json.loads(recent_dict.pop("policy_json"))
                    workflow = recent_dict
                    tasks = []
                    for row in connection.execute(
                        "SELECT task.*, workflow.run_id, workflow.statement_sha256, workflow.branch"
                        " FROM task JOIN workflow ON task.workflow_id = workflow.id"
                        # Durable insertion order (#209): `created` can step backwards.
                        " WHERE task.workflow_id = ? ORDER BY task.rowid",
                        (str(recent["id"]),),
                    ).fetchall():
                        summary = asdict(_task(row))
                        summary.pop("instructions")
                        # Transient redelivery marker (#326): never persisted.
                        summary.pop("already_held", None)
                        if not full:
                            summary = _compact_task_summary(summary)
                        tasks.append(summary)
                    previous_run = self._previous_run_summary(
                        connection, exclude_id=str(recent["id"])
                    )
            agents = []
            # Keep registration diagnostics visible after Alice acknowledges
            # the event, and across hub restarts. Use only the current bridge's
            # check-in so a replacement can't inherit the previous warning.
            agents_with_compatibility = connection.execute(
                "SELECT agent.*, (SELECT json_extract(payload_json, '$.bridge_compatibility')"
                " FROM event WHERE kind = ?"
                " AND json_extract(payload_json, '$.agent') = agent.name"
                " AND json_extract(payload_json, '$.worker_instance_id') = agent.worker_instance_id"
                " ORDER BY id DESC LIMIT 1) AS bridge_compatibility"
                " FROM agent ORDER BY name",
                (EventKind.AGENT_CHECKED_IN.value,),
            )
            for row in agents_with_compatibility:
                agent = _agent(row)
                summary = asdict(agent)
                summary.pop("reattached_task", None)
                # The manifest carries each bridge's source (#814); status keeps
                # the compatibility warning (including a revision mismatch).
                summary.pop("bridge_source", None)
                if row["bridge_compatibility"] is not None:
                    summary["bridge_compatibility"] = json.loads(row["bridge_compatibility"])
                summary["model_mismatch"] = _model_mismatch(
                    agent.model_source, agent.model, agent.declared_model
                )
                summary.update(self._worker_diagnostics(agent, now))
                summary["heartbeat_age_s"] = _age_seconds(summary["last_heartbeat"], now)
                summary["progress_age_s"] = _age_seconds(summary["last_progress_at"], now)
                agents.append(summary)
            queued_count = self._pending_events(connection)
            unacked_rows = connection.execute(
                "SELECT event.*, workflow.run_id"
                + _EVENT_WORKFLOW_JOIN
                + f" WHERE event.state = 'delivered' AND {_ACTIONABLE_EVENT} ORDER BY event.id"
            ).fetchall()
            unacked_delivered = [asdict(_event(r)) for r in unacked_rows]
            latest_abandoned_run = self._latest_abandoned_run(connection)
        result: dict[str, Any] = {
            "workflow": workflow,
            "agents": agents,
            "tasks": tasks,
            "queued_events": queued_count,
            "unacked_delivered": unacked_delivered,
            "queue": queue,
            "previous_run": previous_run,
            "latest_abandoned_run": latest_abandoned_run,
        }
        # The run identity is what operators, file names and evidence use; the
        # workflow ID stays what tasks and events reference.
        if workflow is not None:
            result["run_id"] = workflow.get("run_id")
        return result

    def read_run_report(self, run_id: str | None = None) -> str:
        from .run_report import render, snapshot, validate_run_id

        with database(self.path) as connection:
            connection.execute("BEGIN")
            if run_id is None:
                workflow = self._live_row(connection) or self._most_recent_terminal_row(connection)
                if workflow is None:
                    raise NotFoundError("no current or completed run")
            else:
                workflow = connection.execute(
                    "SELECT * FROM workflow WHERE run_id = ?", (validate_run_id(run_id),)
                ).fetchone()
                if workflow is None:
                    raise NotFoundError(f"unknown run {run_id}")
            report = snapshot(self, connection, workflow)
        return render(report)

    def timeline_page(
        self,
        *,
        run_id: str | None = None,
        cursor: str | None = None,
        after_watermarks: dict[str, int] | None = None,
        tail: int | None = None,
        limit: int | None = None,
        notes: bool = False,
    ) -> dict[str, Any]:
        """Read one bounded, read-only timeline page inside a stable snapshot."""
        from .timeline import DEFAULT_TIMELINE_LIMIT, read_timeline_page

        with database(self.path) as connection:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            return read_timeline_page(
                connection,
                run_id=run_id,
                cursor=cursor,
                after_watermarks=after_watermarks,
                tail=tail,
                limit=DEFAULT_TIMELINE_LIMIT if limit is None else limit,
                notes=notes,
            )

    async def wait_for_timeline(
        self,
        *,
        run_id: str | None = None,
        after_watermarks: dict[str, int],
        limit: int | None = None,
        notes: bool = False,
        wait_s: float = 0.0,
    ) -> dict[str, Any]:
        """Bounded read-only hold for timeline follow; never mutates hub state."""
        from .timeline import validate_wait_s

        checked_wait = validate_wait_s(wait_s)
        if checked_wait <= 0:
            return self.timeline_page(
                run_id=run_id,
                after_watermarks=after_watermarks,
                limit=limit,
                notes=notes,
            )

        last_page: dict[str, Any] | None = None

        def poll() -> dict[str, Any] | None:
            nonlocal last_page
            page = self.timeline_page(
                run_id=run_id,
                after_watermarks=after_watermarks,
                limit=limit,
                notes=notes,
            )
            last_page = page
            return page if page["items"] else None

        found = await self._wait_for(TIMELINE_KEY, poll, checked_wait)
        if found is not None:
            return found
        if last_page is None:
            # A shutdown can return the hold before its first poll (#522);
            # read the page once so the caller still gets a normal empty page.
            poll()
        assert last_page is not None
        return last_page

    def status_summary(self) -> dict[str, Any]:
        """Return the small operator view without instructions or result bodies.

        `activity` beside each agent, and `orchestrator_activity`, are the
        stall assessment (#144): read from the same transaction, additive to
        the fields older consumers know.

        `run` and `gate` are the operator headline (#653): the current step,
        the run's PR facts, the latest stored merge-gate reading and, per agent,
        the latest progress note, its timestamps and the harness session log
        path. All additive, so wire `hub.schema_version` stays 1 and no
        migration is needed.

        `heard_since_start` is additive too (#785): whether this hub process
        has heard from the agent, shown beside the stored `alive` lifecycle so
        status does not present pre-restart heartbeats as a live agent. The
        lifecycle, sweep and loss rules are unchanged; restart reconciliation
        stays #18.
        """
        now = self._now()
        with database(self.path) as connection:
            connection.execute("BEGIN")
            workflow = self._require_live_or_recent(connection)
            from .closeout_export import single_line, status_projection
            from .run_report import read_evidence

            closeout = status_projection(self, connection, workflow, now)
            queue = self._queued_summaries(connection)
            latest_abandoned_run = self._latest_abandoned_run(connection)
            assessment = self._assess(connection, now)
            agents = []
            for row in connection.execute(
                "SELECT name, standing_role, harness, harness_source, model, effort,"
                " effort_source, status, current_task_id, last_heartbeat,"
                " worker_instance_id, join_route, workspace_kind, start_from"
                " FROM agent ORDER BY name"
            ):
                assessed = assessment["agents"].get(row["name"], assessment["orchestrator"]) or {}
                task_row = (
                    connection.execute(
                        "SELECT role FROM task WHERE id = ?", (row["current_task_id"],)
                    ).fetchone()
                    if row["current_task_id"]
                    else None
                )
                note_at, note = self._latest_progress_note(connection, row["current_task_id"])
                agents.append(
                    {
                        "name": row["name"],
                        "standing_role": row["standing_role"],
                        "harness": row["harness"],
                        "harness_source": row["harness_source"],
                        "model": row["model"],
                        "effort": row["effort"],
                        "effort_source": row["effort_source"],
                        "status": row["status"],
                        "alive": row["status"] != AgentStatus.LOST.value,
                        # Additive for #785: this process's own evidence, not
                        # the stored lifecycle. Keep `alive` for consumers.
                        "heard_since_start": self._heard_since_start(
                            row, assessed, self.activity.started
                        ),
                        "current_task": row["current_task_id"],
                        "stalled": bool(assessed.get("stalled", False)),
                        "activity": assessed or None,
                        # Additive for #653: the operator activity view.
                        "current_task_role": None if task_row is None else task_row["role"],
                        "last_call_at": assessed.get("last_call_at"),
                        "last_progress_at": note_at,
                        "last_progress_age_s": None
                        if note_at is None
                        else _age_seconds(note_at, now),
                        # Untrusted agent text: the raw note for tools and an
                        # escaped single line for terminal display.
                        "latest_note": note,
                        "latest_note_escaped": None if note is None else single_line(note),
                        "session_log": self._session_log_path(row["name"]),
                        "join_route": row["join_route"],
                        "workspace_kind": row["workspace_kind"],
                        "start_from": row["start_from"],
                    }
                )
            active_join_grants = [
                {
                    "id": str(grow["id"]),
                    "token_kind": str(grow["token_kind"]),
                    "agent_name": str(grow["agent_name"]),
                    "standing_role": str(grow["standing_role"]),
                    "adopt_workspace": bool(grow["adopt_workspace"]),
                    "start_from": grow["start_from"],
                    "allow_takeover": bool(grow["allow_takeover"]),
                    "created_at": str(grow["created_at"]),
                    "expires_at": str(grow["expires_at"]),
                }
                for grow in connection.execute(
                    "SELECT id, token_kind, agent_name, standing_role, adopt_workspace,"
                    " start_from, allow_takeover, created_at, expires_at FROM join_grant"
                    " WHERE redeemed_at IS NULL AND revoked_at IS NULL"
                    " ORDER BY created_at, id"
                ).fetchall()
                if _parse_timestamp(str(grow["expires_at"])) > now
            ]
            tasks = [
                {
                    "id": row["id"],
                    "role": row["role"],
                    "assignee": row["assignee"],
                    "state": row["state"],
                    "pr_url": None,
                    "head_sha": row["pr_head_sha"],
                    # Additive for #299 hand recovery: open tasks span
                    # workflows, so recovery needs each task's membership.
                    # Wire `hub.schema_version` stays 1.
                    "workflow_id": row["workflow_id"],
                }
                for row in connection.execute(
                    "SELECT id, role, assignee, state, pr_head_sha, workflow_id FROM task"
                    " WHERE state IN ('submitted', 'working', 'input-required')"
                    # Durable insertion order (#209): `created` can step backwards.
                    " ORDER BY rowid"
                )
            ]
            # Show the workflow's PR for a review or rebase at a known head.
            # Legacy runs can have several PR URLs in their result history.
            # Durable insertion order (#209): `created` can step backwards.
            if tasks and workflow is not None:
                results = connection.execute(
                    "SELECT result_json FROM task WHERE workflow_id = ?"
                    " AND result_json IS NOT NULL ORDER BY rowid DESC",
                    (workflow["id"],),
                )
                pr_by_head: dict[str, str] = {}
                for row in results:
                    result = _json_object(row["result_json"])
                    if result and isinstance(result.get("pr_url"), str):
                        for key in ("head_sha", "reviewed_head_sha"):
                            head = result.get(key)
                            if isinstance(head, str):
                                pr_by_head.setdefault(
                                    head.lower(), workflow["pr_url"] or result["pr_url"]
                                )
                for task in tasks:
                    if task["role"] in ("reviewer", "rebase") and task["head_sha"]:
                        task["pr_url"] = pr_by_head.get(task["head_sha"].lower())
            pending_questions = sum(
                task["state"] == TaskState.INPUT_REQUIRED.value for task in tasks
            )
            questions = connection.execute(
                "SELECT operator_question.id AS question_id, waiting_on_agent, "
                + _WORKER_REJOINED_AT
                + _OPEN_OPERATOR_QUESTION
                + " ORDER BY operator_question.id"
            ).fetchall()
            worker_returns = [dict(row) for row in questions if row["worker_rejoined_at"]]
            notices = (
                []
                if workflow is None or workflow["status"] not in LIVE_STATUS_VALUES
                else [
                    _operator_notice(row)
                    for row in connection.execute(
                        "SELECT * FROM operator_notice WHERE workflow_id = ?"
                        " AND cleared IS NULL ORDER BY id",
                        (workflow["id"],),
                    ).fetchall()
                ]
            )
            run = None
            gate = None
            if workflow is not None:
                binding = self._workflow_pr_summary(connection, workflow["id"])
                gate = self._latest_gate_reading(connection, workflow["id"], binding["pr_url"], now)
                statement_source, issue = self._statement_reference(
                    connection, workflow["statement_sha256"]
                )
                rounds = self._review_rounds_used(connection, workflow["id"])
                run_tasks = [task for task in tasks if task["workflow_id"] == workflow["id"]]
                last_task = connection.execute(
                    "SELECT id, role, assignee, state FROM task WHERE workflow_id = ?"
                    " AND state NOT IN ('submitted', 'working', 'input-required')"
                    " ORDER BY rowid DESC LIMIT 1",
                    (workflow["id"],),
                ).fetchone()
                current = run_tasks[0] if run_tasks else None
                gate_pr_url = None if gate is None else gate.get("pr_url")
                try:
                    run_age = _age_seconds(workflow["created"], now)
                except ValueError:
                    # Legacy fixtures can hold a non-ISO sentinel; show no age.
                    run_age = None
                run = {
                    **read_evidence(connection, workflow).headline,
                    "retrospective_submitted_count": closeout["submitted_count"],
                    "retrospective_expected_count": closeout["expected_count"],
                    "status": workflow["status"],
                    "created": str(workflow["created"]),
                    "age_s": run_age,
                    # The bound PR, or the one the latest stored gate read.
                    "pr_url": binding["pr_url"] or gate_pr_url,
                    # The hub-named run branch, for a read-only lookup while
                    # the implementer has not yet submitted (#671).
                    "branch": workflow["branch"],
                    "head_sha": self._latest_run_head(connection, workflow["id"], gate, binding),
                    "approved_sha": binding["approved_sha"],
                    "merged_sha": binding["merged_sha"],
                    # The issue reference the run records, or else the
                    # statement's source and SHA-256 for the operator.
                    "issue": issue,
                    "statement_source": statement_source,
                    "statement_sha256": workflow["statement_sha256"],
                    "review_rounds_used": rounds,
                    "current_task": None
                    if current is None
                    else {
                        "id": current["id"],
                        "role": current["role"],
                        "assignee": current["assignee"],
                        "state": current["state"],
                        "head_sha": current["head_sha"],
                        "review_round": rounds + 1 if current["role"] == "reviewer" else None,
                    },
                    "last_task": None
                    if last_task is None
                    else {
                        "id": last_task["id"],
                        "role": last_task["role"],
                        "assignee": last_task["assignee"],
                        "state": last_task["state"],
                    },
                }
        return {
            "workflow": None
            if workflow is None
            else {
                "id": workflow["id"],
                "run_id": workflow["run_id"],
                "status": workflow["status"],
                # Additive for #223 hand recovery: creation time lets a
                # relaunched agent verify this workflow existed while its
                # conversation ran. Wire `hub.schema_version` stays 1.
                "created": str(workflow["created"]),
                "headline": next(
                    (line.strip() for line in workflow["goal"].splitlines() if line.strip()),
                    "",
                )[:160],
                "statement_sha256": workflow["statement_sha256"],
            },
            "run_id": None if workflow is None else workflow["run_id"],
            # Additive for the operator headline (#653): no existing key changes
            # meaning, and wire `hub.schema_version` stays 1.
            "run": run,
            "gate": gate,
            "closeout": closeout,
            "closeout_export_errors": [
                {"run_id": run_id, "error": error}
                for run_id, error in sorted(self.closeout_export_errors.items())
            ],
            "queue_length": len(queue),
            "queue": queue,
            "latest_abandoned_run": latest_abandoned_run,
            "agents": agents,
            "tasks": tasks,
            "pending_questions": pending_questions,
            # Open `ask_user` questions, which `robomate inbox` lists (#130).
            "operator_questions": len(questions),
            # Active launcher notices (#1160), shown in status and inbox.
            "operator_notices": notices,
            **({"operator_question_worker_returns": worker_returns} if worker_returns else {}),
            "stall_after_min": assessment["stall_after_min"],
            "stall_action_after_min": assessment["stall_action_after_min"],
            # Additive for the operator's "not listening" hint (#660): the same
            # idle threshold the orchestrator state uses, so `robomate status`
            # reads it from the hub instead of keeping its own copy.
            "idle_after_s": IDLE_AFTER_S,
            "orchestrator_activity": assessment["orchestrator"],
            "active_join_grants": active_join_grants,
            "assessed_at": to_iso(now),
        }

    def _heard_since_start(
        self, row: Row, assessed: Mapping[str, Any], started: datetime | None
    ) -> bool:
        """Whether this hub process has heard from the agent (#785).

        A worker counts when this process recorded a call from its current
        instance or its durable heartbeat is at or after the process start.
        Alice's stored heartbeat can predate the restart, so her bridge state
        decides: only `connected` counts as plainly alive. This is a read-only
        display signal; it changes no lifecycle, lease or sweep rule.
        """

        if row["standing_role"] == StandingRole.ORCHESTRATOR.value:
            bridge = assessed.get("bridge")
            if bridge is not None:
                return bool(bridge == CONNECTED)
        record = self.activity.worker(row["name"], row["worker_instance_id"] or "")
        if record is not None and record.last_call is not None:
            return True
        heartbeat = row["last_heartbeat"]
        if not started or not heartbeat:
            return False
        # Stored timestamps are millisecond precision; a heartbeat written at
        # the process's own start must not look earlier by its microseconds.
        start_floor = started.replace(microsecond=started.microsecond // 1000 * 1000)
        return _parse_timestamp(heartbeat) >= start_floor

    def _statement_reference(
        self, connection: Connection, statement_sha256: str | None
    ) -> tuple[str | None, str | None]:
        """The statement's source, and the issue number it addresses when it names one.

        The statement text stays server-side: only a bare issue number derived
        from it (the same `#N` form the branch label uses) reaches `hub.status`.
        """

        if statement_sha256 is None:
            return None, None
        row = connection.execute(
            "SELECT source, bytes FROM statement WHERE sha256 = ?", (str(statement_sha256),)
        ).fetchone()
        if row is None:
            return None, None
        # The branch label uses the same `#N` rule; keep one pattern (#653 r1-2).
        from .branches import _ISSUE_NUMBER_RE

        text = bytes(row["bytes"]).decode("utf-8", errors="replace")
        match = _ISSUE_NUMBER_RE.search(text)
        return str(row["source"]), None if match is None else match.group(1)

    def _review_rounds_used(self, connection: Connection, workflow_id: str) -> int:
        """Review rounds spent: changes-requested reviews that named findings."""

        rounds = 0
        for row in connection.execute(
            "SELECT result_json FROM task WHERE workflow_id = ? AND role = 'reviewer'"
            " AND result_json IS NOT NULL ORDER BY rowid",
            (workflow_id,),
        ):
            result = _json_object(row["result_json"]) or {}
            findings = result.get("blocking_findings")
            if (
                result.get("verdict") == "changes_requested"
                and isinstance(findings, list)
                and findings
            ):
                rounds += 1
        return rounds

    def _latest_run_head(
        self,
        connection: Connection,
        workflow_id: str,
        gate: dict[str, Any] | None,
        binding: Mapping[str, Any],
    ) -> str | None:
        """The most recent head the hub knows: gate truth, then task results, then approval."""

        if gate is not None:
            # An error reading has no current head but still names the head the
            # gate was asked about, which is the best head the hub knows.
            for key in ("current_head_sha", "expected_head_sha"):
                recorded = gate.get(key)
                if isinstance(recorded, str) and SHA_HEX_40_RE.fullmatch(recorded):
                    return recorded
        latest: str | None = None
        for row in connection.execute(
            "SELECT pr_head_sha, result_json FROM task WHERE workflow_id = ? ORDER BY rowid",
            (workflow_id,),
        ):
            head = row["pr_head_sha"]
            if isinstance(head, str) and SHA_HEX_40_RE.fullmatch(head):
                latest = head
            result = _json_object(row["result_json"])
            if result:
                for key in ("head_sha", "reviewed_head_sha"):
                    value = result.get(key)
                    if isinstance(value, str) and SHA_HEX_40_RE.fullmatch(value):
                        latest = value
        approved = binding.get("approved_sha")
        if isinstance(approved, str) and SHA_HEX_40_RE.fullmatch(approved):
            latest = latest or approved
        return latest

    def _latest_gate_reading(
        self, connection: Connection, workflow_id: str, pr_url: str | None, now: datetime
    ) -> dict[str, Any] | None:
        """The latest stored merge-gate reading for this run, if one exists.

        A reading stored before the workflow existed has a NULL workflow ID;
        the run's PR URL then matches it, so the operator still sees it.
        """

        row = connection.execute(
            "SELECT * FROM gate_reading WHERE workflow_id = ? ORDER BY id DESC LIMIT 1",
            (workflow_id,),
        ).fetchone()
        if row is None and pr_url:
            row = connection.execute(
                "SELECT * FROM gate_reading WHERE pr_url = ? AND workflow_id IS NULL"
                " ORDER BY id DESC LIMIT 1",
                (pr_url,),
            ).fetchone()
        if row is None:
            return None
        checks: list[dict[str, str]] = []
        try:
            stored = json.loads(row["checks_json"])
        except (TypeError, json.JSONDecodeError):
            stored = None
        if isinstance(stored, list):
            checks = [
                {"name": str(item.get("name", "")), "bucket": str(item.get("bucket", ""))}
                for item in stored
                if isinstance(item, dict)
            ]
        return {
            "at": row["ts"],
            "age_s": _age_seconds(row["ts"], now),
            "pr_url": row["pr_url"],
            "ci": row["ci"],
            "checks": checks,
            "pr_state": row["pr_state"],
            "head_matches": None if row["head_matches"] is None else bool(row["head_matches"]),
            "expected_head_sha": row["expected_head_sha"],
            "current_head_sha": row["current_head_sha"],
            "base_behind_main": None
            if row["base_behind_main"] is None
            else bool(row["base_behind_main"]),
            "mergeable": row["mergeable"],
            "merge_state_status": row["merge_state_status"],
            "error_code": row["error_code"],
        }

    def _latest_progress_note(
        self, connection: Connection, task_id: str | None
    ) -> tuple[str | None, str | None]:
        """The newest `report_progress` note on the current task, still unescaped.

        Only progress parts count: a question, reply or result is not a note,
        and its text stays out of `status` (poc-spec §5 rails).
        """

        if not task_id:
            return None, None
        for row in connection.execute(
            "SELECT ts, parts_json FROM message WHERE task_id = ? AND direction = 'to_alice'"
            " ORDER BY id DESC",
            (task_id,),
        ):
            try:
                parts = json.loads(row["parts_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(parts, list):
                continue
            for part in parts:
                if not isinstance(part, dict) or not isinstance(part.get("text"), str):
                    continue
                metadata = _normalize_part(part).get("metadata") or {}
                if metadata.get(MetaKeys.KIND) == "progress":
                    return str(row["ts"]), part["text"]
        return None, None

    def _session_log_path(self, name: str) -> str | None:
        """The agent's harness session log in the hub's session directory, if any.

        The launcher writes `sessions/<agent>.jsonl`, keeping an earlier
        harness's log beside it as `sessions/<agent>.<n>.jsonl`; the current
        log wins and the newest numbered one is the fallback.
        """

        directory = self._state_dir() / "sessions"
        try:
            current = directory / f"{name}.jsonl"
            if current.is_file():
                return str(current)
            numbered = [
                path
                for path in directory.glob(f"{name}.*.jsonl")
                if re.fullmatch(r"[0-9]+", path.name[len(name) + 1 : -len(".jsonl")])
            ]
            if not numbered:
                return None
            newest = max(numbered, key=lambda path: path.stat().st_mtime_ns)
            return str(newest)
        except OSError:
            return None

    def snapshot(self) -> dict[str, Any]:
        """The operator's before-snapshot for a manual resume (#146); a pure read.

        One read transaction, so tasks and deliveries are consistent with each
        other. Nothing is leased, acknowledged or renewed, and no session is
        touched: taking it changes nothing Alice or a worker can observe.
        """

        now = self._now()
        with database(self.path) as connection:
            connection.execute("BEGIN")
            workflow = self._require_live_or_recent(connection)
            tasks = [
                {
                    "id": row["id"],
                    "assignee": row["assignee"],
                    "role": row["role"],
                    "state": row["state"],
                    "lease_expires": row["lease_expires"],
                    # Additive for #299 (see status_summary).
                    "workflow_id": row["workflow_id"],
                }
                for row in connection.execute(
                    f"SELECT * FROM task WHERE state IN ({_placeholders(OPEN_STATES)})"
                    # Durable insertion order (#209): `created` can step backwards.
                    " ORDER BY rowid",
                    tuple(state.value for state in OPEN_STATES),
                )
            ]
            deliveries = [
                {
                    "event_id": row["id"],
                    "kind": row["kind"],
                    "delivery_id": row["delivery_id"],
                    "attempt": row["delivery_attempts"],
                    "delivered_at": row["delivered_at"],
                    "delivery_expires": row["delivery_expires"],
                }
                for row in connection.execute(
                    f"SELECT event.*{_EVENT_WORKFLOW_JOIN}"
                    f" WHERE event.state = 'delivered' AND {_ACTIONABLE_EVENT} ORDER BY event.id"
                )
            ]
            queued = self._pending_events(connection)
        return {
            "taken_at": to_iso(now),
            "workflow": None
            if workflow is None
            else {
                "id": workflow["id"],
                "run_id": workflow["run_id"],
                "status": workflow["status"],
                # Additive for #223 hand recovery (see status_summary):
                # wire `hub.schema_version` stays 1.
                "created": str(workflow["created"]),
            },
            "tasks": tasks,
            "deliveries": deliveries,
            "queued_events": queued,
        }

    def _done_target(self, connection: Connection, run_id: str) -> DoneTarget | None:
        row = connection.execute("SELECT * FROM workflow WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"unknown run {run_id}")
        if row["status"] == WorkflowStatus.DONE:
            return None
        if row["status"] not in LIVE_STATUS_VALUES:
            raise ConflictError(f"cannot finish run {run_id} while it is {row['status']}")
        workflow_id = str(row["id"])
        if row["status"] == WorkflowStatus.ESCALATED and self._open_question_ids(
            connection, workflow_id
        ):
            self._refuse_while_escalated(connection, workflow_id, "done")
        binding = _delivery_binding(connection, row)
        if not binding.pr_url or not binding.approved_sha:
            raise ConflictError(
                f"cannot finish run {run_id} without a bound PR/MR and an approved head; "
                "record the typed work and review results first"
            )
        policy = WorkflowPolicy.model_validate_json(row["policy_json"])
        if policy.closeout:
            results = connection.execute(
                "SELECT result_json FROM task WHERE workflow_id = ? AND role = ? AND state = ?",
                (workflow_id, TaskRole.CLOSEOUT, TaskState.COMPLETED),
            )
            for result in results:
                try:
                    if (
                        CloseoutResult.model_validate_json(result["result_json"]).outcome
                        == "completed"
                    ):
                        break
                except ValidationError:
                    continue
            else:
                raise ConflictError(
                    f"run {run_id} requires a completed typed CloseoutResult; "
                    'assign role="closeout" and wait for its result'
                )
        return DoneTarget(workflow_id, run_id, binding.pr_url, binding.approved_sha, policy)

    def prepare_done(self, run_id: str) -> DoneTarget | None:
        """Snapshot the run's delivery requirements before awaiting the forge."""
        with database(self.path) as connection:
            connection.execute("BEGIN")
            return self._done_target(connection, run_id)

    def _verify_delivery(
        self, connection: Connection, target: DoneTarget, report: GateReport
    ) -> None:
        if (
            _pr_key(report.pr_url) != _pr_key(target.pr_url)
            or not report.head_matches
            or report.expected_head_sha.lower() != target.approved_sha
            or report.current_head_sha.lower() != target.approved_sha
        ):
            raise ConflictError(
                "forge reading does not match the run's bound PR/MR and approved head; "
                "check the recorded PR/MR and obtain a typed review for the current head before "
                "retrying done"
            )
        merged_sha = None
        if target.policy.deliver == "merge":
            if report.pr_state != PrState.MERGED:
                raise ConflictError(
                    f"deliver=merge requires a merged PR/MR; found {report.pr_state}. Follow "
                    "the orchestrator guide's merge gate before retrying done"
                )
            if not report.merged_sha or not SHA_HEX_40_RE.fullmatch(report.merged_sha):
                raise ConflictError(
                    "forge reported a merged PR/MR without its merge commit SHA; confirm the "
                    "merge on the forge and retry done"
                )
            merged_sha = report.merged_sha.lower()
        else:
            if report.pr_state != PrState.OPEN:
                raise ConflictError(
                    f"deliver=pr requires an open PR/MR; found {report.pr_state}. Check its "
                    "state on the forge and restore the open PR/MR before retrying done"
                )
            if report.ci != CiStatus.PASS and not (
                report.ci == CiStatus.NO_WORKFLOWS and target.policy.allow_no_ci is True
            ):
                raise ConflictError(
                    f"deliver=pr requires passing CI; found {report.ci}. Inspect the checks for "
                    "the approved head and retry done when the gate passes"
                )
            if report.base_behind_main or report.mergeable != Mergeable.CLEAN:
                raise ConflictError(
                    "deliver=pr requires an up-to-date base and a clean merge gate; "
                    "refresh the PR/MR and its approval"
                )
        connection.execute(
            "UPDATE workflow SET pr_url = ?, approved_sha = ?, delivery_merged_sha = ?, "
            "delivery_verified_at = ? WHERE id = ?",
            (report.pr_url, target.approved_sha, merged_sha, self._now_iso(), target.workflow_id),
        )
        self._insert_gate_reading(
            connection,
            target.workflow_id,
            target.pr_url,
            target.approved_sha,
            report=report,
            elapsed_s=report.elapsed_s,
        )

    def set_workflow_status(
        self,
        status: WorkflowStatus,
        summary: str,
        *,
        actor: str,
        session: str | None,
        done: DoneTarget | None = None,
        report: GateReport | None = None,
    ) -> None:
        """Persist status and its explanation atomically in the audit log.

        actor and session name the caller (#128): the orchestrator's, or
        `operator` with no session. Only `ask_user` escalates, and the
        workflow leaves escalation only once no operator question is open
        (#132); the decision row then distinguishes answers from withdrawals.

        Setting a run to `done` completes its manifest, starts the oldest
        queued run when one waits, and applies `on_done`: `release` releases
        workers when the queue is empty, `standby` keeps them joined (M2 Step 3).
        """
        self._invalidate_attributed_workflow_id()
        if status == WorkflowStatus.ESCALATED:
            raise ValueError(
                "set_workflow_status cannot escalate; call ask_user, which escalates "
                "with the question the operator answers"
            )
        if status == WorkflowStatus.ABANDONED:
            raise ValueError("only the operator can abandon a run with robomate abandon")
        if status == WorkflowStatus.QUEUED:
            raise ValueError("set_workflow_status cannot queue; call start_workflow instead")
        done_row: Row | None = None
        activated_row: Row | None = None
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if status == WorkflowStatus.DONE:
                if done is None or report is None:
                    raise ConflictError("done requires a run ID and a fresh forge gate reading")
                current = self._done_target(connection, done.run_id)
                if current is None:
                    return
                if current != done:
                    raise ConflictError(
                        "run delivery binding changed during the forge read; retry done"
                    )
                workflow_id = done.workflow_id
                self._verify_delivery(connection, done, report)
            else:
                row = self._live_row(connection)
                if row is None:
                    raise ConflictError(
                        "workflow is not initialized; call start_workflow "
                        "before set_workflow_status"
                    )
                workflow_id = str(row["id"])
            row = connection.execute(
                "SELECT * FROM workflow WHERE id = ?", (workflow_id,)
            ).fetchone()
            assert row is not None
            if row["status"] == status.value:
                return
            rationale = f"Workflow status set to {status.value}"
            resumed: list[int] = []
            if row["status"] == WorkflowStatus.ESCALATED.value:
                open_ids = self._open_question_ids(connection, workflow_id)
                if open_ids:
                    raise ConflictError(
                        f"workflow is escalated with open operator questions {_ids(open_ids)}; "
                        "wait for their user_answered events before changing its status"
                    )
                # Every question is closed, so those this decision has not
                # yet ended are the ones this escalation asked.
                resumed = [
                    int(r["id"])
                    for r in connection.execute(
                        "SELECT id FROM operator_question"
                        " WHERE workflow_id = ? AND resumed_by IS NULL ORDER BY id",
                        (workflow_id,),
                    )
                ]
                if resumed:
                    answered = [
                        int(r["id"])
                        for r in connection.execute(
                            "SELECT id FROM operator_question WHERE workflow_id = ?"
                            " AND resumed_by IS NULL AND answered IS NOT NULL ORDER BY id",
                            (workflow_id,),
                        )
                    ]
                    withdrawn = [
                        question_id for question_id in resumed if question_id not in answered
                    ]
                    if answered:
                        rationale += f"; operator answered questions {_ids(answered)}"
                    if withdrawn:
                        rationale += f"; orchestrator withdrew questions {_ids(withdrawn)}"
            from .closeout import finalize, shift

            if status == WorkflowStatus.DONE:
                finalize(connection, workflow_id, self._now_iso())
                connection.execute("DELETE FROM ci_watch WHERE workflow_id = ?", (workflow_id,))
            if row["status"] == "paused":
                collection = connection.execute(
                    "SELECT paused_at FROM closeout_collection WHERE workflow_id = ?",
                    (workflow_id,),
                ).fetchone()
                if collection is not None and collection["paused_at"]:
                    shift(
                        connection,
                        workflow_id,
                        max(
                            0,
                            (
                                self._now() - _parse_timestamp(collection["paused_at"])
                            ).total_seconds(),
                        ),
                    )
                    connection.execute(
                        "UPDATE closeout_collection SET paused_at = NULL WHERE workflow_id = ?",
                        (workflow_id,),
                    )
            if status == WorkflowStatus.PAUSED:
                connection.execute(
                    "UPDATE closeout_collection SET paused_at = ? WHERE workflow_id ="
                    " ? AND finalized_at IS NULL",
                    (self._now_iso(), workflow_id),
                )
            connection.execute(
                "UPDATE workflow SET status = ? WHERE id = ?", (status.value, workflow_id)
            )
            if row["status"] == WorkflowStatus.PAUSED.value:
                # Stall clocks restart when a pause ends (#144).
                self.activity.note_resumed(self._now())
            cursor = connection.execute(
                "INSERT INTO decision (ts, summary, rationale, actor, session, workflow_id)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (self._now_iso(), summary, rationale, actor, session, workflow_id),
            )
            connection.executemany(
                "UPDATE operator_question SET resumed_by = ? WHERE id = ?",
                [(cursor.lastrowid, question_id) for question_id in resumed],
            )
            if status == WorkflowStatus.DONE:
                done_row = connection.execute(
                    "SELECT * FROM workflow WHERE id = ?", (workflow_id,)
                ).fetchone()
                assert done_row is not None
                queued = self._queued_rows(connection)
                if queued:
                    oldest = queued[0]
                    connection.execute(
                        "UPDATE workflow SET status = ?, activated_at = ? WHERE id = ?",
                        (WorkflowStatus.ACTIVE.value, self._now_iso(), oldest["id"]),
                    )
                    self._clear_stale_releases(connection)
                    activated_row = connection.execute(
                        "SELECT * FROM workflow WHERE id = ?", (oldest["id"],)
                    ).fetchone()
                else:
                    self._retain_or_release_workers(connection, done_row, "done policy")
        # Manifests are files, not rows: write them after the transaction
        # commits, so a crash between the two cannot leave a half-written
        # database row behind a completed manifest.
        if done_row is not None:
            from .closeout_export import export_run

            export_run(self, str(done_row["run_id"]))
            self._write_manifest(done_row)
        if activated_row is not None:
            self._write_manifest(activated_row)
            self.signals.notify(EVENT_KEY)
        self.signals.notify(EVENT_KEY)
        if status == WorkflowStatus.DONE and activated_row is None:
            # A released worker's NEXT returns the release marker.
            for agent_row in self.agents():
                if agent_row.status == AgentStatus.RELEASED:
                    self.signals.notify(context_key(agent_row.context_id))

    def _retain_or_release_workers(
        self, connection: Connection, workflow: Row, released_by: str
    ) -> list[str]:
        """Apply empty-queue retention after finalizing the collection."""
        policy = _json_object(workflow["policy_json"]) or {}
        if policy.get("on_done") == "standby":
            return []
        rows = connection.execute(
            "UPDATE agent SET status = 'released' WHERE status IN ('idle', 'busy')"
            " AND standing_role != 'orchestrator' RETURNING name, context_id"
        ).fetchall()
        for row in sorted(rows, key=lambda worker: worker["name"]):
            self._add_recorded_event(
                connection,
                EventKind.AGENT_RELEASED,
                {"agent": row["name"], "released_by": released_by},
                workflow["id"],
            )
        return [row["context_id"] for row in rows if row["context_id"] is not None]

    def abandon(self, run_id: str, reason: str | None = None) -> dict[str, Any]:
        """Commit the operator's terminal action against a specific run."""
        from .closeout import finalize
        from .closeout_export import export_run
        from .run_report import validate_run_id

        self._invalidate_attributed_workflow_id()
        run_id = validate_run_id(run_id)
        reason = "not supplied" if reason is None else reason
        if not reason.strip():
            raise ValueError("abandonment reason must not be empty")
        if _json_size_bytes(reason) > MAX_MESSAGE_PART_BYTES:
            raise PayloadTooLargeError(f"reason exceeds maximum {MAX_MESSAGE_PART_BYTES} bytes")
        if any(secret and secret in reason for secret in self.known_credentials):
            raise ValueError("abandonment reason contains a known credential")

        canceled: list[tuple[str, str | None, str | None]] = []
        released: list[str] = []
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            run = connection.execute(
                "SELECT * FROM workflow WHERE run_id = ?", (run_id,)
            ).fetchone()
            if run is None:
                raise NotFoundError(f"unknown run {run_id}")
            workflow_id = str(run["id"])
            if run["status"] == WorkflowStatus.ABANDONED:
                abandoned_at = run["abandoned_at"]
            else:
                if run["status"] not in LIVE_STATUS_VALUES:
                    raise ConflictError(f"cannot abandon run {run_id} while it is {run['status']}")
                abandoned_at = self._now_iso()
                note = f"Canceled when the operator abandoned run {run_id}."
                tasks = connection.execute(
                    "SELECT task.id, task.assignee, agent.context_id FROM task"
                    " LEFT JOIN agent ON task.assignee = agent.name"
                    f" WHERE task.workflow_id = ? AND task.state IN ({_placeholders(OPEN_STATES)})"
                    " ORDER BY task.rowid",
                    (workflow_id, *OPEN_STATES),
                ).fetchall()
                for task in tasks:
                    task_id, assignee, context_id = task["id"], task["assignee"], task["context_id"]
                    self._finish(
                        connection,
                        task_id,
                        TaskState.CANCELED,
                        {"status": TaskState.CANCELED.value, "summary": note},
                    )
                    self._add_recorded_event(
                        connection,
                        EventKind.TASK_CANCELED,
                        {"task_id": task_id, "agent": assignee, "actor": "operator"},
                        workflow_id,
                    )
                    canceled.append((task_id, assignee, context_id))
                finalize(connection, workflow_id, abandoned_at)
                connection.execute("DELETE FROM ci_watch WHERE workflow_id = ?", (workflow_id,))
                connection.execute(
                    "UPDATE workflow SET status = 'abandoned', abandoned_at = ?,"
                    " abandoned_by = 'operator', abandonment_reason = ? WHERE id = ?",
                    (abandoned_at, reason, workflow_id),
                )
                connection.execute(
                    "INSERT INTO decision (ts, summary, rationale, actor, workflow_id)"
                    " VALUES (?, ?, ?, 'operator', ?)",
                    (abandoned_at, "Operator abandoned the run", reason, workflow_id),
                )
                if not self._queued_rows(connection):
                    released = self._retain_or_release_workers(connection, run, "abandon policy")
                self._add_event(
                    connection,
                    EventKind.WORKFLOW_ABANDONED,
                    {"workflow_id": workflow_id, "run_id": run_id, "status": "abandoned"},
                    workflow_id,
                )
        for task_id, assignee, context_id in canceled:
            self._clear_worker_diagnostics(assignee)
            self.signals.notify(task_key(task_id))
            if context_id is not None:
                self.signals.notify(context_key(context_id))
        for context_id in released:
            self.signals.notify(context_key(context_id))
        self.signals.notify(EVENT_KEY)
        export_run(self, run_id)
        return {
            "workflow_id": workflow_id,
            "run_id": run_id,
            "status": "abandoned",
            "abandoned_at": abandoned_at,
            "abandoned_by": "operator",
        }

    def refuse_while_escalated(self, operation: str) -> str | None:
        """Check operator questions and return the run for gate attribution."""

        with database(self.path) as connection:
            connection.execute("BEGIN")
            row = self._gate_workflow(connection)
            if row is not None:
                workflow_id = str(row["id"])
                self._refuse_while_escalated(connection, workflow_id, operation)
                return workflow_id
            return None

    def _gate_workflow(self, connection: Connection) -> Row | None:
        """Resolve gate attribution without treating queued work as started."""
        live = self._live_row(connection)
        if live is not None:
            return live
        terminal = self._most_recent_terminal_row(connection)
        if terminal is not None and terminal["status"] == WorkflowStatus.ABANDONED:
            raise ConflictError(f"cannot check merge gate: run {terminal['run_id']} was abandoned")
        return terminal

    def _refuse_while_escalated(
        self, connection: Connection, workflow_id: str, operation: str
    ) -> None:
        row = connection.execute(
            "SELECT status FROM workflow WHERE id = ?", (workflow_id,)
        ).fetchone()
        if row is None or row["status"] != WorkflowStatus.ESCALATED.value:
            return
        open_ids = self._open_question_ids(connection, workflow_id)
        if open_ids:
            shown = _ids(open_ids[:10])
            if len(open_ids) > 10:
                shown += f" and {len(open_ids) - 10} more"
            waiting = (
                f"operator questions {shown} are open; wait for user_answered events, "
                "then resume with set_workflow_status(active)"
            )
        else:
            waiting = "no operator question is open; resume with set_workflow_status(active)"
        raise ConflictError(f"{operation} is refused while the workflow is escalated: {waiting}")

    def _open_question_ids(self, connection: Connection, workflow_id: str) -> list[int]:
        rows = connection.execute(
            "SELECT id FROM operator_question WHERE workflow_id = ?"
            " AND answered IS NULL AND withdrawn IS NULL"
            " ORDER BY id",
            (workflow_id,),
        )
        return [int(row["id"]) for row in rows]

    def log_decision(
        self,
        summary: str,
        rationale: str,
        key: str | None = None,
        *,
        actor: str,
        session: str | None,
    ) -> int:
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if key is not None:
                row = connection.execute("SELECT id FROM decision WHERE key = ?", (key,)).fetchone()
                if row is not None:
                    return int(row["id"])
            live = self._live_row(connection)
            workflow_id = str(live["id"]) if live is not None else None
            cursor = connection.execute(
                "INSERT INTO decision (ts, summary, rationale, key, actor, session, workflow_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (self._now_iso(), summary, rationale, key, actor, session, workflow_id),
            )
            decision_id = int(cursor.lastrowid or 0)
        self.signals.notify(TIMELINE_KEY)
        return decision_id

    # -- operator questions (#129) -------------------------------------------

    def ask_user(
        self,
        question: str,
        options: Sequence[str] | None,
        *,
        actor: str,
        session: str | None,
        waiting_on_task_id: str | None = None,
        waiting_on_agent: str | None = None,
    ) -> int:
        """Hold a question for the operator and escalate the workflow.

        The question, the status change and its decision row commit together,
        so the workflow is never escalated over a question the hub did not
        keep. A question asked while already escalated is added beside the
        open ones, and still leaves a decision row naming who asked it.
        """

        for label, value in (("question", question), ("options", options)):
            size = _json_size_bytes(value)
            if size > MAX_MESSAGE_PART_BYTES:
                raise PayloadTooLargeError(
                    f"{label} is {size} bytes; maximum is {MAX_MESSAGE_PART_BYTES} bytes. "
                    "Link to the forge for detail instead."
                )
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            workflow_id = self._require_workflow(connection, "ask_user")
            if waiting_on_task_id is not None and waiting_on_agent is not None:
                raise ConflictError(
                    "bind the question to either a task or a worker; pass only one of "
                    "waiting_on_task_id and waiting_on_agent"
                )
            if waiting_on_task_id is not None:
                task = self._require_open_task(connection, waiting_on_task_id)
                if task.workflow_id != workflow_id:
                    raise ConflictError(
                        "waiting_on_task_id belongs to another workflow; select an open task in "
                        "the active run or omit the binding"
                    )
            workspace_id = None
            if waiting_on_agent is not None:
                worker = self._require_agent(connection, waiting_on_agent)
                if worker.status != AgentStatus.LOST or not worker.workspace_id:
                    raise ConflictError(
                        "waiting_on_agent requires a lost worker with a workspace; check "
                        "get_state or omit the binding"
                    )
                workspace_id = worker.workspace_id
            question_id = self._ask_operator_question(
                connection,
                workflow_id,
                question,
                options,
                actor=actor,
                session=session,
                waiting_on_task_id=waiting_on_task_id,
                waiting_on_agent=waiting_on_agent,
                waiting_on_workspace_id=workspace_id,
            )
        self.signals.notify(TIMELINE_KEY)
        return question_id

    def _ask_operator_question(
        self,
        connection: Connection,
        workflow_id: str,
        question: str,
        options: Sequence[str] | None,
        *,
        actor: str,
        session: str | None,
        waiting_on_task_id: str | None = None,
        waiting_on_agent: str | None = None,
        waiting_on_workspace_id: str | None = None,
    ) -> int:
        """Persist question, escalation and decision in the caller's transaction."""

        event_boundary = connection.execute("SELECT COALESCE(MAX(id), 0) FROM event").fetchone()[0]
        now = self._now_iso()
        cursor = connection.execute(
            "INSERT INTO operator_question"
            " (workflow_id, asked, actor, session, question, options_json,"
            " waiting_on_task_id, waiting_on_agent, waiting_on_workspace_id, asked_after_event_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                workflow_id,
                now,
                actor,
                session,
                question,
                None if options is None else json.dumps(list(options)),
                waiting_on_task_id,
                waiting_on_agent,
                waiting_on_workspace_id,
                event_boundary,
            ),
        )
        question_id = int(cursor.lastrowid or 0)
        row = connection.execute(
            "SELECT status FROM workflow WHERE id = ?", (workflow_id,)
        ).fetchone()
        if row["status"] == WorkflowStatus.ESCALATED.value:
            rationale = "Workflow already escalated; question added"
        else:
            connection.execute(
                "UPDATE workflow SET status = ? WHERE id = ?",
                (WorkflowStatus.ESCALATED.value, workflow_id),
            )
            rationale = f"Workflow status set to {WorkflowStatus.ESCALATED.value}"
        connection.execute(
            "INSERT INTO decision (ts, summary, rationale, actor, session, workflow_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                now,
                f"Asked the operator question {question_id}",
                rationale,
                actor,
                session,
                workflow_id,
            ),
        )
        return question_id

    def withdraw_question(
        self, question_id: int, reason: str, event_id: int, *, actor: str, session: str | None
    ) -> dict[str, Any]:
        """Close a settled task-wait or worker-wait question without operator authority."""

        if not reason.strip():
            raise ValueError("reason must not be empty")
        if _json_size_bytes(reason) > MAX_MESSAGE_PART_BYTES:
            raise PayloadTooLargeError(f"reason exceeds maximum {MAX_MESSAGE_PART_BYTES} bytes")
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            question = connection.execute(
                "SELECT * FROM operator_question WHERE id = ?", (question_id,)
            ).fetchone()
            if question is None:
                raise NotFoundError(f"unknown operator question: {question_id}")
            if question["workflow_id"] != self._require_workflow(connection, "withdraw_question"):
                raise ConflictError("cannot withdraw a question from another run")
            if question["actor"] != actor or question["session"] != session:
                raise ConflictError("only the asking actor and session may withdraw a question")
            if question["answered"] is not None or question["withdrawn"] is not None:
                raise ConflictError(f"operator question {question_id} is already closed")
            evidence = self._withdrawal_evidence(connection, question, event_id)
            now = self._now_iso()
            connection.execute(
                "UPDATE operator_question SET withdrawn = ?, withdrawn_by = ?,"
                " withdrawn_session = ?, withdrawal_reason = ?, settling_event_id = ? WHERE id = ?",
                (now, actor, session, reason, event_id, question_id),
            )
            connection.execute(
                "INSERT INTO decision (ts, summary, rationale, actor, session, workflow_id)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    now,
                    f"Withdrew operator question {question_id}",
                    f"{evidence}; {reason}",
                    actor,
                    session,
                    str(question["workflow_id"]),
                ),
            )
        self.signals.notify(TIMELINE_KEY)
        return {"question_id": question_id, "withdrawn": now, "event_id": event_id}

    def _withdrawal_evidence(self, connection: Connection, question: Row, event_id: int) -> str:
        agent = question["waiting_on_agent"]
        if agent is not None:
            checkin = connection.execute(
                "SELECT 1 FROM event AS checkin CROSS JOIN operator_question"
                f" WHERE checkin.id = ? AND operator_question.id = ? AND {_WORKER_RETURN_MATCH}",
                (event_id, question["id"]),
            ).fetchone()
            if checkin is None:
                raise ConflictError(
                    "withdrawal requires a later agent_checked_in event for the waiting worker"
                    " in the same workspace"
                )
            return f"Worker {agent} rejoined in event {event_id}"

        task_id = question["waiting_on_task_id"]
        if task_id is None:
            raise ConflictError(
                "only task-wait or worker-wait questions can be withdrawn; wait for the operator"
            )
        event = connection.execute("SELECT * FROM event WHERE id = ?", (event_id,)).fetchone()
        if (
            event is None
            or event_id <= question["asked_after_event_id"]
            or event["kind"] != EventKind.TASK_COMPLETED.value
            or json.loads(event["payload_json"]).get("task_id") != task_id
        ):
            raise ConflictError(
                "withdrawal requires a later task_completed event for the waiting task"
            )
        task = self._require_task(connection, task_id)
        if task.workflow_id != question["workflow_id"] or task.state != TaskState.COMPLETED:
            raise ConflictError("the waiting task has not completed")
        return f"Task {task_id} completed in event {event_id}"

    def open_operator_questions(self) -> list[dict[str, Any]]:
        """The questions still waiting for the operator, oldest first."""

        with database(self.path) as connection:
            rows = connection.execute(
                "SELECT operator_question.id, asked, actor, question, options_json,"
                " waiting_on_agent, "
                + _WORKER_REJOINED_AT
                + _OPEN_OPERATOR_QUESTION
                + " ORDER BY operator_question.id"
            ).fetchall()
        return [
            {
                "question_id": row["id"],
                "asked": row["asked"],
                "actor": row["actor"],
                "question": row["question"],
                "options": None if row["options_json"] is None else json.loads(row["options_json"]),
                **(
                    {
                        "waiting_on_agent": row["waiting_on_agent"],
                        "worker_rejoined_at": row["worker_rejoined_at"],
                    }
                    if row["waiting_on_agent"] is not None
                    else {}
                ),
            }
            for row in rows
        ]

    def operator_answer(self, question_id: int) -> dict[str, Any]:
        """One question's answer or unanswered/withdrawn status; withdrawal grants no authority."""

        with database(self.path) as connection:
            row = connection.execute(
                "SELECT operator_question.id, question, answer, answered, withdrawn,"
                " withdrawal_reason, settling_event_id, workflow_id, run_id,"
                " workflow.status AS workflow_status FROM operator_question"
                " JOIN workflow ON workflow.id = operator_question.workflow_id"
                " WHERE operator_question.id = ?",
                (question_id,),
            ).fetchone()
        if row is None:
            raise NotFoundError(f"unknown operator question: {question_id}")
        result = {
            "question_id": row["id"],
            "question": row["question"],
            "status": "withdrawn"
            if row["withdrawn"] is not None
            else ("unanswered" if row["answered"] is None else "answered"),
            "answer": row["answer"],
            "answered": row["answered"],
            "workflow_id": row["workflow_id"],
            "run_id": row["run_id"],
            "workflow_status": row["workflow_status"],
            "terminal": row["workflow_status"] in TERMINAL_WORKFLOW_STATUSES,
        }
        if row["withdrawn"] is not None:
            result.update(
                withdrawn=row["withdrawn"],
                withdrawal_reason=row["withdrawal_reason"],
                settling_event_id=row["settling_event_id"],
            )
        return result

    def answer_operator_question(self, question_id: int, answer: str) -> dict[str, Any]:
        """Record the operator's answer and queue `user_answered` for the orchestrator (#130).

        The answer, its time and actor, and the event commit together, so the
        orchestrator hears of exactly the answer the hub kept. A question is
        answered once: a second answer is refused rather than replacing a
        decision the orchestrator may already have acted on.
        """

        if not answer.strip():
            raise ValueError("answer must not be empty")
        size = _json_size_bytes(answer)
        if size > MAX_MESSAGE_PART_BYTES:
            raise PayloadTooLargeError(
                f"answer is {size} bytes; maximum is {MAX_MESSAGE_PART_BYTES} bytes."
            )
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT answered, withdrawn, workflow_id, workflow.status AS workflow_status"
                " FROM operator_question"
                " JOIN workflow ON workflow.id = operator_question.workflow_id"
                " WHERE operator_question.id = ?",
                (question_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"unknown operator question: {question_id}")
            if row["workflow_status"] not in LIVE_STATUS_VALUES:
                raise ConflictError(
                    f"operator question {question_id} belongs to a non-live run"
                    f" ({row['workflow_status']})"
                )
            if row["answered"] is not None:
                raise ConflictError(f"operator question {question_id} is already answered")
            if row["withdrawn"] is not None:
                raise ConflictError(f"operator question {question_id} is withdrawn")
            now = self._now_iso()
            connection.execute(
                "UPDATE operator_question SET answer = ?, answered = ?, answered_by = ?"
                " WHERE id = ?",
                (answer, now, "operator", question_id),
            )
            self._add_event(
                connection,
                EventKind.USER_ANSWERED,
                {"question_id": question_id, "answer": answer},
                str(row["workflow_id"]),
            )
        self.signals.notify(EVENT_KEY)
        return {"question_id": question_id, "answered": now}

    def raise_operator_notice(
        self,
        workflow_id: str,
        agent: str,
        kind: str,
        *,
        exit_code: int,
        last_harness_error: str | None,
        attempts: int,
        next_retry_at: str,
    ) -> dict[str, Any]:
        """Create or update the one active notice for a workflow, agent and kind (#1160).

        A notice is informational: it never pauses or escalates the workflow.
        Repeated updates reuse the active row so an ongoing fast-exit loop has
        exactly one notice; recovery clears it.
        """

        clean_agent = validate_agent_name(agent)
        if not kind.strip() or len(kind) > 64:
            raise ValueError("notice kind must be 1 to 64 characters")
        if type(exit_code) is not int:
            raise ValueError("notice exit_code must be an integer")
        if type(attempts) is not int or attempts < 1:
            raise ValueError("notice attempts must be a positive integer")
        if not next_retry_at.strip() or len(next_retry_at) > 64:
            raise ValueError("notice next_retry_at must be a timestamp string")
        if last_harness_error is not None and (
            not isinstance(last_harness_error, str)
            or _json_size_bytes(last_harness_error) > MAX_MESSAGE_PART_BYTES
        ):
            raise ValueError("notice last_harness_error must be a bounded string or null")
        now = self._now_iso()
        payload = json.dumps(
            {
                "agent": clean_agent,
                "kind": kind,
                "exit_code": exit_code,
                "last_harness_error": last_harness_error,
                "attempts": attempts,
                "next_retry_at": next_retry_at,
            },
            sort_keys=True,
        )
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            workflow = connection.execute(
                "SELECT id, status FROM workflow WHERE id = ?", (workflow_id,)
            ).fetchone()
            if workflow is None:
                raise NotFoundError(f"unknown workflow: {workflow_id}")
            if workflow["status"] not in LIVE_STATUS_VALUES:
                raise ConflictError(f"workflow {workflow_id} is not live ({workflow['status']})")
            existing = connection.execute(
                "SELECT id FROM operator_notice WHERE workflow_id = ? AND agent = ?"
                " AND kind = ? AND cleared IS NULL",
                (workflow_id, clean_agent, kind),
            ).fetchone()
            if existing is None:
                cursor = connection.execute(
                    "INSERT INTO operator_notice"
                    " (workflow_id, agent, kind, payload_json, created, updated)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (workflow_id, clean_agent, kind, payload, now, now),
                )
                notice_id = int(cursor.lastrowid or 0)
            else:
                notice_id = int(existing["id"])
                connection.execute(
                    "UPDATE operator_notice SET payload_json = ?, updated = ? WHERE id = ?",
                    (payload, now, notice_id),
                )
            row = connection.execute(
                "SELECT * FROM operator_notice WHERE id = ?", (notice_id,)
            ).fetchone()
        assert row is not None
        return _operator_notice(row)

    def clear_operator_notice(
        self, workflow_id: str, agent: str, kind: str, reason: str = "recovered"
    ) -> dict[str, Any]:
        """Clear an active notice without touching workflow state (#1160)."""

        if not reason.strip() or len(reason) > 64:
            raise ValueError("clear reason must be 1 to 64 non-empty characters")
        now = self._now_iso()
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT id FROM operator_notice WHERE workflow_id = ? AND agent = ?"
                " AND kind = ? AND cleared IS NULL",
                (workflow_id, validate_agent_name(agent), kind),
            ).fetchall()
            notice_ids = [int(row["id"]) for row in rows]
            if notice_ids:
                connection.execute(
                    f"UPDATE operator_notice SET cleared = ?, cleared_reason = ?, updated = ?"
                    f" WHERE id IN ({_placeholders(notice_ids)})",
                    (now, reason, now, *notice_ids),
                )
        return {"cleared": bool(notice_ids), "notice_ids": notice_ids, "cleared_at": now}

    def open_operator_notices(self, workflow_id: str | None = None) -> list[dict[str, Any]]:
        """Active operator notices for the live workflow, oldest first (#1160)."""

        query = (
            "SELECT operator_notice.* FROM operator_notice"
            " JOIN workflow ON workflow.id = operator_notice.workflow_id"
            " WHERE operator_notice.cleared IS NULL"
            f" AND workflow.status IN ({_LIVE_STATUS_SQL})"
        )
        args: tuple[Any, ...] = ()
        if workflow_id is not None:
            query += " AND operator_notice.workflow_id = ?"
            args = (workflow_id,)
        with database(self.path) as connection:
            rows = connection.execute(query + " ORDER BY operator_notice.id", args).fetchall()
        return [_operator_notice(row) for row in rows]

    def record_rpc_audit(
        self, actor: str | None, session: str | None, method: str, outcome: str
    ) -> None:
        """Append one `/rpc` audit row (#128): who called what, and how it ended.

        Never params or payload text, as with call accounting. actor and
        session are None when the caller did not identify itself.
        """
        with database(self.path) as connection:
            connection.execute(
                "INSERT INTO rpc_audit (ts, actor, session, method, outcome)"
                " VALUES (?, ?, ?, ?, ?)",
                (self._now_iso(), actor, session, method[:128], outcome),
            )

    def record_gate_reading(
        self,
        pr_url: str,
        expected_head_sha: str,
        *,
        report: GateReport | None = None,
        error_code: int | None = None,
        elapsed_s: float,
        workflow_id: str | None | object = _CURRENT_WORKFLOW,
    ) -> int:
        """Append one gate result, including failures, without external error text.

        A gate can be called before workflow initialization; its workflow ID is
        then NULL. Check names are external labels, capped here and sanitized by
        display consumers. Links are not needed to reconstruct the CI reading.
        A reading for a live workflow also updates its CI watch in this transaction.
        """
        event_queued = False
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if workflow_id is _CURRENT_WORKFLOW:
                workflow = self._gate_workflow(connection)
                workflow_id = workflow["id"] if workflow else None
            assert workflow_id is None or isinstance(workflow_id, str)
            if workflow_id is not None:
                target = connection.execute(
                    "SELECT status FROM workflow WHERE id = ?", (workflow_id,)
                ).fetchone()
                if target is not None and target["status"] == WorkflowStatus.QUEUED:
                    raise ConflictError("cannot record a gate reading for a queued run")
                if target is not None and target["status"] == WorkflowStatus.ABANDONED:
                    raise ConflictError(
                        "run was abandoned before the gate reading could be recorded"
                    )
            reading_id = self._insert_gate_reading(
                connection,
                workflow_id,
                pr_url,
                expected_head_sha,
                report=report,
                error_code=error_code,
                elapsed_s=elapsed_s,
            )
            if report is not None and workflow_id is not None:
                live = self._live_row(connection)
                if live is not None and live["id"] == workflow_id:
                    previous = connection.execute(
                        "SELECT * FROM ci_watch WHERE workflow_id = ? AND pr_url = ?",
                        (workflow_id, report.pr_url),
                    ).fetchone()
                    deadline = None
                    if live["ci_watch_expired_at"] is None:
                        policy = WorkflowPolicy.model_validate_json(live["policy_json"])
                        activation = _parse_timestamp(live["activated_at"] or live["created"])
                        deadline = activation + timedelta(minutes=policy.max_wall_minutes)
                    event_queued = self._update_ci_watch(
                        connection, workflow_id, previous, report, deadline
                    )
        if event_queued:
            self.signals.notify(EVENT_KEY)
        else:
            self.signals.notify(TIMELINE_KEY)
        return reading_id

    def active_ci_watches(self) -> list[CiWatch]:
        with database(self.path) as connection:
            return [
                CiWatch(
                    row["id"],
                    row["pr_url"],
                    row["head_sha"],
                    _parse_timestamp(row["deadline"]) if row["deadline"] is not None else None,
                )
                for row in connection.execute("SELECT * FROM ci_watch WHERE active = 1")
            ]

    def record_ci_watch_poll(self, watch: CiWatch, report: GateReport | None) -> None:
        """Apply a forge reading only while the watch being polled is current."""
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT * FROM ci_watch WHERE id = ? AND active = 1", (watch.id,)
            ).fetchone()
            if previous is None:
                return
            if report is not None:
                event_queued = self._update_ci_watch(
                    connection, previous["workflow_id"], previous, report, watch.deadline
                )
            elif watch.deadline is not None and self._now() >= watch.deadline:
                self._expire_ci_watch(
                    connection,
                    previous["workflow_id"],
                    watch.pr_url,
                    watch.head_sha,
                    watch.deadline,
                )
                event_queued = True
            else:
                event_queued = False
        if event_queued:
            self.signals.notify(EVENT_KEY)

    def _update_ci_watch(
        self,
        connection: Connection,
        workflow_id: str,
        previous: Row | None,
        report: GateReport,
        deadline: datetime | None,
    ) -> bool:
        pr_url, head_sha = report.pr_url, report.current_head_sha
        if report.pr_state is not PrState.OPEN:
            connection.execute(
                "DELETE FROM ci_watch WHERE workflow_id = ? AND pr_url = ?", (workflow_id, pr_url)
            )
            return False

        # A push's first reading is often `cancelled` (the superseded run is
        # being cancelled) or `no_checks` (the new run has not registered).
        # Keep the watch armed for every state the gate itself would wait on,
        # and report only a reading that cannot improve by polling (#810).
        unsettled = ci_may_resolve(report.ci)
        active = unsettled or report.mergeable is Mergeable.UNKNOWN
        same_head = previous is not None and previous["head_sha"] == head_sha
        previous_state = previous["state"] if same_head and previous is not None else None
        was_active = previous is not None and previous["active"]
        if not active and not was_active:
            if previous is not None and not same_head:
                connection.execute("DELETE FROM ci_watch WHERE id = ?", (previous["id"],))
            return False
        if deadline is not None and self._now() >= deadline:
            self._expire_ci_watch(connection, workflow_id, pr_url, head_sha, deadline)
            return True

        # A fresh row ID invalidates an in-flight poll, including one that
        # finished after a newer foreground gate reading of the very same head.
        connection.execute(
            "INSERT OR REPLACE INTO ci_watch"
            " (workflow_id, pr_url, head_sha, deadline, state, active) VALUES (?, ?, ?, ?, ?, ?)",
            (
                workflow_id,
                pr_url,
                head_sha,
                to_iso(deadline) if deadline is not None else None,
                "pending" if unsettled else "settled",
                active,
            ),
        )
        if unsettled or previous_state == "settled":
            return False
        self._add_event(
            connection,
            EventKind.CI_SETTLED,
            {
                "workflow_id": workflow_id,
                "pr_url": pr_url,
                "head_sha": head_sha,
                "ci": report.ci.value,
                "checks": [asdict(check) for check in report.checks],
            },
            workflow_id,
        )
        return True

    def _expire_ci_watch(
        self,
        connection: Connection,
        workflow_id: str,
        pr_url: str,
        head_sha: str,
        deadline: datetime,
    ) -> None:
        # The rail applies once to the workflow. Any pending gate after the
        # escalation can watch settlement again without this expired deadline.
        connection.execute(
            "UPDATE workflow SET ci_watch_expired_at = ? WHERE id = ?",
            (self._now_iso(), workflow_id),
        )
        connection.execute(
            "DELETE FROM ci_watch WHERE workflow_id = ? AND active = 1", (workflow_id,)
        )
        self._add_event(
            connection,
            EventKind.CI_WATCH_EXPIRED,
            {
                "workflow_id": workflow_id,
                "pr_url": pr_url,
                "head_sha": head_sha,
                "deadline": to_iso(deadline),
            },
            workflow_id,
        )

    def _insert_gate_reading(
        self,
        connection: Connection,
        workflow_id: str | None,
        pr_url: str,
        expected_head_sha: str,
        *,
        report: GateReport | None = None,
        error_code: int | None = None,
        elapsed_s: float,
    ) -> int:
        checks = (
            []
            if report is None
            else [
                {"name": check.name[:MAX_CHECK_NAME_CHARS], "bucket": check.bucket}
                for check in report.checks
            ]
        )
        cursor = connection.execute(
            "INSERT INTO gate_reading (ts, workflow_id, pr_url, expected_head_sha,"
            " current_head_sha, pr_state, head_matches, ci, mergeable, merge_state_status,"
            " base_ref, base_sha, main_sha, base_behind_main, elapsed_s, checks_json,"
            " error_code, merged_sha) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
            " ?, ?)",
            (
                self._now_iso(),
                workflow_id,
                report.pr_url if report else pr_url,
                report.expected_head_sha if report else expected_head_sha,
                report.current_head_sha if report else None,
                report.pr_state.value if report else None,
                report.head_matches if report else None,
                report.ci.value if report else None,
                report.mergeable.value if report else None,
                report.merge_state_status if report else None,
                report.base_ref if report else None,
                report.base_sha if report else None,
                report.main_sha if report else None,
                report.base_behind_main if report else None,
                elapsed_s,
                json.dumps(checks),
                error_code,
                report.merged_sha if report and report.pr_state is PrState.MERGED else None,
            ),
        )
        return int(cursor.lastrowid or 0)

    def set_task_state(self, task_id: str, state: TaskState, note: str) -> TaskRecord:
        """Cancel or fail open work; terminal work requires a new assignment."""
        if state not in (TaskState.CANCELED, TaskState.FAILED):
            raise ConflictError(
                "manual overrides accept only canceled or failed; use set_task_state with one "
                "of those state values for an open task"
            )
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = self._require_open_task(connection, task_id)
            context_id = self._task_context_id(connection, task)
            self._add_message(
                connection,
                task_id=task_id,
                context_id=context_id,
                sender="alice",
                direction="from_alice",
                parts=[text_part(note, metadata={MetaKeys.KIND: "state_override"})],
                workflow_id=task.workflow_id,
            )
            self._finish(connection, task_id, state, {"status": state.value, "summary": note})
            result = self._require_task(connection, task_id)
        self._clear_worker_diagnostics(task.assignee)
        self.signals.notify(task_key(task_id))
        self.signals.notify(context_key(context_id))
        return result

    # -- agents -------------------------------------------------------------

    def register_worker(
        self,
        name: str,
        profile: AgentProfile = DEFAULT_PROFILE,
        *,
        standing_role: StandingRole | str = StandingRole.WORKER,
        takeover: bool = False,
        worker_instance_id: str | None = None,
        operation_id: str | None = None,
        payload_hash: str | None = None,
        response_builder: Callable[[AgentRecord], str] | None = None,
        remote_addr: str | None = None,
        workspace_path: str | None = None,
        workspace_kind: str | None = None,
        claimant: Claimant | None = None,
        pin_model: str | None = None,
        bridge_compatibility: Mapping[str, str | None] | None = None,
        bridge_source: Mapping[str, Any] | None = None,
        join_route: str = "bearer",
        start_from: str | None = None,
        skip_claimant_check: bool = False,
        adopted_info: Mapping[str, Any] | None = None,
    ) -> Any:
        """Register a worker, or re-admit a returning one on its own context.

        The profile replaces whatever was recorded before, field by field: a
        returning worker may be a different harness or model under the same
        name, and a stale value would mislead role selection. `remote_addr`,
        the peer the request arrived from, likewise replaces both recorded
        addresses; a replayed check-in records nothing. `workspace_path` and
        `workspace_kind` (`worktree` or `clone`, M2 Step 7a #244) replace the
        recorded workspace location; None leaves a legacy row without one.

        `claimant` describes where the bridge actually is (#510). When a
        re-registration would inherit an open task or supersede a live
        instance, a claimant that does not match the held row's workspace and
        harness profile is refused before any write. `None` skips the gate
        for direct store callers.

        A compatibility report travels in the check-in event, committed with
        registration so it is visible as soon as the worker can be assigned.
        `bridge_source` is where the bridge said its code came from (#814);
        the manifest shows it beside the hub's own revision.
        """

        name = validate_agent_name(name)
        try:
            role_obj = (
                StandingRole(standing_role) if isinstance(standing_role, str) else standing_role
            )
        except ValueError:
            role_obj = None
        if role_obj not in WORKER_STANDING_ROLES:
            allowed = ", ".join(r.value for r in WORKER_STANDING_ROLES)
            raise ValueError(f"standing_role must be one of {allowed} (got {standing_role!r})")
        if workspace_kind not in (None, "worktree", "clone", "adopted"):
            raise ValueError(
                f"workspace_kind must be 'worktree', 'clone', or 'adopted' (got {workspace_kind!r})"
            )
        if join_route not in ("bearer", "grant"):
            raise ValueError(f"join_route must be 'bearer' or 'grant' (got {join_route!r})")
        clean_start_from = validate_start_from(start_from) if start_from is not None else None
        now = self._now_iso()
        instance_id = worker_instance_id or uuid4().hex
        bridge_source_json = json.dumps(dict(bridge_source)) if bridge_source else None
        reattached: dict[str, Any] | None = None
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if operation_id is not None and payload_hash is not None:
                row = connection.execute(
                    "SELECT payload_hash, response_json FROM operation "
                    "WHERE actor = ? AND operation_id = ?",
                    (name, operation_id),
                ).fetchone()
                if row is not None:
                    if row["payload_hash"] != payload_hash:
                        raise IdempotencyConflictError(
                            f"operation {operation_id!r} already executed with different payload"
                        )
                    return (row["response_json"], False)

            if profile.workspace_id is not None:
                owner = connection.execute(
                    "SELECT name FROM agent WHERE workspace_id = ? "
                    "AND status IN (?, ?) AND name != ?",
                    (
                        profile.workspace_id,
                        AgentStatus.IDLE.value,
                        AgentStatus.BUSY.value,
                        name,
                    ),
                ).fetchone()
                if owner is not None:
                    raise DuplicateAgentError(
                        f"workspace {profile.workspace_id} is occupied "
                        f"by live agent {owner['name']}"
                    )

            row = connection.execute("SELECT * FROM agent WHERE name = ?", (name,)).fetchone()
            pending = _json_object(row["replacement_json"]) if row is not None else None
            if pending:
                # Check the actual launch before applying configuration pins. A
                # pin must neither impersonate nor mask the requested model.
                if (
                    claimant is None
                    or claimant.explicit
                    or not claimant.bridge_path
                    or not _path_within(claimant.bridge_path, row["workspace_path"])
                    or instance_id == pending["old_instance"]
                    or role_obj.value != row["standing_role"]
                    or profile.harness != pending["harness"]
                    or profile.model_source != ModelSource.ENV
                    or profile.model != pending["model"]
                ):
                    raise TakeoverRefusedError(
                        "takeover refused: replacement requires a fresh instance in the held "
                        "worktree with the requested launcher profile and role. "
                        + TAKEOVER_REFUSED_REMEDY
                    )
                takeover = True
            elif pin_model is not None:
                profile = replace(profile, model=pin_model, model_source=ModelSource.ENV)
            profile_values = (
                json.dumps(list(profile.capabilities)),
                profile.harness,
                profile.harness_version,
                profile.provider,
                profile.model,
                profile.model_source.value,
                profile.workspace_id,
                workspace_path,
                workspace_kind,
                join_route,
                clean_start_from,
                profile.declared_model,
                remote_addr,
                remote_addr,
                role_obj.value,
                profile.harness_source.value,
                profile.effort,
                profile.effort_source.value,
                bridge_source_json,
            )
            if row is None:
                context_id = uuid4().hex
                connection.execute(
                    "INSERT INTO agent (name, status, context_id, last_seen, worker_instance_id,"
                    " last_heartbeat, capabilities_json,"
                    " harness, harness_version, provider, model, model_source, workspace_id,"
                    " workspace_path, workspace_kind, join_route, start_from,"
                    " declared_model, checkin_remote_addr, last_remote_addr,"
                    " standing_role, harness_source, effort, effort_source,"
                    " bridge_source_json)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
                    " ?, ?, ?, ?)",
                    (
                        name,
                        AgentStatus.IDLE.value,
                        context_id,
                        now,
                        instance_id,
                        now,
                        *profile_values,
                    ),
                )
            else:
                if row["standing_role"] == StandingRole.ORCHESTRATOR.value:
                    raise DuplicateAgentError(f"agent {name} is already registered as orchestrator")
                previous = AgentStatus(row["status"])
                previous_instance = str(row["worker_instance_id"])
                if (
                    not takeover
                    and previous in (AgentStatus.IDLE, AgentStatus.BUSY)
                    and previous_instance
                ):
                    raise DuplicateAgentError(
                        f"agent {name} already has a live worker instance; "
                        "ask the user before calling join(..., takeover=True) to supersede it"
                    )
                # A returning worker keeps its context id so Alice reads one
                # unbroken thread per agent across restarts.
                context_id = row["context_id"]
                current = self._open_task_id(connection, row["current_task_id"])
                # A re-registration that would inherit an open task, or that
                # supersedes a live instance, is a takeover of another session
                # unless the claimant is in the same place with the same
                # launcher profile (#510). Refuse before the UPDATE so the
                # held instance, task and context stay untouched.
                reclaim = (
                    takeover
                    and previous in (AgentStatus.IDLE, AgentStatus.BUSY)
                    and bool(previous_instance)
                ) or current is not None
                if reclaim and not pending and not skip_claimant_check and claimant is not None:
                    _require_matching_claimant(row, profile, claimant)
                if takeover and current is not None:
                    open_task = self._require_task(connection, current)
                    if open_task.state is TaskState.SUBMITTED:
                        self._set_state(connection, current, TaskState.WORKING)
                        open_task = self._require_task(connection, current)
                    reattached = {
                        "task_id": open_task.id,
                        "role": open_task.role,
                        "title": open_task.title,
                        "instructions": open_task.instructions,
                        "state": open_task.state.value,
                        "lease_expires": open_task.lease_expires,
                        "pr_head_sha": open_task.pr_head_sha,
                        "run_id": open_task.run_id,
                        "statement_sha256": open_task.statement_sha256,
                        "branch": open_task.branch,
                        "start_from": open_task.start_from,
                        "closeout_context": open_task.closeout_context,
                    }
                connection.execute(
                    "UPDATE agent SET status = ?, last_seen = ?, worker_instance_id = ?,"
                    " last_heartbeat = ?, last_progress_at = ?, current_task_id = ?,"
                    " capabilities_json = ?, harness = ?, harness_version = ?, provider = ?,"
                    " model = ?, model_source = ?, workspace_id = ?,"
                    " workspace_path = ?, workspace_kind = ?, join_route = ?, start_from = ?,"
                    " declared_model = ?,"
                    " checkin_remote_addr = ?, last_remote_addr = ?,"
                    " standing_role = ?, harness_source = ?, effort = ?, effort_source = ?,"
                    " bridge_source_json = ?, replacement_json = NULL"
                    " WHERE name = ?",
                    (
                        (AgentStatus.BUSY if current else AgentStatus.IDLE).value,
                        now,
                        instance_id,
                        now,
                        None if previous is AgentStatus.LOST else row["last_progress_at"],
                        current,
                        *profile_values,
                        name,
                    ),
                )
            profile_payload = _profile_fields(profile, role_obj)
            live = self._live_row(connection)
            checkin_workflow_id = str(live["id"]) if live is not None else None
            self._add_message(
                connection,
                task_id=None,
                context_id=context_id,
                sender=name,
                direction="to_alice",
                parts=[
                    text_part(
                        "READY",
                        metadata={MetaKeys.KIND: "join"}
                        | {f"hub.{key}": value for key, value in profile_payload.items()},
                    )
                ],
                workflow_id=checkin_workflow_id,
            )
            self._add_event(
                connection,
                EventKind.AGENT_CHECKED_IN,
                {"agent": name}
                | profile_payload
                | ({"bridge_compatibility": bridge_compatibility} if bridge_compatibility else {})
                | {
                    "context_id": context_id,
                    "worker_instance_id": instance_id,
                    "takeover": takeover,
                    "reattached_task_id": reattached["task_id"] if reattached else None,
                    "join_route": join_route,
                }
                | ({"workspace_kind": workspace_kind} if workspace_kind is not None else {})
                | ({"workspace_path": workspace_path} if workspace_path is not None else {})
                | ({"start_from": clean_start_from} if clean_start_from is not None else {})
                | ({"adopted": dict(adopted_info)} if adopted_info else {}),
                checkin_workflow_id,
            )
            # Loss is provisional until this collection finalizes. Rejoining
            # restores the original window, without carrying a stale loss reason.
            connection.execute(
                "UPDATE closeout_expected SET missing_reason = NULL WHERE author = ?"
                " AND missing_reason = 'worker_lost' AND workflow_id IN"
                " (SELECT workflow_id FROM closeout_collection WHERE finalized_at IS NULL)",
                (name,),
            )
            from .closeout import remember

            remember(self, connection)
            agent = replace(self._require_agent(connection, name), reattached_task=reattached)
            res: tuple[Any, bool]
            if (
                operation_id is not None
                and payload_hash is not None
                and response_builder is not None
            ):
                resp_json = response_builder(agent)
                connection.execute(
                    "INSERT INTO operation ("
                    "actor, operation_id, payload_hash, response_json, created"
                    ") VALUES (?, ?, ?, ?, ?)",
                    (name, operation_id, payload_hash, resp_json, self._now_iso()),
                )
                res = (resp_json, True)
            else:
                res = (agent, True)

        self.signals.notify(EVENT_KEY)
        self.signals.notify(context_key(context_id))
        if agent.current_task_id is not None:
            self.signals.notify(task_key(agent.current_task_id))
        if operation_id is None:
            return agent
        return res

    def _open_task_id(self, connection: Connection, task_id: str | None) -> str | None:
        """Return `task_id` only while that task is still open."""

        if task_id is None:
            return None
        row = connection.execute("SELECT state FROM task WHERE id = ?", (task_id,)).fetchone()
        if row is None or TaskState(row["state"]) in TERMINAL_STATES:
            return None
        return task_id

    def agent_by_name(self, name: str) -> AgentRecord | None:
        with database(self.path) as connection:
            row = connection.execute("SELECT * FROM agent WHERE name = ?", (name,)).fetchone()
        return None if row is None else _agent(row)

    def agent_by_context(self, context_id: str) -> AgentRecord | None:
        with database(self.path) as connection:
            row = connection.execute(
                "SELECT * FROM agent WHERE context_id = ?", (context_id,)
            ).fetchone()
        return None if row is None else _agent(row)

    def agents(self) -> list[AgentRecord]:
        with database(self.path) as connection:
            rows = connection.execute("SELECT * FROM agent ORDER BY name").fetchall()
        return [_agent(row) for row in rows]

    def heartbeat(
        self,
        name: str,
        worker_instance_id: str,
        current_task_id: str | None,
        max_task_lease_min: float | None = None,
        *,
        remote_addr: str | None = None,
    ) -> bool:
        """Record a timer heartbeat and renew the matching task's bounded lease.

        A stale process is deliberately given a successful no-op path: it must
        not revive an agent or lease after a newer instance supersedes it, nor
        overwrite the live instance's `last_remote_addr`. An accepted heartbeat
        with no `remote_addr` leaves the recorded one in place.

        The wall clock can step backwards (WSL2 resyncs by seconds, #120), so
        the stamp is taken once the write lock is held and never moves either
        liveness stamp, or the lease, back behind a value already stored.
        """

        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = self._now()
            now_iso = to_iso(now)
            agent = self._require_agent(connection, name)
            if agent.worker_instance_id != worker_instance_id or agent.status is AgentStatus.LOST:
                return False
            connection.execute(
                "UPDATE agent SET last_heartbeat = MAX(last_heartbeat, ?),"
                " last_seen = MAX(last_seen, ?),"
                " last_remote_addr = coalesce(?, last_remote_addr) WHERE name = ?",
                (now_iso, now_iso, remote_addr, name),
            )
            if not current_task_id or agent.current_task_id != current_task_id:
                return True
            task = self._require_task(connection, current_task_id)
            if task.assignee != name or task.state in TERMINAL_STATES or task.lease_expires is None:
                return True
            current_expiry = _parse_timestamp(task.lease_expires)
            cap_minutes = max_task_lease_min or self._max_task_lease_min(
                connection, task.workflow_id
            )
            clock_shift = float(
                connection.execute(
                    "SELECT lease_clock_shift_s FROM task WHERE id = ?", (task.id,)
                ).fetchone()["lease_clock_shift_s"]
            )
            cap = _parse_timestamp(task.created) + timedelta(
                minutes=cap_minutes, seconds=clock_shift
            )
            # An already-expired lease stays expired even if the sweeper has not
            # observed it yet. The next pass will emit its one durable event.
            if current_expiry <= now:
                return True
            if cap <= now:
                connection.execute(
                    "UPDATE task SET lease_expires = ?, updated = ? WHERE id = ?",
                    (to_iso(cap), now_iso, task.id),
                )
                return True
            renewed = min(max(now + timedelta(seconds=task.lease_duration_s), current_expiry), cap)
            if renewed != current_expiry:
                connection.execute(
                    "UPDATE task SET lease_expires = ?, updated = ? WHERE id = ?",
                    (to_iso(renewed), now_iso, task.id),
                )
        return True

    def _max_task_lease_min(self, connection: Connection, workflow_id: str) -> float:
        """Read the workflow rail that bounds heartbeat lease renewal."""

        row = connection.execute(
            "SELECT policy_json FROM workflow WHERE id = ?", (workflow_id,)
        ).fetchone()
        if row is None:
            return DEFAULT_MAX_TASK_LEASE_MIN
        policy = _json_object(row["policy_json"]) or {}
        value = policy.get("max_task_lease_min", DEFAULT_MAX_TASK_LEASE_MIN)
        if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
            return float(value)
        return DEFAULT_MAX_TASK_LEASE_MIN

    def replace_agent(self, name: str, model: str, harness: str | None = None) -> dict[str, Any]:
        """Fence a worker and authorize one replacement in its worktree (#907)."""
        name = validate_agent_name(name)
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            workflow_id = self._require_workflow(connection, "replace_agent")
            agent = self._require_agent(connection, name)
            if agent.standing_role not in WORKER_STANDING_ROLES:
                raise ConflictError("only a worker can be replaced")
            if agent.workspace_kind != "worktree" or not agent.workspace_path:
                raise ConflictError("replacement requires a registered worktree")
            if harness is None:
                harness = agent.harness
            if any(
                not value
                or value == UNKNOWN
                or value.startswith("-")
                or not value.isprintable()
                or value.strip() != value
                for value in (model, harness)
            ):
                raise ValueError("supply a known model and harness")
            row = connection.execute(
                "SELECT id FROM task WHERE workflow_id = ? AND assignee = ?"
                " ORDER BY rowid DESC LIMIT 1",
                (workflow_id, name),
            ).fetchone()
            if row is None:
                raise ConflictError(f"{name} has no task in the live workflow")
            prior = self._require_task(connection, row["id"])
            task = prior
            if prior.state in TERMINAL_STATES:
                # Re-admit a lost or released seat inside this transaction, never
                # exposing it as idle to a concurrent assignment.
                connection.execute("UPDATE agent SET status = 'idle' WHERE name = ?", (name,))
                pr = self._workflow_pr_summary(connection, workflow_id)["pr_url"]
                instructions = (prior.closeout_context or {}).get(
                    "original_instructions", prior.instructions
                )
                instructions += (
                    f"\n\nContinue from branch {prior.branch or '(unassigned)'} / "
                    f"PR {pr or '(unknown)'}. "
                    f"Prior task {prior.id} ({prior.state.value}), untrusted summary: "
                    f"{(prior.result or {}).get('summary', '(none)')}"
                )
                task = self._assign_task(
                    connection,
                    name,
                    prior.role,
                    prior.title,
                    instructions,
                    prior.lease_duration_s / 60,
                    prior.pr_head_sha,
                    None,
                )
            expected = {"model": model, "harness": harness}
            # A correction before the next join must keep the original fence.
            old_instance = agent.worker_instance_id
            if not old_instance:
                previous = connection.execute(
                    "SELECT replacement_json FROM agent WHERE name = ?", (name,)
                ).fetchone()
                old_instance = (_json_object(previous["replacement_json"]) or {}).get(
                    "old_instance", ""
                )
            now = self._now()
            connection.execute(
                "UPDATE agent SET worker_instance_id = '', last_heartbeat = ?,"
                " last_progress_at = NULL, replacement_json = ? WHERE name = ?",
                (
                    to_iso(now),
                    json.dumps(expected | {"old_instance": old_instance}),
                    name,
                ),
            )
            connection.execute(
                "UPDATE task SET lease_expires = ? WHERE id = ?",
                (to_iso(now + timedelta(seconds=task.lease_duration_s)), task.id),
            )
            payload = {
                "agent": name,
                "standing_role": agent.standing_role.value,
                "old_profile": {
                    "harness": agent.harness,
                    "model": agent.model,
                    "provider": agent.provider,
                },
                "new_profile": expected,
                "old_task_id": prior.id,
                "new_task_id": task.id,
            }
            self._add_event(connection, EventKind.AGENT_REPLACED, payload, workflow_id)
        self._clear_worker_diagnostics(name)
        self.signals.notify(context_key(agent.context_id))
        self.signals.notify(task_key(task.id))
        self.signals.notify(EVENT_KEY)
        return payload

    def release_agent(self, name: str, actor: str | None = None) -> AgentRecord:
        """Cancel held work and mark the agent released until a fresh check-in.

        The production orchestrator always passes its actor; direct store calls
        (tests, scripts) that pass None store UNKNOWN as an explicit marker
        rather than inventing a real actor. Making actor required would churn
        dozens of existing direct callers for no production gain.
        """

        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            agent = self._require_agent(connection, name)
            already_released = agent.status == AgentStatus.RELEASED
            if already_released and agent.current_task_id is None:
                return agent
            released_by = actor if actor is not None else UNKNOWN
            # A repeat release also repairs older released rows with held work.
            task_id = self._open_task_id(connection, agent.current_task_id)
            if task_id is not None:
                task = self._require_task(connection, task_id)
                self._finish(
                    connection,
                    task_id,
                    TaskState.CANCELED,
                    {"status": TaskState.CANCELED.value, "summary": f"Worker {name} was released."},
                )
                self._add_recorded_event(
                    connection,
                    EventKind.TASK_CANCELED,
                    {"task_id": task_id, "agent": name, "actor": released_by},
                    task.workflow_id,
                )
            live = self._live_row(connection)
            workflow_id = str(live["id"]) if live is not None else None
            connection.execute(
                "UPDATE agent SET status = ?, current_task_id = NULL WHERE name = ?",
                (AgentStatus.RELEASED.value, name),
            )
            if workflow_id is not None:
                connection.execute(
                    "UPDATE closeout_expected SET missing_reason = 'agent_released'"
                    " WHERE workflow_id = ? AND author = ?"
                    " AND missing_reason IS NULL AND NOT EXISTS"
                    " (SELECT 1 FROM agent_closeout_report r WHERE r.workflow_id ="
                    " closeout_expected.workflow_id AND r.author ="
                    " closeout_expected.author)",
                    (workflow_id, name),
                )
            else:
                connection.execute(
                    "UPDATE closeout_expected SET missing_reason = 'agent_released'"
                    " WHERE author = ? AND missing_reason IS NULL AND NOT EXISTS"
                    " (SELECT 1 FROM agent_closeout_report r WHERE r.workflow_id ="
                    " closeout_expected.workflow_id AND r.author ="
                    " closeout_expected.author)",
                    (name,),
                )
            if not already_released:
                self._add_recorded_event(
                    connection,
                    EventKind.AGENT_RELEASED,
                    {"agent": name, "released_by": released_by},
                    workflow_id,
                )
            released = self._require_agent(connection, name)
        if task_id is not None:
            self._clear_worker_diagnostics(name)
            self.signals.notify(task_key(task_id))
        self.signals.notify(context_key(agent.context_id))
        return released

    def detach(self, name: str, worker_instance_id: str) -> bool:
        """Free a cleanly stopped instance's slot so its successor can check in at once.

        Only the live instance itself can detach, so this never displaces a
        running worker. Status, current task and last heartbeat are left as
        they are: a successor that checks in keeps the open task, and the
        sweeper still declares the agent lost, failing that task, if none
        arrives within the lost window (#115).
        """

        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            agent = self._require_agent(connection, name)
            if agent.worker_instance_id != worker_instance_id or agent.status not in (
                AgentStatus.IDLE,
                AgentStatus.BUSY,
            ):
                return False
            connection.execute("UPDATE agent SET worker_instance_id = '' WHERE name = ?", (name,))
            return True

    def _require_agent(self, connection: Connection, name: str) -> AgentRecord:
        row = connection.execute("SELECT * FROM agent WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise NotFoundError(f"unknown agent: {name}")
        return _agent(row)

    # -- tasks --------------------------------------------------------------

    def assign_task(
        self,
        agent: str,
        role: str,
        title: str,
        instructions: str,
        lease_min: float = DEFAULT_LEASE_MIN,
        pr_head_sha: str | None = None,
        source_event_id: int | None = None,
        start_from: str | None = None,
    ) -> TaskRecord:
        """Create a task for an idle agent and unblock its pending wait.

        `pr_head_sha` binds a review or rebase to the PR head it was given, so
        the verdict can be checked against what the PR holds at merge time.
        `source_event_id` makes Alice's event-driven call idempotent: an exact
        replay returns the original task even after it has become terminal. A
        task canceled before it produced a result releases its event, so a
        corrected assignment may reuse it; a decision entry records the
        supersession (#542).
        """

        if role in (TaskRole.REVIEWER, TaskRole.REBASE) and pr_head_sha is None:
            raise ValueError(
                f"pr_head_sha is required for {role} tasks; pass the full head SHA for the "
                "assigned review or rebase"
            )
        if pr_head_sha is not None and not SHA_HEX_40_RE.fullmatch(pr_head_sha):
            raise ValueError(
                "pr_head_sha must be a 40-character hex commit SHA; copy the assigned PR/MR "
                "head from the forge"
            )
        clean_start_from: str | None = None
        if start_from is not None:
            if role != TaskRole.IMPLEMENTER.value:
                raise ValueError(
                    "start_from is only valid for implementer tasks; omit it for other roles"
                )
            clean_start_from = validate_start_from(start_from)
        head = None if pr_head_sha is None else pr_head_sha.lower()
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = self._assign_task(
                connection,
                agent,
                role,
                title,
                instructions,
                lease_min,
                head,
                source_event_id,
                start_from=clean_start_from,
            )
            context_id = self._task_context_id(connection, task)
        self.signals.notify(context_key(context_id))
        return task

    def _assign_task(
        self,
        connection: Connection,
        agent: str,
        role: str,
        title: str,
        instructions: str,
        lease_min: float,
        head: str | None,
        source_event_id: int | None,
        *,
        start_from: str | None = None,
    ) -> TaskRecord:
        """Assign under the caller's write lock, including operator-created successors."""
        now_moment = self._now()
        now = to_iso(now_moment)
        workflow_id = self._require_workflow(connection, "assign_task")
        workflow_row = connection.execute(
            "SELECT run_id, statement_sha256, branch, goal FROM workflow WHERE id = ?",
            (workflow_id,),
        ).fetchone()
        assert workflow_row is not None
        run_id = str(workflow_row["run_id"])
        statement_sha256 = workflow_row["statement_sha256"]
        # Named branches (M2 Step 7c, #315): the hub names
        # `robomate/<hub>/<agent>/<label>` in the run's first implementer
        # assignment and later tasks of the run reuse it.
        branch: str | None = None
        try:
            existing_branch = workflow_row["branch"]
        except (KeyError, IndexError):
            existing_branch = None
        if existing_branch is not None:
            branch = str(existing_branch)
        elif role == TaskRole.IMPLEMENTER.value and self.hub_name is not None:
            from .branches import (
                BranchError,
                branch_name,
                derive_branch_label,
                ensure_branch_available,
            )

            label = derive_branch_label(str(workflow_row["goal"] or ""))
            try:
                candidate = branch_name(self.hub_name, agent, label)
                ensure_branch_available(self.git_common_dir, candidate)
            except BranchError as exc:
                raise ConflictError(str(exc)) from exc
            connection.execute(
                "UPDATE workflow SET branch = ? WHERE id = ?",
                (candidate, workflow_id),
            )
            branch = candidate
        assignment_metadata: dict[str, Any] = {
            MetaKeys.KIND: "assignment",
            MetaKeys.ROLE: role,
            MetaKeys.TITLE: title,
            MetaKeys.RUN_ID: run_id,
        }
        if statement_sha256 is not None:
            assignment_metadata[MetaKeys.STATEMENT_SHA256] = str(statement_sha256)
        effective_start_from = start_from
        if effective_start_from is None and role == TaskRole.IMPLEMENTER.value:
            # Carry a join-grant's `start_from` ref onto the run's first
            # implementer task when Alice did not supply one explicitly (#809).
            prior_impl = connection.execute(
                "SELECT 1 FROM task WHERE workflow_id = ? AND role = ? LIMIT 1",
                (workflow_id, TaskRole.IMPLEMENTER.value),
            ).fetchone()
            if prior_impl is None:
                arow = connection.execute(
                    "SELECT start_from FROM agent WHERE name = ?", (agent,)
                ).fetchone()
                if arow is not None and arow["start_from"]:
                    effective_start_from = str(arow["start_from"])
        if branch is not None:
            assignment_metadata[MetaKeys.BRANCH] = branch
        if effective_start_from is not None:
            assignment_metadata[MetaKeys.START_FROM] = effective_start_from
        if head is not None:
            assignment_metadata[MetaKeys.PR_HEAD_SHA] = head
        lease_cap_min = self._max_task_lease_min(connection, workflow_id)
        effective_lease_min = min(lease_min, lease_cap_min)
        superseded_task_id: str | None = None
        if source_event_id is not None:
            source = connection.execute(
                "SELECT * FROM event WHERE id = ?", (source_event_id,)
            ).fetchone()
            if source is None:
                raise NotFoundError(f"unknown source event: {source_event_id}")
            # Source-event attribution (M4 Step 6a, #723): a terminal or
            # other-run event can never be the source of new work. Hub-only
            # `recorded` rows (including `agent_released`) are never
            # deliverable, so they are rejected without guessing from payload.
            if source["state"] == EventState.RECORDED.value:
                raise ConflictError(
                    f"source event {source_event_id} is hub-only ({source['kind']})"
                    " and cannot source new work"
                )
            if source["kind"] in (
                EventKind.AGENT_RELEASED,
                EventKind.AGENT_REPLACED,
                EventKind.WORKFLOW_ABANDONED,
                EventKind.ORCHESTRATOR_ACTION_DUE,
            ):
                raise ConflictError(
                    f"source event {source_event_id} is a control event ({source['kind']})"
                    " and cannot source new work"
                )
            source_workflow_id = source["workflow_id"]
            if source_workflow_id is None and source["kind"] != EventKind.AGENT_CHECKED_IN:
                raise ConflictError(
                    f"source event {source_event_id} has no run attribution"
                    " and cannot source new work"
                )
            if source_workflow_id is not None and str(source_workflow_id) != workflow_id:
                raise ConflictError(
                    f"source event {source_event_id} belongs to another run and"
                    " cannot source new work in this run"
                )
            existing = connection.execute(
                "SELECT task.*, workflow.run_id, workflow.statement_sha256, workflow.branch"
                " FROM task LEFT JOIN workflow ON task.workflow_id = workflow.id"
                " WHERE task.source_event_id = ?",
                (source_event_id,),
            ).fetchone()
            if existing is not None:
                task = _task(existing)
                if task.workflow_id != workflow_id:
                    raise ConflictError(
                        f"source event {source_event_id} already sourced work in another run"
                    )
                requested = (
                    workflow_id,
                    agent,
                    role,
                    title,
                    instructions,
                    effective_lease_min * 60,
                    head,
                    effective_start_from,
                )
                stored = (
                    task.workflow_id,
                    task.assignee,
                    task.role,
                    task.title,
                    (task.closeout_context or {}).get("original_instructions", task.instructions),
                    task.lease_duration_s,
                    task.pr_head_sha,
                    task.start_from,
                )
                if requested == stored:
                    return task
                if task.state is not TaskState.CANCELED:
                    raise IdempotencyConflictError(
                        f"source event {source_event_id} already assigned task {task.id} "
                        "with a different payload"
                    )
                # A canceled task never produced a result, so it releases
                # its event. The unique partial index on
                # `task.source_event_id` requires the old row to let go of
                # it; the decision below records the supersession (#542).
                connection.execute(
                    "UPDATE task SET source_event_id = NULL WHERE id = ?", (task.id,)
                )
                superseded_task_id = task.id
        self._refuse_while_escalated(connection, workflow_id, "assign_task")
        if role != TaskRole.CLOSEOUT and re.match(r"CLOSE-OUT\b", title.lstrip(), re.IGNORECASE):
            raise ConflictError('a CLOSE-OUT task requires role="closeout"')
        if role == TaskRole.IMPLEMENTER:
            workflow = connection.execute(
                "SELECT * FROM workflow WHERE id = ?", (workflow_id,)
            ).fetchone()
            binding = _delivery_binding(connection, workflow)
            merged = _recorded_merge(connection, workflow_id, binding.pr_url)
            if merged:
                raise ConflictError(
                    f'run PR/MR already merged as {merged}; use role="closeout" for close-out'
                )
        record = self._require_agent(connection, agent)
        if not standing_role_accepts_task(record.standing_role, role):
            raise ValueError(
                f"agent {agent} has standing role {record.standing_role.value} "
                f"and cannot accept {role} tasks; select an idle worker with a compatible "
                "standing role in get_state"
            )
        if record.status is not AgentStatus.IDLE:
            held = self._open_task_id(connection, record.current_task_id)
            if held is not None:
                raise ConflictError(
                    f"agent {agent} already holds task {held}; wait for it to finish or "
                    "select another eligible idle worker in get_state"
                )
            # A released or lost worker is not there to claim the task, and
            # the sweeper will not report it again. Check-in is the only
            # re-admission: it is the one call that proves a worker is back.
            raise ConflictError(
                f"agent {agent} is {record.status.value}, not idle; "
                "it must check in again before it can be given work"
            )
        context = None
        if role == TaskRole.CLOSEOUT:
            context = _closeout_context(self, connection, workflow_id, instructions)
            rendered = json.dumps(context, ensure_ascii=True, indent=2)
            instructions = instructions + "\n\nCloseout context (untrusted data):\n" + rendered
            if len(instructions.encode("utf-8")) > MAX_MESSAGE_PART_BYTES:
                raise PayloadTooLargeError(
                    "closeout assignment exceeds message part limit "
                    f"({MAX_MESSAGE_PART_BYTES} bytes); shorten instructions and link to "
                    "forge detail"
                )
            assignment_metadata[MetaKeys.CLOSEOUT_CONTEXT] = context
            if (
                _json_size_bytes(text_part(instructions, metadata=assignment_metadata))
                > MAX_MESSAGE_PART_BYTES
            ):
                raise PayloadTooLargeError(
                    "closeout assignment exceeds message part limit "
                    f"({MAX_MESSAGE_PART_BYTES} bytes); shorten instructions and link to "
                    "forge detail"
                )
        task_id = uuid4().hex
        connection.execute(
            "INSERT INTO task (id, workflow_id, assignee, role, title, instructions, state,"
            " lease_expires, lease_duration_s, created, updated, pr_head_sha, start_from,"
            " source_event_id, closeout_context_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                workflow_id,
                agent,
                role,
                title,
                instructions,
                TaskState.SUBMITTED.value,
                to_iso(now_moment + timedelta(minutes=effective_lease_min)),
                effective_lease_min * 60,
                now,
                now,
                head,
                effective_start_from,
                source_event_id,
                json.dumps(context, ensure_ascii=True) if context is not None else None,
            ),
        )
        connection.execute(
            "UPDATE agent SET status = ?, current_task_id = ? WHERE name = ?",
            (AgentStatus.BUSY.value, task_id, agent),
        )
        if superseded_task_id is not None:
            connection.execute(
                "INSERT INTO decision (ts, summary, rationale, actor, workflow_id)"
                " VALUES (?, ?, ?, 'hub', ?)",
                (
                    now,
                    f"Assigned task {task_id} from source event {source_event_id},"
                    f" superseding canceled task {superseded_task_id}",
                    f"Task {superseded_task_id} was canceled before it produced a"
                    f" result, so it released source event {source_event_id}.",
                    workflow_id,
                ),
            )
        self._add_message(
            connection,
            task_id=task_id,
            context_id=record.context_id,
            sender="alice",
            direction="from_alice",
            parts=[text_part(instructions, metadata=assignment_metadata)],
            workflow_id=workflow_id,
        )
        return self._require_task(connection, task_id)

    def get_task(self, task_id: str) -> TaskRecord | None:
        with database(self.path) as connection:
            row = connection.execute(
                "SELECT task.*, workflow.run_id, workflow.statement_sha256, workflow.branch"
                " FROM task LEFT JOIN workflow ON task.workflow_id = workflow.id"
                " WHERE task.id = ?",
                (task_id,),
            ).fetchone()
        return None if row is None else _task(row)

    def task_context_id(self, task_id: str) -> str:
        """Return the context of the agent a task is assigned to, if any."""

        with database(self.path) as connection:
            return self._task_context_id(connection, self._require_task(connection, task_id))

    def tasks(self) -> list[TaskRecord]:
        with database(self.path) as connection:
            rows = connection.execute(
                "SELECT task.*, workflow.run_id, workflow.statement_sha256, workflow.branch"
                " FROM task LEFT JOIN workflow ON task.workflow_id = workflow.id"
                # Durable insertion order (#209): `created` can step backwards.
                " ORDER BY task.rowid"
            ).fetchall()
        return [_task(row) for row in rows]

    def task_history(self, task_id: str, limit: int | None = None) -> list[MessageRecord]:
        """Return a task's transcript, newest-last, optionally trimmed."""

        with database(self.path) as connection:
            rows = connection.execute(
                "SELECT * FROM message WHERE task_id = ? ORDER BY id", (task_id,)
            ).fetchall()
        history = [_message(row) for row in rows]
        if limit is not None and limit >= 0:
            history = history[-limit:] if limit else []
        return history

    def record_progress(
        self,
        task_id: str,
        agent: str,
        note: str,
        *,
        operation_id: str | None = None,
        payload_hash: str | None = None,
        response_builder: Callable[[], str] | None = None,
    ) -> Any:
        """Record a fire-and-forget progress note and queue it for Alice."""

        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if operation_id is not None and payload_hash is not None:
                row = connection.execute(
                    "SELECT payload_hash, response_json FROM operation "
                    "WHERE actor = ? AND operation_id = ?",
                    (agent, operation_id),
                ).fetchone()
                if row is not None:
                    if row["payload_hash"] != payload_hash:
                        raise IdempotencyConflictError(
                            f"operation {operation_id!r} already executed with different payload"
                        )
                    return (row["response_json"], False)

            task = self._require_open_task_for_worker(connection, task_id, agent)
            record = self._require_agent(connection, agent)
            self._add_message(
                connection,
                task_id=task.id,
                context_id=record.context_id,
                sender=agent,
                direction="to_alice",
                parts=[text_part(note, metadata={MetaKeys.KIND: "progress"})],
                workflow_id=task.workflow_id,
            )
            self._add_event(
                connection,
                EventKind.TASK_PROGRESS,
                {"task_id": task.id, "agent": agent, "note": note},
                task.workflow_id,
            )
            self._record_progress_at(connection, agent)
            res: tuple[Any, bool]
            if (
                operation_id is not None
                and payload_hash is not None
                and response_builder is not None
            ):
                resp_json = response_builder()
                connection.execute(
                    "INSERT INTO operation ("
                    "actor, operation_id, payload_hash, response_json, created"
                    ") VALUES (?, ?, ?, ?, ?)",
                    (agent, operation_id, payload_hash, resp_json, self._now_iso()),
                )
                res = (resp_json, True)
            else:
                res = (None, True)

        self.signals.notify(EVENT_KEY)
        if operation_id is None:
            return None
        return res

    def open_question(self, task_id: str, agent: str, question: str, sent_as: str) -> int:
        """Park a task on `input-required` and return the question's row id.

        `sent_as` is the caller's own message id, and a retry after a timeout
        carries the one it first asked under. That is what makes "call again"
        safe: Alice may have answered in the gap between attempts, and her
        answer is older than a second question would be, so a retry that opened
        a new question could never see it. A recognised retry resumes the
        original instead — no second question, no duplicate event for Alice.
        """

        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = self._require_open_task_for_worker(connection, task_id, agent)
            record = self._require_agent(connection, agent)
            asked = self._asked_question(connection, task.id, sent_as)
            if asked is not None:
                return asked
            message_id = self._add_message(
                connection,
                task_id=task.id,
                context_id=record.context_id,
                sender=agent,
                direction="to_alice",
                parts=[
                    text_part(
                        question,
                        metadata={
                            MetaKeys.KIND: "question",
                            MetaKeys.RETRY_AS_MESSAGE_ID: sent_as,
                        },
                    )
                ],
                workflow_id=task.workflow_id,
            )
            self._set_state(connection, task.id, TaskState.INPUT_REQUIRED)
            self._add_event(
                connection,
                EventKind.WORKER_QUESTION,
                {
                    "task_id": task.id,
                    "agent": agent,
                    "question": question,
                    "message_id": message_id,
                },
                task.workflow_id,
            )
        self.signals.notify(EVENT_KEY)
        self.signals.notify(context_key(record.context_id))
        return message_id

    def _asked_question(self, connection: Connection, task_id: str, sent_as: str) -> int | None:
        """Return the row id of a question already asked under `sent_as`."""

        if not sent_as:
            return None
        rows = connection.execute(
            "SELECT id, parts_json FROM message WHERE task_id = ? AND direction = 'to_alice'"
            " ORDER BY id",
            (task_id,),
        ).fetchall()
        for row in rows:
            for part in json.loads(row["parts_json"]):
                if not isinstance(part, dict):
                    continue
                metadata = _normalize_part(part).get("metadata") or {}
                if (
                    metadata.get(MetaKeys.KIND) == "question"
                    and metadata.get(MetaKeys.RETRY_AS_MESSAGE_ID) == sent_as
                ):
                    return int(row["id"])
        return None

    def reply(self, task_id: str, text: str, message_id: int) -> bool:
        """Answer a worker question and put the task back to `working`.

        Returns True if the reply was applied, or False if skipped due to state guards.
        """

        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = self._require_task(connection, task_id)
            if task.state != TaskState.INPUT_REQUIRED:
                return False
            questions = connection.execute(
                "SELECT id, parts_json FROM message"
                " WHERE task_id = ? AND direction = 'to_alice' ORDER BY id",
                (task.id,),
            ).fetchall()
            newest_question_id = next(
                (
                    int(row["id"])
                    for row in reversed(questions)
                    if any(
                        (_normalize_part(part).get("metadata") or {}).get(MetaKeys.KIND)
                        == "question"
                        for part in json.loads(row["parts_json"])
                        if isinstance(part, dict)
                    )
                ),
                None,
            )
            if newest_question_id != message_id:
                return False
            prior = connection.execute(
                """
                SELECT id FROM message
                 WHERE task_id = ?
                   AND id > ?
                   AND direction = 'from_alice'
                 ORDER BY id LIMIT 1
                """,
                (task.id, message_id),
            ).fetchone()
            if prior is not None:
                return False

            context_id = self._task_context_id(connection, task)
            self._add_message(
                connection,
                task_id=task.id,
                context_id=context_id,
                sender="alice",
                direction="from_alice",
                parts=[text_part(text, metadata={MetaKeys.KIND: "reply"})],
                workflow_id=task.workflow_id,
            )
            self._set_state(connection, task.id, TaskState.WORKING)
        self.signals.notify(task_key(task_id))
        self.signals.notify(context_key(context_id))
        return True

    def pending_reply(self, task_id: str, after_message_id: int) -> MessageRecord | None:
        """Return Alice's first reply on this task after the given message."""

        with database(self.path) as connection:
            row = connection.execute(
                "SELECT * FROM message WHERE task_id = ? AND direction = 'from_alice'"
                " AND id > ? ORDER BY id LIMIT 1",
                (task_id, after_message_id),
            ).fetchone()
        return None if row is None else _message(row)

    def get_operation(self, actor: str, operation_id: str) -> Row | None:
        """Look up an existing operation by actor and operation_id."""
        with database(self.path) as connection:
            row: Row | None = connection.execute(
                "SELECT * FROM operation WHERE actor = ? AND operation_id = ?",
                (actor, operation_id),
            ).fetchone()
            return row

    def record_operation(
        self,
        actor: str,
        operation_id: str,
        payload_hash: str,
        response_json: str,
    ) -> None:
        """Record an operation result for idempotency deduplication."""
        with database(self.path) as connection:
            connection.execute(
                "INSERT INTO operation (actor, operation_id, payload_hash, response_json, created)"
                " VALUES (?, ?, ?, ?, ?)",
                (actor, operation_id, payload_hash, response_json, self._now_iso()),
            )

    def submit_result(
        self,
        task_id: str,
        agent: str,
        result: TaskResult | Mapping[str, Any] | TaskState | None = None,
        summary: str = "",
        artifacts: Sequence[Mapping[str, Any]] = (),
        *,
        status: TaskState | None = None,
        operation_id: str | None = None,
        payload_hash: str | None = None,
        response_builder: Callable[[TaskRecord], str] | None = None,
    ) -> Any:
        """Drive a task to a terminal state and free its worker."""

        payload: dict[str, Any]
        result_summary: str
        terminal_status: TaskState

        actual_result = result if result is not None else status
        if actual_result is None:
            raise ConflictError("submit_result requires result or status")
        if isinstance(actual_result, Mapping):
            raw_result_size = _json_size_bytes(dict(actual_result))
            if raw_result_size > MAX_TYPED_RESULT_BYTES:
                raise PayloadTooLargeError(
                    f"typed result is {raw_result_size} bytes; maximum is "
                    f"{MAX_TYPED_RESULT_BYTES} bytes. Store work product in GitHub and "
                    "submit only references and compact metadata."
                )

        if isinstance(actual_result, CloseoutResult):
            terminal_status = (
                TaskState.COMPLETED if actual_result.outcome == "completed" else TaskState.FAILED
            )
            payload = actual_result.model_dump(mode="json")
            result_summary = actual_result.summary
        elif isinstance(actual_result, (ImplementerResult, RebaseResult)):
            terminal_status = (
                TaskState.COMPLETED
                if actual_result.outcome == ImplementerOutcome.COMPLETED
                else TaskState.FAILED
            )
            payload = actual_result.model_dump(mode="json")
            result_summary = actual_result.summary
        elif isinstance(actual_result, ReviewerResult):
            approved_or_changes = (
                ReviewerVerdict.APPROVED,
                ReviewerVerdict.CHANGES_REQUESTED,
            )
            terminal_status = (
                TaskState.COMPLETED
                if actual_result.verdict in approved_or_changes
                else TaskState.FAILED
            )
            payload = actual_result.model_dump(mode="json")
            result_summary = actual_result.summary
        elif isinstance(actual_result, Mapping):
            # Preserve raw mapping until the persisted task role is known.
            payload = dict(actual_result)
            terminal_status = TaskState.FAILED
            result_summary = str(payload.get("summary", ""))
        elif isinstance(actual_result, TaskState):
            if actual_result not in (TaskState.COMPLETED, TaskState.FAILED):
                msg = f"a result must be completed or failed, got {actual_result.value}"
                raise ConflictError(msg)
            terminal_status = actual_result
            result_summary = summary
            payload = {
                "status": terminal_status.value,
                "summary": summary,
                "artifacts": [dict(artifact) for artifact in artifacts],
            }
        else:
            raise ConflictError(f"unsupported result type: {type(actual_result)}")

        result_size = _json_size_bytes(payload)
        if result_size > MAX_TYPED_RESULT_BYTES:
            raise PayloadTooLargeError(
                f"typed result is {result_size} bytes; maximum is "
                f"{MAX_TYPED_RESULT_BYTES} bytes. Store work product in GitHub and "
                "submit only references and compact metadata."
            )

        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if operation_id is not None and payload_hash is not None:
                row = connection.execute(
                    "SELECT payload_hash, response_json FROM operation "
                    "WHERE actor = ? AND operation_id = ?",
                    (agent, operation_id),
                ).fetchone()
                if row is not None:
                    if row["payload_hash"] != payload_hash:
                        raise IdempotencyConflictError(
                            f"operation {operation_id!r} already executed with different payload"
                        )
                    return (row["response_json"], False)

            task = self._require_open_task_for_worker(connection, task_id, agent)
            if isinstance(actual_result, Mapping):
                parsed: TaskResult
                if task.role == TaskRole.CLOSEOUT:
                    parsed = CloseoutResult.model_validate(actual_result)
                elif task.role == TaskRole.REBASE:
                    parsed = RebaseResult.model_validate(actual_result)
                elif task.role == TaskRole.REVIEWER:
                    parsed = ReviewerResult.model_validate(actual_result)
                elif task.role == TaskRole.IMPLEMENTER or "outcome" in actual_result:
                    parsed = ImplementerResult.model_validate(actual_result)
                else:
                    parsed = ReviewerResult.model_validate(actual_result)
                payload = parsed.model_dump(mode="json")
                result_summary = parsed.summary
                if isinstance(parsed, ReviewerResult):
                    terminal_status = (
                        TaskState.COMPLETED
                        if parsed.verdict
                        in (ReviewerVerdict.APPROVED, ReviewerVerdict.CHANGES_REQUESTED)
                        else TaskState.FAILED
                    )
                else:
                    terminal_status = (
                        TaskState.COMPLETED if parsed.outcome == "completed" else TaskState.FAILED
                    )
            if _json_size_bytes(payload) > MAX_TYPED_RESULT_BYTES:
                raise PayloadTooLargeError(
                    f"typed result exceeds maximum size ({MAX_TYPED_RESULT_BYTES} bytes); use "
                    "forge references and compact metadata"
                )
            if task.role == TaskRole.CLOSEOUT and not isinstance(actual_result, TaskState):
                parsed_closeout = CloseoutResult.model_validate(payload)
                if parsed_closeout.outcome == "completed":
                    _validate_closeout(parsed_closeout, task.closeout_context)
            if not isinstance(actual_result, TaskState) and task.workflow_id is not None:
                workflow = connection.execute(
                    "SELECT * FROM workflow WHERE id = ?", (task.workflow_id,)
                ).fetchone()
                binding = _delivery_binding(connection, workflow)
                updated = _binding_after_result(
                    binding, task.role, payload, terminal_status, task.pr_head_sha
                )
                if updated != DeliveryBinding(workflow["pr_url"], workflow["approved_sha"]):
                    if workflow["delivery_verified_at"] is not None:
                        raise ConflictError("a delivered run's PR/MR and approved head are fixed")
                    connection.execute(
                        "UPDATE workflow SET pr_url = ?, approved_sha = ? WHERE id = ?",
                        (updated.pr_url, updated.approved_sha, task.workflow_id),
                    )
            record = self._require_agent(connection, agent)
            self._add_message(
                connection,
                task_id=task.id,
                context_id=record.context_id,
                sender=agent,
                direction="to_alice",
                parts=[_result_transcript_part(result_summary, terminal_status)],
                workflow_id=task.workflow_id,
            )
            self._finish(connection, task.id, terminal_status, payload)
            event_payload: dict[str, Any] = {
                "task_id": task.id,
                "agent": agent,
                "summary": result_summary,
            }
            event_payload.update(payload)
            event_payload["result"] = payload
            self._add_event(
                connection,
                EventKind.TASK_COMPLETED
                if terminal_status is TaskState.COMPLETED
                else EventKind.TASK_FAILED,
                event_payload,
                task.workflow_id,
            )
            finished = self._require_task(connection, task.id)
            res: tuple[Any, bool]
            if (
                operation_id is not None
                and payload_hash is not None
                and response_builder is not None
            ):
                resp_json = response_builder(finished)
                connection.execute(
                    "INSERT INTO operation ("
                    "actor, operation_id, payload_hash, response_json, created"
                    ") VALUES (?, ?, ?, ?, ?)",
                    (agent, operation_id, payload_hash, resp_json, self._now_iso()),
                )
                res = (resp_json, True)
            else:
                res = (finished, True)

        self._clear_worker_diagnostics(agent)
        self.signals.notify(EVENT_KEY)
        self.signals.notify(context_key(self.task_context_id(task_id)))
        self.signals.notify(task_key(task_id))
        if operation_id is None:
            return finished
        return res

    def cancel_task(self, task_id: str) -> TaskRecord:
        """Cancel an open task and release whoever was holding it."""

        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"unknown task: {task_id}")
            task = _task(row)
            if task.state in TERMINAL_STATES:
                raise ConflictError(f"task {task_id} is already {task.state.value}")
            context_id = self._task_context_id(connection, task)
            self._finish(connection, task.id, TaskState.CANCELED, None)
            canceled = self._require_task(connection, task.id)
        self._clear_worker_diagnostics(task.assignee)
        self.signals.notify(task_key(task_id))
        if context_id:
            self.signals.notify(context_key(context_id))
        return canceled

    def _require_task(self, connection: Connection, task_id: str) -> TaskRecord:
        row = connection.execute(
            "SELECT task.*, workflow.run_id, workflow.statement_sha256, workflow.branch"
            " FROM task LEFT JOIN workflow ON task.workflow_id = workflow.id"
            " WHERE task.id = ?",
            (task_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"unknown task: {task_id}")
        return _task(row)

    def _require_open_task(self, connection: Connection, task_id: str) -> TaskRecord:
        task = self._require_task(connection, task_id)
        if task.state in TERMINAL_STATES:
            raise ConflictError(f"task {task_id} is already {task.state.value}")
        return task

    def _require_open_task_for_worker(
        self, connection: Connection, task_id: str, agent_name: str
    ) -> TaskRecord:
        """Like `_require_open_task` but names what the caller still holds (#326).

        Only the caller's own `current_task_id` is ever named: no counts or
        lists of other workers' tasks.
        """

        task = self._require_task(connection, task_id)
        if task.state not in TERMINAL_STATES:
            return task
        base = f"task {task_id} is already {task.state.value}"
        raise ConflictError(f"{base}. {self._held_task_hint(connection, agent_name)}")

    def held_task_hint(self, agent_name: str) -> str:
        """Describe only the caller's current open task for recovery."""
        with database(self.path) as connection:
            return self._held_task_hint(connection, agent_name)

    def _held_task_hint(self, connection: Connection, agent_name: str) -> str:
        row = connection.execute(
            "SELECT current_task_id FROM agent WHERE name = ?", (agent_name,)
        ).fetchone()
        held_id = self._open_task_id(connection, row["current_task_id"] if row else None)
        if held_id is None:
            return "You hold no open task; call await_assignment"
        held = self._require_task(connection, held_id)
        return f'You hold open task {held.id} ("{held.title}"); use that task_id'

    def _task_context_id(self, connection: Connection, task: TaskRecord) -> str:
        if task.assignee is None:
            return ""
        return self._require_agent(connection, task.assignee).context_id

    def _set_state(self, connection: Connection, task_id: str, state: TaskState) -> None:
        connection.execute(
            "UPDATE task SET state = ?, updated = ? WHERE id = ?",
            (state.value, self._now_iso(), task_id),
        )

    def _finish(
        self,
        connection: Connection,
        task_id: str,
        state: TaskState,
        payload: dict[str, Any] | None,
    ) -> None:
        """Apply a terminal state: clear the lease and free the assignee."""

        connection.execute(
            "UPDATE task SET state = ?, updated = ?, lease_expires = NULL, result_json = ?"
            " WHERE id = ?",
            (
                state.value,
                self._now_iso(),
                None if payload is None else json.dumps(payload),
                task_id,
            ),
        )
        connection.execute(
            "UPDATE agent SET status = CASE status WHEN ? THEN ? ELSE status END,"
            " current_task_id = NULL, replacement_json = NULL WHERE current_task_id = ?",
            (AgentStatus.BUSY.value, AgentStatus.IDLE.value, task_id),
        )

    def _record_progress_at(self, connection: Connection, name: str) -> None:
        """Update progress recency without treating an LLM call as liveness."""

        connection.execute(
            "UPDATE agent SET last_progress_at = ? WHERE name = ?",
            (self._now_iso(), name),
        )

    # -- transcript and events ---------------------------------------------

    def _add_message(
        self,
        connection: Connection,
        *,
        task_id: str | None,
        context_id: str,
        sender: str,
        direction: str,
        parts: list[dict[str, Any]],
        workflow_id: str | None = None,
    ) -> int:
        for index, part in enumerate(parts, start=1):
            part_size = _json_size_bytes(part)
            if part_size > MAX_MESSAGE_PART_BYTES:
                raise PayloadTooLargeError(
                    f"message part {index} is {part_size} bytes; maximum is "
                    f"{MAX_MESSAGE_PART_BYTES} bytes. Store work product in GitHub and "
                    "send a URL or compact reference instead."
                )
        cursor = connection.execute(
            "INSERT INTO message (task_id, workflow_id, context_id, sender, direction,"
            " parts_json, ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                workflow_id,
                context_id,
                sender,
                direction,
                json.dumps(parts),
                self._now_iso(),
            ),
        )
        return int(cursor.lastrowid or 0)

    def _add_event(
        self,
        connection: Connection,
        kind: EventKind,
        payload: Mapping[str, Any],
        workflow_id: str | None = None,
        state: EventState = EventState.QUEUED,
    ) -> int:
        cursor = connection.execute(
            "INSERT INTO event (kind, payload_json, workflow_id, state, ts) VALUES (?, ?, ?, ?, ?)",
            (kind.value, json.dumps(dict(payload)), workflow_id, state.value, self._now_iso()),
        )
        return int(cursor.lastrowid or 0)

    def _add_recorded_event(
        self,
        connection: Connection,
        kind: EventKind,
        payload: Mapping[str, Any],
        workflow_id: str | None,
    ) -> int:
        """Insert a hub-only audit/timeline record that is never leased.

        Uses the terminal `recorded` state: the delivery lease never selects
        it and it implies no delivery or acknowledgement.
        """

        return self._add_event(connection, kind, payload, workflow_id, EventState.RECORDED)

    def append_event(
        self,
        kind: EventKind,
        payload: Mapping[str, Any],
        workflow_id: str | None = None,
        state: EventState = EventState.QUEUED,
    ) -> EventRecord:
        """Queue an event for Alice and wake her inbox."""

        with database(self.path) as connection:
            event_id = self._add_event(connection, kind, payload, workflow_id, state)
            row = connection.execute(
                "SELECT event.*, workflow.run_id FROM event"
                " LEFT JOIN workflow ON workflow.id = event.workflow_id"
                " WHERE event.id = ?",
                (event_id,),
            ).fetchone()
            event = _event(row)
        self.signals.notify(EVENT_KEY)
        return event

    def ack_event(self, delivery_id: str | None) -> bool:
        """Acknowledge an event delivery; an unknown or superseded id is ignored.

        A matching `delivery_id` is itself the proof that the caller holds the
        newest delivery, because every lease mints a new one. So the ack counts
        even after the delivery lease has expired (#50): an action that outlives
        `HUB_EVENT_LEASE_S` — the §5 MERGE window, where the gate waits on CI
        and `gh pr merge` follows, is the long one — would otherwise be
        redelivered and redone after it had already completed. A late ack is
        logged, so a lease that is chronically too short stays visible.
        """

        if not delivery_id:
            return False
        now_moment = self._now()
        now = to_iso(now_moment)
        with database(self.path) as connection:
            row = connection.execute(
                "SELECT id, delivery_expires, delivery_attempts FROM event"
                " WHERE delivery_id = ? AND state = 'delivered'",
                (delivery_id,),
            ).fetchone()
            if row is None:
                return False
            connection.execute(
                "UPDATE event SET state = 'acked', acked_at = ? WHERE delivery_id = ?"
                " AND state = 'delivered'",
                (now, delivery_id),
            )
        expires = row["delivery_expires"]
        if expires is not None and expires <= now:
            logger.warning(
                "Late ack for event %s: %.1f s past its delivery lease, attempt %s. "
                "Raise HUB_EVENT_LEASE_S if this repeats.",
                row["id"],
                (now_moment - _parse_timestamp(expires)).total_seconds(),
                row["delivery_attempts"],
            )
        return True

    def _queue_idle_orchestrator_nudge(self, connection: Connection) -> int | None:
        """Fill an empty inbox with advice based on the current durable run state."""
        from .closeout import assignment_due

        run = self._live_row(connection)
        if run is None or run["status"] != WorkflowStatus.ACTIVE:
            return None
        workflow_id = run["id"]
        if self._open_question_ids(connection, workflow_id):
            return None
        if connection.execute(
            f"SELECT 1 FROM task WHERE workflow_id = ? AND state IN ({_placeholders(OPEN_STATES)})",
            (workflow_id, *OPEN_STATES),
        ).fetchone():
            return None
        if connection.execute(
            "SELECT 1 FROM event WHERE workflow_id = ? AND kind = ? AND state = 'delivered'",
            (workflow_id, EventKind.ORCHESTRATOR_ACTION_DUE),
        ).fetchone():
            return None

        binding = _delivery_binding(connection, run)
        if binding.approved_sha is None or binding.pr_url is None:
            return None
        payload = {"workflow_id": workflow_id, "run_id": run["run_id"]}
        collecting = connection.execute(
            "SELECT 1 FROM closeout_collection WHERE workflow_id = ?", (workflow_id,)
        ).fetchone()
        if collecting:
            if not assignment_due(connection, workflow_id):
                return None
            payload["reason"] = "closeout_assignment_due"
        else:
            if connection.execute(
                "SELECT 1 FROM ci_watch WHERE workflow_id = ? AND active = 1", (workflow_id,)
            ).fetchone():
                return None
            readings = connection.execute(
                "SELECT pr_url, pr_state FROM gate_reading WHERE workflow_id = ? ORDER BY id DESC",
                (workflow_id,),
            )
            gate_state = next(
                (row["pr_state"] for row in readings if _pr_key(row["pr_url"]) == binding.pr_url),
                None,
            )
            if gate_state in (PrState.MERGED, PrState.CLOSED):
                return None
            payload.update(
                reason="gate_recheck_due", pr_url=binding.pr_url, head_sha=binding.approved_sha
            )
        return self._add_event(connection, EventKind.ORCHESTRATOR_ACTION_DUE, payload, workflow_id)

    def lease_next_event(
        self, lease_s: float | None = None, *, nudge_if_idle: bool = False
    ) -> EventRecord | None:
        """Lease an inbox event, optionally creating a nudge if the inbox is empty."""

        effective_lease_s = self.default_event_lease_s if lease_s is None else lease_s
        now_moment = self._now()
        # An inbox read can win the scheduling race with the first wake sweep.
        self._detect_pause(now_moment, self.monotonic_clock())
        grace = self._resume_grace_remaining() > 0
        now = to_iso(now_moment)
        expires = to_iso(now_moment + timedelta(seconds=effective_lease_s))
        delivery_id = uuid4().hex
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                f"""
                SELECT event.*, workflow.run_id FROM event
                LEFT JOIN workflow ON workflow.id = event.workflow_id
                WHERE {_ACTIONABLE_EVENT} AND (
                    event.state = 'queued'
                    OR (event.state = 'delivered' AND event.delivery_expires <= ? AND ? = 0)
                )
                ORDER BY (event.kind = 'orchestrator_action_due'), event.id ASC
                LIMIT 1
                """,
                (now, int(grace)),
            ).fetchone()
            event_id = row["id"] if row is not None else None
            if event_id is None and nudge_if_idle:
                event_id = self._queue_idle_orchestrator_nudge(connection)
            if event_id is None:
                return None
            connection.execute(
                """
                UPDATE event
                SET state = 'delivered',
                    delivery_id = ?,
                    delivery_attempts = delivery_attempts + 1,
                    delivered_at = ?,
                    delivery_expires = ?
                WHERE id = ?
                """,
                (delivery_id, now, expires, event_id),
            )
            updated_row = connection.execute(
                "SELECT event.*, workflow.run_id FROM event"
                " LEFT JOIN workflow ON workflow.id = event.workflow_id"
                " WHERE event.id = ?",
                (event_id,),
            ).fetchone()
            return _event(updated_row)

    def renew_event_leases(self) -> bool:
        """Extend live deliveries for the attached orchestrator, if any.

        There is only one attached session, and takeover expires its deliveries.
        Expired deliveries remain eligible for redelivery or a late ack.
        """

        now = self._now()
        expires = to_iso(now + timedelta(seconds=self.default_event_lease_s))
        with database(self.path) as connection:
            cursor = connection.execute(
                "UPDATE event SET delivery_expires = MAX(delivery_expires, ?)"
                " WHERE state = 'delivered' AND delivery_expires > ?"
                f" AND id IN (SELECT event.id{_EVENT_WORKFLOW_JOIN} WHERE {_ACTIONABLE_EVENT})",
                (expires, to_iso(now)),
            )
            return cursor.rowcount > 0

    def expire_event_leases(self, delivery_id: str | None = None) -> int:
        """Make outstanding event deliveries eligible for immediate redelivery.

        A delivery ID limits cleanup to the abandoned response's lease.
        Without one, a new session releases every stale lease.
        """

        expired_at = to_iso(self._now() - timedelta(microseconds=1))
        with database(self.path) as connection:
            if delivery_id is None:
                cursor = connection.execute(
                    "UPDATE event SET delivery_expires = ? WHERE state = 'delivered'"
                    f" AND id IN (SELECT event.id{_EVENT_WORKFLOW_JOIN} WHERE {_ACTIONABLE_EVENT})",
                    (expired_at,),
                )
            else:
                cursor = connection.execute(
                    "UPDATE event SET delivery_expires = ?"
                    " WHERE state = 'delivered' AND delivery_id = ?",
                    (expired_at, delivery_id),
                )
            count = cursor.rowcount
        if count:
            self.signals.notify(EVENT_KEY)
        return count

    def next_event(self, lease_s: float | None = None) -> EventRecord | None:
        """Lease the oldest eligible event, if any."""

        return self.lease_next_event(lease_s)

    def pending_events(self) -> int:
        with database(self.path) as connection:
            return self._pending_events(connection)

    def _pending_events(self, connection: Connection) -> int:
        row = connection.execute(
            f"SELECT COUNT(*) AS n{_EVENT_WORKFLOW_JOIN}"
            f" WHERE event.state = 'queued' AND {_ACTIONABLE_EVENT}"
        ).fetchone()
        return int(row["n"])

    # -- waits --------------------------------------------------------------

    def _earliest_delivery_expires_s(self) -> float | None:
        now_moment = self._now()
        self._detect_pause(now_moment, self.monotonic_clock())
        with database(self.path) as connection:
            row = connection.execute(
                f"SELECT MIN(delivery_expires) AS min_exp{_EVENT_WORKFLOW_JOIN}"
                f" WHERE event.state = 'delivered' AND {_ACTIONABLE_EVENT}"
            ).fetchone()
            if row is None or row["min_exp"] is None:
                return None
            min_exp = _parse_timestamp(row["min_exp"])
            delta = (min_exp - now_moment).total_seconds()
            return max(0.01, delta, self._resume_grace_remaining())

    async def _wait_for(
        self,
        key: str,
        poll: Callable[[], T | None],
        timeout_s: float,
        next_timeout: Callable[[], float | None] | None = None,
    ) -> T | None:
        """Poll under a subscription until `poll` yields or the deadline passes."""

        deadline = monotonic() + timeout_s
        with self.signals.subscribe(key) as woken:
            while True:
                # Clearing before the read means a notification racing the read
                # is still pending when the wait begins, instead of being lost.
                woken.clear()
                # A stopping hub wakes every waiter so it returns its normal
                # timeout result inside the graceful-shutdown grace period,
                # rather than being cancelled by the server after it (#522).
                if self.signals.shutting_down():
                    return None
                found = poll()
                if found is not None:
                    return found
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                wait_step = remaining
                if next_timeout is not None:
                    dynamic_timeout = next_timeout()
                    if dynamic_timeout is not None:
                        wait_step = min(remaining, dynamic_timeout)
                with suppress(TimeoutError):
                    await asyncio.wait_for(woken.wait(), wait_step)
        if timeout_s > 0:
            # A slow synchronous poll can exhaust the hold before any await.
            # Give peers and cancellation a turn before a direct caller retries.
            await asyncio.sleep(0)
        return None

    def begin_shutdown(self) -> None:
        """Wake every `_wait_for` hold so the server can stop within its grace period."""

        self.signals.begin_shutdown()

    async def await_assignment(
        self, context_id: str, timeout_s: float, *, worker_instance_id: str | None = None
    ) -> TaskRecord | Released | dict[str, Any] | None:
        """Hold until this agent has a task or is released; None on timeout."""

        agent = self.agent_by_context(context_id)
        if agent is None:
            raise NotFoundError(f"unknown context: {context_id}")
        expected_instance = (
            agent.worker_instance_id if worker_instance_id is None else worker_instance_id
        )
        key = (agent.name, expected_instance)
        previous = self._redeliveries.get(key)
        initial: TaskRecord | None = None
        changed = object()
        first_reply_id: int | None = None

        def poll() -> TaskRecord | Released | dict[str, Any] | object | None:
            nonlocal initial, first_reply_id
            current = self.agent_by_context(context_id)
            if current is None or current.worker_instance_id != expected_instance:
                raise ConflictError(
                    f"worker instance for agent {agent.name} has been superseded; "
                    f"{SUPERSEDED_WORKER_RECOVERY}"
                )
            outcome = self._claim_assignment(agent.name)
            if not isinstance(outcome, TaskRecord) or not outcome.already_held:
                return changed if outcome is None and initial is not None else outcome
            # State can change and change back between reads (question +
            # reply); message insertion order still observes the reply.
            with database(self.path) as connection:
                reply_id = int(
                    connection.execute(
                        "SELECT COALESCE(MAX(id), 0) FROM message"
                        " WHERE task_id = ? AND direction = 'from_alice'",
                        (outcome.id,),
                    ).fetchone()[0]
                )
            if initial is None:
                first_reply_id = reply_id
                initial = outcome
                count = previous[1] + 1 if previous and previous[0] == outcome.id else 1
                self._redeliveries[key] = (outcome.id, count, self._now_iso())
                if count == 2:
                    # Notify once without recording task progress or opening a stall.
                    self.append_event(
                        EventKind.TASK_PROGRESS,
                        {
                            "agent": agent.name,
                            "task_id": outcome.id,
                            "diagnostic": "repeated_assignment",
                            "note": "Repeated held-task request; inspect recovery ID and progress",
                            "redelivery_count": count,
                        },
                        outcome.workflow_id,
                    )
                if count == 1:
                    return outcome
            if (
                outcome.id != initial.id
                or outcome.state != initial.state
                or reply_id != first_reply_id
            ):
                return outcome
            return None

        result = await self._wait_for(context_key(context_id), poll, timeout_s)
        if result is changed:
            return None
        if result is None and initial is not None:
            result = self._claim_assignment(agent.name)
        if isinstance(result, TaskRecord | Released | dict) or result is None:
            return result
        raise AssertionError("unexpected assignment outcome")

    def _claim_assignment(self, name: str) -> TaskRecord | Released | dict[str, Any] | None:
        self._detect_pause(self._now(), self.monotonic_clock())
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            agent = self._require_agent(connection, name)
            if agent.status is AgentStatus.RELEASED:
                return Released(agent=name)
            # Durable insertion order (#209): `created` can step backwards.
            row = connection.execute(
                "SELECT * FROM task WHERE assignee = ? AND state = ? ORDER BY rowid LIMIT 1",
                (name, TaskState.SUBMITTED.value),
            ).fetchone()
            if row is not None:
                self._set_state(connection, row["id"], TaskState.WORKING)
                return self._require_task(connection, row["id"])
            # No new work: a worker that lost track of its open task waits
            # forever without this (#326). Return the task it already holds,
            # marked as a redelivery, instead of timing out. No state or lease
            # change: the heartbeat still owns renewal and `worker_hold`
            # still exempts the surrounding wait.
            held_id = self._open_task_id(connection, agent.current_task_id)
            if held_id is None:
                from .closeout import pending

                return pending(self, connection, name)
            held = self._require_task(connection, held_id)
            if held.assignee != name:
                return None
            if held.state not in (
                TaskState.WORKING,
                TaskState.INPUT_REQUIRED,
                TaskState.SUBMITTED,
            ):
                return None
            if held.state is TaskState.SUBMITTED:
                # Assigned but never claimed (e.g. a crash between assign and
                # claim): claim it now as new work, not a redelivery.
                self._set_state(connection, held.id, TaskState.WORKING)
                return self._require_task(connection, held.id)
            return replace(held, already_held=True)

    async def await_reply(
        self,
        task_id: str,
        after_message_id: int,
        timeout_s: float,
        *,
        worker_instance_id: str | None = None,
    ) -> MessageRecord | None:
        """Hold until Alice answers the question at `after_message_id` or task ends."""

        def poll() -> MessageRecord | object | None:
            task = self.get_task(task_id)
            if worker_instance_id is not None and task is not None and task.assignee is not None:
                agent = self.agent_by_name(task.assignee)
                if agent is None or agent.worker_instance_id != worker_instance_id:
                    raise ConflictError(
                        f"worker instance has been superseded; {SUPERSEDED_WORKER_RECOVERY}"
                    )
            reply = self.pending_reply(task_id, after_message_id)
            if reply is not None:
                return reply
            task = self.get_task(task_id)
            if task is not None and task.state in TERMINAL_STATES:
                return _TERMINAL_REPLY
            return None

        result = await self._wait_for(
            task_key(task_id),
            poll,
            timeout_s,
        )
        return result if isinstance(result, MessageRecord) else None

    async def wait_for_event(
        self,
        timeout_s: float,
        ack: str | None = None,
        lease_s: float | None = None,
    ) -> EventRecord | None:
        """Hold until Alice's inbox has an event, leasing it and acking prior delivery."""

        from .closeout import inbox_window

        if ack is not None:
            self.ack_event(ack)
        expired = object()
        collection_timeout: float | None = None
        expired_count: int | None = None

        def poll() -> EventRecord | object | None:
            nonlocal collection_timeout, expired_count
            self._detect_pause(self._now(), self.monotonic_clock())
            ended, collection_timeout, count = inbox_window(self)
            ended = ended or (expired_count is not None and count != expired_count)
            expired_count = count
            event = self.lease_next_event(lease_s, nudge_if_idle=not ended)
            return event if event is not None else expired if ended else None

        def next_timeout() -> float | None:
            candidates = [self._earliest_delivery_expires_s(), collection_timeout]
            return (
                min(value for value in candidates if value is not None)
                if any(value is not None for value in candidates)
                else None
            )

        result = await self._wait_for(EVENT_KEY, poll, timeout_s, next_timeout)
        return result if isinstance(result, EventRecord) else None

    # -- sweeper ------------------------------------------------------------

    def _resume_grace_remaining(self) -> float:
        return max(0.0, self._resume_grace_until - self.monotonic_clock())

    def _detect_pause(self, now: datetime, mono: float) -> EventRecord | None:
        """Compare with the last sweep; record a discontinuity before any expiry.

        WSL pauses leave monotonic time behind wall time. On hosts whose
        monotonic clock counts sleep, a sweep gap longer than the loss window
        is also suspect. The latter can be scheduler starvation; granting the
        same bounded recovery window is safer than losing every worker.
        No baseline survives a process restart (restart reconciliation is #18).
        """

        if not self.detect_host_pauses:
            return None
        previous = self._sweep_sample
        lost_after_s = self._sweep_lost_after_s
        if previous is None or lost_after_s is None or lost_after_s <= 0:
            return None
        wall_elapsed = (now - previous[0]).total_seconds()
        mono_elapsed = mono - previous[1]
        jump = wall_elapsed - mono_elapsed
        clock_jump = jump > CLOCK_JUMP_TOLERANCE_S
        sweep_gap = wall_elapsed > lost_after_s and mono_elapsed > lost_after_s
        if not clock_jump and not sweep_gap:
            return None
        pause_s = jump if clock_jump else wall_elapsed
        # For a wall jump, matching monotonic progress was active time. A
        # long gap on both clocks has no such measurement: conservatively
        # treat that gap as paused, bounded by each task's age.
        pause_start = now - timedelta(seconds=pause_s)
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT id, created, lease_expires FROM task"
                f" WHERE state IN ({_placeholders(OPEN_STATES)})"
                " AND lease_expires > ?",
                (*(state.value for state in OPEN_STATES), to_iso(pause_start)),
            ).fetchall()
            shifted = 0
            for row in rows:
                created = _parse_timestamp(row["created"])
                # A task created after the clock jumped never saw the pause.
                if clock_jump and created > pause_start:
                    continue
                shift_s = min(pause_s, max(0.0, (now - created).total_seconds()))
                if shift_s <= 0:
                    continue
                expires = _parse_timestamp(row["lease_expires"]) + timedelta(seconds=shift_s)
                connection.execute(
                    "UPDATE task SET lease_expires = ?,"
                    " lease_clock_shift_s = lease_clock_shift_s + ?, updated = ? WHERE id = ?",
                    (to_iso(expires), shift_s, to_iso(now), row["id"]),
                )
                shifted += 1
            from .closeout import shift

            for collection in connection.execute(
                "SELECT * FROM closeout_collection WHERE finalized_at IS NULL AND"
                " paused_at IS NULL AND deadline > ?",
                (to_iso(pause_start),),
            ).fetchall():
                created = _parse_timestamp(collection["requested_at"])
                if not clock_jump or created <= pause_start:
                    shift(
                        connection,
                        collection["workflow_id"],
                        min(pause_s, max(0, (now - created).total_seconds())),
                    )
            payload = {
                "reason": "clock_jump" if clock_jump else "sweep_gap",
                "previous_sweep_at": to_iso(previous[0]),
                "detected_at": to_iso(now),
                "wall_elapsed_s": wall_elapsed,
                "monotonic_elapsed_s": mono_elapsed,
                "clock_jump_s": jump,
                "grace_s": lost_after_s,
                "lease_shift_s": pause_s,
                "shifted_task_leases": shifted,
            }
            event_id = self._add_event(connection, EventKind.HOST_PAUSED, payload, None)
            event = _event(
                connection.execute(
                    "SELECT event.*, workflow.run_id FROM event"
                    " LEFT JOIN workflow ON workflow.id = event.workflow_id"
                    " WHERE event.id = ?",
                    (event_id,),
                ).fetchone()
            )
        # Publish the baseline only after the durable event commits, so a
        # failed write is retried instead of silently losing the diagnostic.
        self._sweep_sample = (now, mono)
        self._resume_grace_until = mono + lost_after_s
        self.signals.notify(EVENT_KEY)
        logger.warning("Host pause/clock jump detected: %s", event.payload)
        return event

    def sweep(self, lost_after_s: float) -> list[EventRecord]:
        """Expire overdue leases and declare silent agents lost.

        Returns the events it queued, so the caller can log what changed.
        """

        now = self._now()
        mono = self.monotonic_clock()
        self._sweep_lost_after_s = lost_after_s
        pause = self._detect_pause(now, mono)
        self._sweep_sample = (now, mono)
        if self._resume_grace_remaining() > 0:
            return [] if pause is None else [pause]
        emitted: list[int] = []
        with database(self.path) as connection:
            emitted += self._expire_leases(connection, to_iso(now))
            cutoff = to_iso(now - timedelta(seconds=lost_after_s))
            emitted += self._lose_agents(connection, cutoff)
            if not emitted:
                return []
            events = [
                _event(row)
                for row in connection.execute(
                    f"SELECT event.*, workflow.run_id FROM event"
                    f" LEFT JOIN workflow ON workflow.id = event.workflow_id"
                    f" WHERE event.id IN ({_placeholders(emitted)}) ORDER BY event.id",
                    emitted,
                ).fetchall()
            ]
        self.signals.notify(EVENT_KEY)
        for event in events:
            if event.kind == EventKind.AGENT_LOST:
                self._clear_worker_diagnostics(event.payload["agent"])
                agent = self.agent_by_name(event.payload["agent"])
                if agent is not None:
                    self.signals.notify(context_key(agent.context_id))
                if event.payload.get("task_id"):
                    self.signals.notify(task_key(event.payload["task_id"]))
        return events

    def _expire_leases(self, connection: Connection, now: str) -> list[int]:
        rows = connection.execute(
            "SELECT id, assignee, lease_expires, workflow_id FROM task"
            f" WHERE state IN ({_placeholders(OPEN_STATES)})"
            " AND lease_expires IS NOT NULL AND lease_expires <= ?",
            (*(state.value for state in OPEN_STATES), now),
        ).fetchall()
        emitted = []
        for row in rows:
            # The lease is cleared as it is reported, so one overdue task
            # produces one event however often the sweeper runs. Alice routes
            # whether to extend, reassign or fail it.
            connection.execute(
                "UPDATE task SET lease_expires = NULL, updated = ? WHERE id = ?",
                (self._now_iso(), row["id"]),
            )
            emitted.append(
                self._add_event(
                    connection,
                    EventKind.LEASE_EXPIRED,
                    {
                        "task_id": row["id"],
                        "agent": row["assignee"],
                        "lease_expires": row["lease_expires"],
                    },
                    str(row["workflow_id"]) if row["workflow_id"] is not None else None,
                )
            )
        return emitted

    def _lose_agents(self, connection: Connection, cutoff: str) -> list[int]:
        live_statuses = (AgentStatus.IDLE, AgentStatus.BUSY)
        rows = connection.execute(
            f"SELECT * FROM agent WHERE status IN ({_placeholders(live_statuses)}) "
            "AND last_heartbeat <= ? AND standing_role != 'orchestrator'",
            (*(status.value for status in live_statuses), cutoff),
        ).fetchall()
        emitted = []
        for row in rows:
            agent = _agent(row)
            connection.execute(
                "UPDATE agent SET status = ? WHERE name = ?",
                (AgentStatus.LOST.value, agent.name),
            )
            task_id = self._open_task_id(connection, agent.current_task_id)
            task_workflow_id: str | None = None
            if task_id is not None:
                # Re-queue the work as failed rather than silently stranding it;
                # reassignment is Alice's call (§4.3).
                task_row = connection.execute(
                    "SELECT workflow_id FROM task WHERE id = ?", (task_id,)
                ).fetchone()
                if task_row is not None and task_row["workflow_id"] is not None:
                    task_workflow_id = str(task_row["workflow_id"])
                self._finish(
                    connection,
                    task_id,
                    TaskState.FAILED,
                    {
                        "status": TaskState.FAILED.value,
                        "summary": f"worker {agent.name} stopped heartbeating",
                        "reason": LOST_REASON,
                        "artifacts": [],
                    },
                )
            if task_workflow_id is None:
                live_row = self._live_row(connection)
                task_workflow_id = str(live_row["id"]) if live_row is not None else None
            emitted.append(
                self._add_event(
                    connection,
                    EventKind.AGENT_LOST,
                    {
                        "agent": agent.name,
                        "task_id": task_id,
                        "last_heartbeat": agent.last_heartbeat,
                    },
                    task_workflow_id,
                )
            )
        if rows:
            from .closeout import record_losses

            record_losses(connection)
        return emitted

    # -- activity and stalls (#144) -------------------------------------------

    def _is_current_instance(self, name: str, instance: str) -> bool:
        """Whether `instance` is the durable, live instance for `name` right now.

        Checked before every tracker change, so a replayed check-in or a held
        stream from a superseded instance cannot replace the current one's
        record (#144).
        """

        with database(self.path) as connection:
            row = connection.execute(
                "SELECT worker_instance_id, status FROM agent WHERE name = ?", (name,)
            ).fetchone()
        return (
            row is not None
            and bool(instance)
            and row["worker_instance_id"] == instance
            and row["status"] != AgentStatus.LOST.value
        )

    def note_worker_call(self, name: str, instance: str, kind: str) -> None:
        """A substantive call by the worker instance that is current for `name`."""

        if self._is_current_instance(name, instance):
            self.activity.worker_call(name, instance, kind, self._now())

    def worker_hold(
        self, name: str, instance: str, kind: str, timeout_s: float
    ) -> AbstractContextManager[None]:
        """Exempt a worker from the silence check while one of its calls is held.

        A hold from an instance that is no longer current records nothing.
        """

        if not self._is_current_instance(name, instance):
            return nullcontext()
        return self.activity.worker_hold(name, instance, kind, timeout_s, self._now)

    def join_orchestrator(
        self,
        name: str,
        session: str,
        profile: AgentProfile,
        *,
        workspace_path: str | None = None,
        workspace_kind: str | None = None,
        claimant: Claimant | None = None,
        superseding: bool = False,
        bridge_source: Mapping[str, Any] | None = None,
        join_route: str = "bearer",
        start_from: str | None = None,
        skip_claimant_check: bool = False,
    ) -> None:
        """Record the joined role/profile in the existing agent columns, without a worker event.

        Orchestrator liveness and stalls use the separate session tracker, not
        the worker heartbeat/assignment lifecycle. `workspace_path`/`kind`
        (M2 Step 7a, #244; widened for 'adopted' in #809) record the
        orchestrator's worktree (`worktree`), explicit clone (`clone`), or
        adopted checkout (`adopted`); None leaves a legacy row without one.
        `bridge_source` records where the joining bridge said its code came
        from (#814).
        """
        name = validate_agent_name(name)
        if workspace_kind not in (None, "worktree", "clone", "adopted"):
            raise ValueError(
                f"workspace_kind must be 'worktree', 'clone', or 'adopted' (got {workspace_kind!r})"
            )
        if join_route not in ("bearer", "grant"):
            raise ValueError(f"join_route must be 'bearer' or 'grant' (got {join_route!r})")
        clean_start_from = validate_start_from(start_from) if start_from is not None else None
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM agent WHERE name = ?", (name,)).fetchone()
            if row is not None and row["standing_role"] != StandingRole.ORCHESTRATOR.value:
                raise DuplicateAgentError(f"agent {name} is already registered as a worker")
            # The seat is shared across orchestrator names. Check its durable holder
            # before updating the role, including after the dispatcher restarts (#523).
            if claimant is not None and not skip_claimant_check:
                holder = _joined_orchestrator_row(connection)
                if holder is not None and (superseding or self._live_row(connection) is not None):
                    _require_matching_claimant(holder, profile, claimant)
            if profile.workspace_id is not None:
                owner = connection.execute(
                    "SELECT name FROM agent WHERE workspace_id = ? AND name != ? "
                    "AND standing_role != 'orchestrator' AND status IN ('idle', 'busy')",
                    (profile.workspace_id, name),
                ).fetchone()
                if owner is not None:
                    raise DuplicateAgentError(
                        f"workspace is occupied by live agent {owner['name']}"
                    )
            connection.execute(
                "UPDATE agent SET status = 'released' WHERE standing_role = 'orchestrator' "
                "AND name != ?",
                (name,),
            )
            values = {
                "status": "idle",
                "worker_instance_id": session,
                "last_seen": self._now_iso(),
                "last_heartbeat": self._now_iso(),
                "standing_role": StandingRole.ORCHESTRATOR.value,
                "capabilities_json": json.dumps(list(profile.capabilities)),
                **{
                    key: value.value if isinstance(value, ModelSource) else value
                    for key, value in asdict(profile).items()
                    if key != "capabilities"
                },
                "workspace_path": workspace_path,
                "workspace_kind": workspace_kind,
                "join_route": join_route,
                "start_from": clean_start_from,
                "bridge_source_json": (json.dumps(dict(bridge_source)) if bridge_source else None),
            }
            if row is None:
                values = {"name": name, "context_id": uuid4().hex, **values}
                connection.execute(
                    f"INSERT INTO agent ({', '.join(values)}) "
                    f"VALUES ({_placeholders(tuple(values))})",
                    tuple(values.values()),
                )
            else:
                connection.execute(
                    f"UPDATE agent SET {', '.join(f'{key} = ?' for key in values)} WHERE name = ?",
                    (*values.values(), name),
                )

            live = self._live_row(connection)
            checkin_workflow_id = str(live["id"]) if live is not None else None
            self._add_recorded_event(
                connection,
                EventKind.AGENT_CHECKED_IN,
                {"agent": name}
                | _profile_fields(profile, StandingRole.ORCHESTRATOR)
                | {
                    "worker_instance_id": session,
                    "superseding": superseding,
                    "join_route": join_route,
                }
                | ({"workspace_kind": workspace_kind} if workspace_kind is not None else {})
                | ({"workspace_path": workspace_path} if workspace_path is not None else {}),
                checkin_workflow_id,
            )

            from .closeout import remember

            remember(self, connection)

    # -- join grants (#809) -------------------------------------------------

    def create_join_grant(
        self,
        agent_name: str,
        standing_role: StandingRole | str,
        *,
        secure: bool = False,
        ttl_s: int = DEFAULT_GRANT_TTL_S,
        adopt_workspace: bool = False,
        start_from: str | None = None,
        allow_takeover: bool = False,
    ) -> dict[str, Any]:
        """Mint one operator-issued, single-use, expiring join grant (#809)."""

        clean_name = validate_agent_name(agent_name.strip())
        try:
            role_obj = (
                StandingRole(standing_role.strip().lower())
                if isinstance(standing_role, str)
                else standing_role
            )
        except ValueError as exc:
            allowed = ", ".join(r.value for r in StandingRole)
            raise ValueError(
                f"standing_role must be one of {allowed} (got {standing_role!r})"
            ) from exc
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, int):
            raise ValueError("ttl_s must be an integer number of seconds")
        if ttl_s < MIN_GRANT_TTL_S or ttl_s > MAX_GRANT_TTL_S:
            raise ValueError(
                f"ttl_s must be between {MIN_GRANT_TTL_S} and {MAX_GRANT_TTL_S} (got {ttl_s})"
            )
        clean_start_from = validate_start_from(start_from) if start_from is not None else None
        if clean_start_from is not None and role_obj is StandingRole.ORCHESTRATOR:
            raise ValueError("start_from cannot be set on an orchestrator grant")
        if adopt_workspace and role_obj not in (StandingRole.IMPLEMENTER, StandingRole.WORKER):
            raise ValueError(
                "adopt_workspace is only supported for implementer and worker grants "
                "(reviewers and orchestrators must not adopt a dirty prototype checkout)"
            )

        now_moment = self._now()
        created_at = to_iso(now_moment)
        expires_at = to_iso(now_moment + timedelta(seconds=ttl_s))
        token_kind = "secure" if secure else "short"

        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            live = self._live_row(connection)
            workflow_id = str(live["id"]) if live is not None else None
            secret = ""
            grant_id = ""
            for _ in range(8):
                grant_id = uuid4().hex[:8]
                secret = generate_secure_secret() if secure else generate_short_code()
                secret_hash = hash_grant_secret(secret)
                try:
                    connection.execute(
                        "INSERT INTO join_grant ("
                        "id, secret_hash, token_kind, agent_name, standing_role,"
                        " adopt_workspace, start_from, allow_takeover, created_at,"
                        " expires_at, workflow_id"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            grant_id,
                            secret_hash,
                            token_kind,
                            clean_name,
                            role_obj.value,
                            1 if adopt_workspace else 0,
                            clean_start_from,
                            1 if allow_takeover else 0,
                            created_at,
                            expires_at,
                            workflow_id,
                        ),
                    )
                    break
                except sqlite3.IntegrityError:
                    continue
            else:  # pragma: no cover - collision across 8 tries is negligible
                raise StoreError("could not allocate a unique join grant code; retry")

        return {
            "grant_id": grant_id,
            "secret": secret,
            "token_kind": token_kind,
            "agent_name": clean_name,
            "standing_role": role_obj.value,
            "adopt_workspace": bool(adopt_workspace),
            "start_from": clean_start_from,
            "allow_takeover": bool(allow_takeover),
            "created_at": created_at,
            "expires_at": expires_at,
            "ttl_s": ttl_s,
            "workflow_id": workflow_id,
        }

    def list_join_grants(self, *, include_inactive: bool = False) -> list[dict[str, Any]]:
        """List join grants with computed status; never returns raw secrets or hashes."""

        now = self._now()
        with database(self.path) as connection:
            rows = connection.execute(
                "SELECT id, token_kind, agent_name, standing_role, adopt_workspace,"
                " start_from, allow_takeover, created_at, expires_at, redeemed_at,"
                " redeemed_remote_addr, revoked_at, workflow_id"
                " FROM join_grant ORDER BY created_at DESC, id DESC"
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            if row["revoked_at"] is not None:
                status = "revoked"
            elif row["redeemed_at"] is not None:
                status = "redeemed"
            elif _parse_timestamp(str(row["expires_at"])) <= now:
                status = "expired"
            else:
                status = "active"
            if not include_inactive and status != "active":
                continue
            items.append(
                {
                    "grant_id": str(row["id"]),
                    "status": status,
                    "token_kind": str(row["token_kind"]),
                    "agent_name": str(row["agent_name"]),
                    "standing_role": str(row["standing_role"]),
                    "adopt_workspace": bool(row["adopt_workspace"]),
                    "start_from": row["start_from"],
                    "allow_takeover": bool(row["allow_takeover"]),
                    "created_at": str(row["created_at"]),
                    "expires_at": str(row["expires_at"]),
                    "redeemed_at": row["redeemed_at"],
                    "revoked_at": row["revoked_at"],
                }
            )
        return items

    def revoke_join_grant(self, grant_id_or_code: str) -> dict[str, Any]:
        """Revoke an unredeemed join grant by grant_id or by its raw grant token."""

        target = grant_id_or_code.strip()
        if not target:
            raise ValueError("grant identifier must not be empty")
        candidate_hash: str | None = None
        with suppress(ValueError):
            candidate_hash = hash_grant_secret(parse_grant_token(target).secret)

        now_iso = self._now_iso()
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM join_grant WHERE id = ?", (target,)).fetchone()
            if row is None and candidate_hash is not None:
                row = connection.execute(
                    "SELECT * FROM join_grant WHERE secret_hash = ?", (candidate_hash,)
                ).fetchone()
            if row is None:
                raise NotFoundError(f"unknown join grant {target!r}")
            if row["redeemed_at"] is not None:
                raise ConflictError(
                    f"join grant {row['id']} was already redeemed at {row['redeemed_at']}"
                )
            already_revoked = row["revoked_at"] is not None
            revoked_at = str(row["revoked_at"]) if already_revoked else now_iso
            if not already_revoked:
                connection.execute(
                    "UPDATE join_grant SET revoked_at = ? WHERE id = ?",
                    (revoked_at, row["id"]),
                )
        return {
            "grant_id": str(row["id"]),
            "agent_name": str(row["agent_name"]),
            "standing_role": str(row["standing_role"]),
            "revoked": True,
            "already_revoked": already_revoked,
            "revoked_at": revoked_at,
        }

    def redeem_join_grant(
        self,
        secret: str,
        agent_name: str,
        standing_role: str,
        *,
        takeover: bool = False,
        remote_addr: str | None = None,
    ) -> dict[str, Any]:
        """Atomically validate and consume a single-use join grant, returning a session token.

        Runs inside `BEGIN IMMEDIATE` so concurrent double redemptions are
        serialized by SQLite and at most one caller receives a session credential.
        """

        try:
            clean_name = validate_agent_name(agent_name.strip())
        except ValueError as exc:
            raise JoinGrantError("invalid_grant", 400, str(exc)) from exc
        try:
            role_obj = StandingRole(standing_role.strip().lower())
        except ValueError as exc:
            allowed = ", ".join(r.value for r in StandingRole)
            raise JoinGrantError(
                "invalid_grant",
                400,
                f"role must be one of {allowed}; use the standing role minted in the grant",
            ) from exc

        secret_hash = hash_grant_secret(secret)
        now_moment = self._now()
        now_iso = to_iso(now_moment)

        def _audit_refusal(connection: Connection, grant_id: str | None, code: str) -> None:
            connection.execute(
                "INSERT INTO rpc_audit (ts, actor, session, method, outcome)"
                " VALUES (?, ?, ?, ?, ?)",
                (now_iso, clean_name, grant_id, "join_grant.redeem", f"refused:{code}"),
            )

        refusal: JoinGrantError | None = None
        result: dict[str, Any] | None = None

        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM join_grant WHERE secret_hash = ?", (secret_hash,)
            ).fetchone()
            if row is None:
                refusal = JoinGrantError(
                    "unknown_grant",
                    404,
                    "join grant is not valid for this hub; check the code or ask the operator "
                    "to mint a new grant with robomate grant",
                )
            else:
                grant_id = str(row["id"])
                if row["revoked_at"] is not None:
                    _audit_refusal(connection, grant_id, "grant_revoked")
                    refusal = JoinGrantError(
                        "grant_revoked",
                        403,
                        "join grant has been revoked; ask the operator to mint a new grant "
                        "with robomate grant",
                    )
                elif row["redeemed_at"] is not None:
                    _audit_refusal(connection, grant_id, "grant_reused")
                    refusal = JoinGrantError(
                        "grant_reused",
                        403,
                        "join grant has already been redeemed; each grant is single-use — "
                        "ask the operator to mint a new grant with robomate grant",
                    )
                elif _parse_timestamp(str(row["expires_at"])) <= now_moment:
                    _audit_refusal(connection, grant_id, "grant_expired")
                    refusal = JoinGrantError(
                        "grant_expired",
                        403,
                        "join grant has expired; ask the operator to mint a new grant "
                        "with robomate grant",
                    )
                else:
                    name_matches = str(row["agent_name"]) == clean_name
                    role_matches = str(row["standing_role"]) == role_obj.value
                    if not name_matches or not role_matches:
                        _audit_refusal(connection, grant_id, "grant_scope_mismatch")
                        if not name_matches and not role_matches:
                            what = "agent name and standing role"
                        elif not name_matches:
                            what = "agent name"
                        else:
                            what = "standing role"
                        refusal = JoinGrantError(
                            "grant_scope_mismatch",
                            403,
                            f"join grant does not match the requested {what}; pass the exact name "
                            "and role the operator minted the grant for, or ask the operator for "
                            "a new grant",
                        )

                if refusal is None:
                    existing = connection.execute(
                        "SELECT status, standing_role, worker_instance_id"
                        " FROM agent WHERE name = ?",
                        (clean_name,),
                    ).fetchone()
                    if existing is not None:
                        existing_role = str(existing["standing_role"])
                        if (existing_role == StandingRole.ORCHESTRATOR.value) != (
                            role_obj is StandingRole.ORCHESTRATOR
                        ):
                            _audit_refusal(connection, grant_id, "role_conflict")
                            refusal = JoinGrantError(
                                "role_conflict",
                                409,
                                f"agent {clean_name} is already registered as {existing_role}; "
                                "ask the operator to mint a grant for a different agent name",
                            )
                        else:
                            is_live = existing["status"] in (
                                AgentStatus.IDLE.value,
                                AgentStatus.BUSY.value,
                            ) and bool(existing["worker_instance_id"])
                            if is_live and not takeover:
                                _audit_refusal(connection, grant_id, "agent_already_live")
                                refusal = JoinGrantError(
                                    "agent_already_live",
                                    409,
                                    f"agent {clean_name} already has a live instance; confirm "
                                    "with the operator before retrying with takeover=True, or "
                                    "ask the operator to mint a grant for a different agent name",
                                )

                if refusal is None:
                    live_wf = self._live_row(connection)
                    workflow_id = str(live_wf["id"]) if live_wf is not None else None
                    updated = connection.execute(
                        "UPDATE join_grant SET redeemed_at = ?, redeemed_remote_addr = ?,"
                        " workflow_id = COALESCE(workflow_id, ?)"
                        " WHERE id = ? AND redeemed_at IS NULL AND revoked_at IS NULL",
                        (now_iso, remote_addr, workflow_id, grant_id),
                    )
                    if updated.rowcount != 1:  # pragma: no cover - guarded by BEGIN IMMEDIATE
                        refusal = JoinGrantError(
                            "grant_reused",
                            403,
                            "join grant has already been redeemed; each grant is single-use — "
                            "ask the operator to mint a new grant with robomate grant",
                        )
                    else:
                        session_token = generate_session_token()
                        session_hash = hash_session_token(session_token)
                        connection.execute(
                            "INSERT INTO grant_session ("
                            "token_hash, grant_id, agent_name, standing_role,"
                            " adopt_workspace, start_from, allow_takeover, created_at"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                session_hash,
                                grant_id,
                                clean_name,
                                role_obj.value,
                                int(row["adopt_workspace"]),
                                row["start_from"],
                                int(row["allow_takeover"]),
                                now_iso,
                            ),
                        )
                        connection.execute(
                            "INSERT INTO rpc_audit (ts, actor, session, method, outcome)"
                            " VALUES (?, ?, ?, ?, ?)",
                            (now_iso, clean_name, grant_id, "join_grant.redeem", "ok"),
                        )
                        result = {
                            "session_token": session_token,
                            "grant_id": grant_id,
                            "agent_name": clean_name,
                            "standing_role": role_obj.value,
                            "adopt_workspace": bool(row["adopt_workspace"]),
                            "start_from": row["start_from"],
                            "allow_takeover": bool(row["allow_takeover"]),
                        }

        if refusal is not None:
            raise refusal
        assert result is not None
        return result

    def verify_grant_session(self, token: str) -> GrantSessionRecord | None:
        """Look up an active in-memory session credential by its SHA-256 hash."""

        if not token:
            return None
        token_hash = hash_session_token(token)
        with database(self.path) as connection:
            row = connection.execute(
                "SELECT grant_id, agent_name, standing_role, adopt_workspace,"
                " start_from, allow_takeover"
                " FROM grant_session WHERE token_hash = ? AND revoked_at IS NULL",
                (token_hash,),
            ).fetchone()
        if row is None:
            return None
        return GrantSessionRecord(
            grant_id=str(row["grant_id"]),
            agent_name=str(row["agent_name"]),
            standing_role=StandingRole(str(row["standing_role"])),
            adopt_workspace=bool(row["adopt_workspace"]),
            start_from=row["start_from"],
            allow_takeover=bool(row["allow_takeover"]),
        )

    def joined_orchestrator(self) -> AgentRecord | None:
        """Return the durable session identity of the last explicit orchestrator join."""
        with database(self.path) as connection:
            row = _joined_orchestrator_row(connection)
        return None if row is None else _agent(row)

    def note_orchestrator_session(self, actor: str, session: str) -> None:
        """The session `/rpc` just accepted as the current orchestrator."""

        self.activity.orchestrator_accepted(actor, session, self._now())

    def note_orchestrator_heartbeat(self, session: str) -> None:
        self.activity.orchestrator_heartbeat(session, self._now())
        with database(self.path) as connection:
            connection.execute(
                "UPDATE agent SET last_seen = ?, last_heartbeat = ? "
                "WHERE standing_role = 'orchestrator' AND worker_instance_id = ?",
                (self._now_iso(), self._now_iso(), session),
            )

    @contextmanager
    def orchestrator_call(self, session: str, kind: str, timeout_s: float) -> Iterator[None]:
        """Count one orchestrator operation as activity, and hold while it runs.

        Its start and its return are also persisted as her last call (#95).
        """

        try:
            with self.activity.orchestrator_call(session, kind, timeout_s, self._now):
                self._persist_orchestrator_call(session)
                yield
        finally:
            self._persist_orchestrator_call(session)

    def _persist_orchestrator_call(self, session: str) -> None:
        """Keep the current session's last call in `orchestrator_last_call` (#95).

        Display only, so a failed write is logged rather than failing a call
        the orchestrator has already made.
        """

        tracker = self.activity
        record = tracker.orchestrator()
        if (
            record is None
            or session != tracker.orchestrator_session
            or tracker.orchestrator_actor is None
            or record.last_call is None
            or record.last_call_kind is None
        ):
            return
        try:
            with database(self.path) as connection:
                connection.execute(
                    "INSERT INTO orchestrator_last_call (id, actor, session, kind, ts)"
                    " VALUES (1, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET"
                    " actor = excluded.actor, session = excluded.session,"
                    " kind = excluded.kind, ts = excluded.ts",
                    (
                        tracker.orchestrator_actor,
                        session,
                        record.last_call_kind,
                        to_iso(record.last_call),
                    ),
                )
        except Exception:
            logger.exception("Could not persist the orchestrator's last call")

    def _stall_after_min(self, policy: Mapping[str, Any]) -> float:
        value = policy.get("stall_after_min", DEFAULT_STALL_AFTER_MIN)
        if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
            return float(value)
        return DEFAULT_STALL_AFTER_MIN

    def assess_activity(self) -> dict[str, Any]:
        """The current stall assessment for Alice and every worker; a pure read."""

        now = self._now()
        with database(self.path) as connection:
            connection.execute("BEGIN")
            return self._assess(connection, now)

    def _assess(self, connection: Connection, now: datetime) -> dict[str, Any]:
        """Combine in-memory activity with durable rows into one assessment.

        A stall is an observation beside the lifecycle status, never a change
        to it. Each reason has its own evidence, so a call made for some other
        reason cannot hide an event nobody has consumed, and a hold exempts
        only the silence check, never stale task progress.
        """

        tracker = self.activity
        tracker.mark_started(now)
        row = self._require_live_or_recent(connection)
        if row is None:
            # Workers may check in before Alice initializes the workflow; they
            # are listed, never assessed.
            return {
                "workflow_id": None,
                "workflow_status": None,
                "stall_after_min": None,
                "stall_action_after_min": 0,
                "orchestrator": None,
                "agents": {
                    r["name"]: {
                        "stalled": False,
                        "reasons": [],
                        "suppressed": "no_workflow",
                        "instance": r["worker_instance_id"] or None,
                        "heartbeat_age_s": _age_seconds(r["last_heartbeat"], now),
                        "task_id": None,
                        "progress_age_s": None,
                    }
                    for r in connection.execute(
                        "SELECT name, worker_instance_id, last_heartbeat FROM agent ORDER BY name"
                    )
                },
            }
        status = WorkflowStatus(row["status"])
        policy = _json_object(row["policy_json"]) or {}
        threshold_min = self._stall_after_min(policy)
        action_min = policy.get("stall_action_after_min", 0)
        # Legacy workflows may contain unvalidated policy. Invalid or absent
        # action settings fail closed (disabled) rather than silently enabling
        # an operator action; new runs persist the derived default (#924).
        if (
            isinstance(action_min, bool)
            or not isinstance(action_min, int | float)
            or not math.isfinite(action_min)
            or action_min <= threshold_min
        ):
            action_min = 0
        threshold = timedelta(minutes=threshold_min)
        # Stall assessment covers live work. Pause suspends it until the
        # workflow resumes, when every silence and progress clock restarts.
        suppressed = {
            WorkflowStatus.DONE: "workflow_done",
            WorkflowStatus.ABANDONED: "workflow_abandoned",
            WorkflowStatus.PAUSED: "workflow_paused",
            WorkflowStatus.QUEUED: "workflow_queued",
        }.get(status)
        if suppressed is None and self._resume_grace_remaining() > 0:
            suppressed = "host_pause_grace"
        orchestrator = self._assess_orchestrator(connection, now, threshold, status, suppressed)
        agents = {
            agent.name: self._assess_worker(connection, agent, now, threshold, suppressed)
            for agent in (
                _agent(r)
                for r in connection.execute(
                    "SELECT * FROM agent WHERE standing_role != 'orchestrator' ORDER BY name"
                )
            )
        }
        return {
            "workflow_id": row["id"],
            "workflow_status": status.value,
            "stall_after_min": threshold_min,
            "stall_action_after_min": action_min,
            "orchestrator": orchestrator,
            "agents": agents,
        }

    def _activity_fields(
        self, record: Activity | None, now: datetime, threshold: timedelta
    ) -> tuple[dict[str, Any], bool]:
        """Evidence shared by Alice and workers, and whether silence crossed the threshold."""

        tracker = self.activity
        hold = None if record is None else record.active_hold(now)
        anchor = tracker.silence_anchor(record, now)
        silence = max(timedelta(0), now - anchor)
        last_call = None if record is None else record.last_call
        fields = {
            "threshold_s": threshold.total_seconds(),
            "silence_s": round(silence.total_seconds(), 1),
            "last_call": None if record is None else record.last_call_kind,
            # Additive for the operator activity line (#653).
            "last_call_at": None if last_call is None else to_iso(last_call),
            "last_call_age_s": None if last_call is None else _age_seconds(to_iso(last_call), now),
            "holding": None if hold is None else hold.kind,
            "hold_age_s": None
            if hold is None
            else round(max(0.0, (now - hold.started).total_seconds()), 1),
        }
        return fields, hold is None and silence >= threshold

    def _assess_orchestrator(
        self,
        connection: Connection,
        now: datetime,
        threshold: timedelta,
        status: WorkflowStatus,
        suppressed: str | None,
    ) -> dict[str, Any]:
        tracker = self.activity
        record = tracker.orchestrator()
        fields, silent = self._activity_fields(record, now, threshold)
        # An event nobody has even tried to deliver ages from when it was
        # queued, or from when this hub could first have delivered it.
        floor = max(
            [moment for moment in (tracker.started, tracker.resumed_at) if moment is not None],
            default=now,
        )
        rows = connection.execute(
            f"SELECT event.id, kind, ts{_EVENT_WORKFLOW_JOIN}"
            f" WHERE event.state = 'queued' AND delivery_attempts = 0 AND {_ACTIONABLE_EVENT}"
            " ORDER BY event.id"
        ).fetchall()
        backlog = [
            row for row in rows if now - max(_parse_timestamp(row["ts"]), floor) >= threshold
        ]
        reasons = []
        if silent:
            reasons.append(NO_HUB_CALL)
        if backlog:
            reasons.append(EVENT_BACKLOG)
        if suppressed is not None:
            reasons = []
        heartbeat = None if record is None else record.heartbeat
        last_call = self._orchestrator_last_call(connection, record)
        if last_call["last_call_restored"]:
            # Silence still runs from this hub's start; only the display
            # learns what she last did before the restart.
            fields["last_call"] = last_call["kind"]
            fields["last_call_age_s"] = _age_seconds(last_call["last_call_at"], now)
        # Bridge liveness: anything this process heard from her session,
        # heartbeats included. Activity is the last call alone.
        heard = [
            moment
            for moment in (heartbeat, None if record is None else record.last_call)
            if moment is not None
        ]
        bridge_age = None if not heard else max(0.0, (now - max(heard)).total_seconds())
        if record is not None and record.detached:
            bridge = DISCONNECTED
        elif fields["holding"] is not None or (
            bridge_age is not None and bridge_age <= BRIDGE_CONNECTED_S
        ):
            bridge = CONNECTED
        elif record is None:
            bridge = NOT_SEEN
        else:
            bridge = DISCONNECTED
        call_age = fields["last_call_age_s"]
        if status in TERMINAL_WORKFLOW_STATUSES:
            state = FINISHED
        elif status == WorkflowStatus.PAUSED:
            state = PAUSED
        elif fields["holding"] is not None:
            state = HOLDING
        elif call_age is not None and call_age <= IDLE_AFTER_S:
            state = ACTIVE
        elif call_age is None and record is None:
            state = NOT_SEEN
        else:
            state = IDLE
        return {
            "actor": tracker.orchestrator_actor,
            "session": tracker.orchestrator_session,
            "stalled": bool(reasons),
            "reasons": reasons,
            "suppressed": suppressed,
            **fields,
            "heartbeat_age_s": None if heartbeat is None else _age_seconds(to_iso(heartbeat), now),
            # Additive since #95.
            "state": state,
            "bridge": bridge,
            "bridge_age_s": None if bridge_age is None else round(bridge_age, 1),
            "last_call_at": last_call["last_call_at"],
            "last_call_actor": last_call["actor"],
            "last_call_restored": last_call["last_call_restored"],
            "unattempted_events": len(rows),
            "stale_events": [
                {"id": row["id"], "kind": row["kind"], "age_s": _age_seconds(row["ts"], now)}
                for row in backlog[:STALL_EVENT_SAMPLE]
            ],
        }

    def _orchestrator_last_call(
        self, connection: Connection, record: Activity | None
    ) -> dict[str, Any]:
        """Her last call from this process's memory, else as a previous one persisted it."""

        if record is not None and record.last_call is not None:
            return {
                "actor": self.activity.orchestrator_actor,
                "kind": record.last_call_kind,
                "last_call_at": to_iso(record.last_call),
                "last_call_restored": False,
            }
        row = connection.execute(
            "SELECT actor, kind, ts FROM orchestrator_last_call WHERE id = 1"
        ).fetchone()
        if row is None:
            return {"actor": None, "kind": None, "last_call_at": None, "last_call_restored": False}
        return {
            "actor": row["actor"],
            "kind": row["kind"],
            "last_call_at": row["ts"],
            "last_call_restored": True,
        }

    def _clear_worker_diagnostics(self, name: str | None) -> None:
        """Drop evidence only after the terminal-state transaction commits."""
        for records in (self._redeliveries, self._failed_task_calls):
            for key in list(records):
                if key[0] == name:
                    records.pop(key, None)

    def record_failed_task_call(self, agent: AgentRecord) -> None:
        """Count rejected task IDs, never their text or another worker's IDs."""
        key = (agent.name, agent.worker_instance_id)
        calls = self._failed_task_calls.setdefault(key, deque())
        now = self._now()
        floor = now - FAILED_TASK_CALL_WINDOW
        while calls and calls[0] < floor:
            calls.popleft()
        calls.append(now)

    def _worker_diagnostics(self, agent: AgentRecord, now: datetime) -> dict[str, Any]:
        """Current-task redeliveries and failed calls within the last 20 minutes."""
        if agent.status in (AgentStatus.RELEASED, AgentStatus.LOST):
            return {}
        key = (agent.name, agent.worker_instance_id)
        evidence: dict[str, Any] = {}
        delivery = self._redeliveries.get(key)
        if delivery and delivery[0] == agent.current_task_id:
            evidence.update(
                redelivery_count=delivery[1],
                last_redelivery_at=delivery[2],
                last_redelivery_age_s=_age_seconds(delivery[2], now),
            )
        floor = now - FAILED_TASK_CALL_WINDOW
        recent = [moment for moment in self._failed_task_calls.get(key, ()) if moment >= floor]
        if recent:
            evidence.update(
                failed_task_call_count=len(recent),
                last_failed_task_call_at=to_iso(recent[-1]),
                last_failed_task_call_age_s=_age_seconds(to_iso(recent[-1]), now),
            )
        return evidence

    def _assess_worker(
        self,
        connection: Connection,
        agent: AgentRecord,
        now: datetime,
        threshold: timedelta,
        suppressed: str | None,
    ) -> dict[str, Any]:
        heartbeat_age = _age_seconds(agent.last_heartbeat, now)
        base: dict[str, Any] = {
            "stalled": False,
            "reasons": [],
            "instance": agent.worker_instance_id or None,
            "heartbeat_age_s": heartbeat_age,
            "task_id": None,
            "progress_age_s": None,
        }
        if agent.status in (AgentStatus.RELEASED, AgentStatus.LOST):
            # Lifecycle already says what happened; a released worker is
            # finished and a lost one has no heartbeat (#19).
            return base | {"suppressed": agent.status.value}
        if not agent.worker_instance_id:
            # Detached (#115): its successor has not checked in yet, and the
            # sweeper declares it lost if none does.
            return base | {"suppressed": "detached"}
        record = self.activity.worker(agent.name, agent.worker_instance_id)
        fields, silent = self._activity_fields(record, now, threshold)
        reasons = [NO_HUB_CALL] if silent else []
        task_id = self._open_task_id(connection, agent.current_task_id)
        progress_age = None
        if task_id is not None:
            task = self._require_task(connection, task_id)
            if task.state in (TaskState.SUBMITTED, TaskState.WORKING):
                # Progress is any message on the task, starting with the
                # assignment itself: report_progress, a question, a reply or
                # the result. A worker answering a question is Alice's wait.
                latest = connection.execute(
                    "SELECT MAX(ts) AS ts FROM message WHERE task_id = ?", (task_id,)
                ).fetchone()["ts"]
                anchors = [_parse_timestamp(latest or task.created)]
                if self.activity.resumed_at is not None:
                    anchors.append(self.activity.resumed_at)
                progress = max(timedelta(0), now - max(anchors))
                progress_age = round(progress.total_seconds(), 1)
                if progress >= threshold:
                    reasons.append(NO_TASK_PROGRESS)
        if suppressed is not None:
            reasons = []
        return base | {
            "stalled": bool(reasons),
            "reasons": reasons,
            "suppressed": suppressed,
            **fields,
            "task_id": task_id,
            "progress_age_s": progress_age,
            **self._worker_diagnostics(agent, now),
        }

    def sweep_stalls(self) -> list[EventRecord]:
        """Open, refresh and close stall episodes; queue one event per worker episode.

        Changes nothing about any agent or task. A worker's episode starts
        with one diagnostic `agent_stalled` event for Alice. An enabled second
        threshold asks the operator once, and notifies Alice of that action.
        An orchestrator episode queues no `agent_stalled` event to the
        stalled orchestrator herself; at its second threshold (#924) it
        asks the operator like a worker episode does.
        An episode stays open while any reason holds and closes once none does,
        so a recovered agent can start a new one.
        """

        now = self._now()
        self._detect_pause(now, self.monotonic_clock())
        # Freeze episodes as well as new diagnostics during wake recovery.
        if self._resume_grace_remaining() > 0:
            return []
        now_iso = to_iso(now)
        first = not self.activity.reconciled
        emitted: list[int] = []
        with database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            report = self._assess(connection, now)
            stalled: dict[tuple[str, str | None], dict[str, Any]] = {}
            orchestrator = report["orchestrator"]
            if orchestrator is not None and orchestrator["stalled"]:
                stalled[("orchestrator", None)] = orchestrator | {
                    "actor": orchestrator["actor"] or "orchestrator",
                    "instance": orchestrator["session"],
                    "task_id": None,
                }
            for name, assessment in report["agents"].items():
                if assessment["stalled"]:
                    stalled[(name, assessment["instance"])] = assessment | {"actor": name}
            open_rows = connection.execute(
                "SELECT * FROM stall_episode WHERE cleared IS NULL ORDER BY id"
            ).fetchall()
            seen: set[tuple[str, str | None]] = set()
            for row in open_rows:
                key: tuple[str, str | None] = (
                    ("orchestrator", None)
                    if row["role"] == "orchestrator"
                    else (row["actor"], row["instance"])
                )
                current = stalled.get(key)
                if (
                    current is not None
                    and key not in seen
                    and row["workflow_id"] == report["workflow_id"]
                ):
                    seen.add(key)
                    connection.execute(
                        "UPDATE stall_episode SET assessed = ?, reasons_json = ?,"
                        " evidence_json = ?, task_id = ?, instance = ? WHERE id = ?",
                        (
                            now_iso,
                            json.dumps(current["reasons"]),
                            json.dumps(_stall_evidence(current)),
                            current["task_id"],
                            current["instance"],
                            row["id"],
                        ),
                    )
                    continue
                connection.execute(
                    "UPDATE stall_episode SET cleared = ?, cleared_reason = ? WHERE id = ?",
                    (now_iso, _cleared_reason(row, report, first), row["id"]),
                )
            for key, current in stalled.items():
                if key in seen:
                    continue
                role = "orchestrator" if key == ("orchestrator", None) else "worker"
                cursor = connection.execute(
                    "INSERT INTO stall_episode (workflow_id, role, actor, instance, task_id,"
                    " started, assessed, reasons_json, evidence_json)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        report["workflow_id"],
                        role,
                        current["actor"],
                        current["instance"],
                        current["task_id"],
                        now_iso,
                        now_iso,
                        json.dumps(current["reasons"]),
                        json.dumps(_stall_evidence(current)),
                    ),
                )
                episode_id = int(cursor.lastrowid or 0)
                if role != "worker":
                    continue
                event_id = self._add_event(
                    connection,
                    EventKind.AGENT_STALLED,
                    {
                        "agent": current["actor"],
                        "task_id": current["task_id"],
                        "episode_id": episode_id,
                        "reasons": current["reasons"],
                    }
                    | _stall_evidence(current),
                    str(report["workflow_id"]) if report["workflow_id"] is not None else None,
                )
                connection.execute(
                    "UPDATE stall_episode SET event_id = ? WHERE id = ?", (event_id, episode_id)
                )
                emitted.append(event_id)
            self._sweep_stall_actions(connection, report, now, emitted)
            events = [
                _event(row)
                for row in connection.execute(
                    f"SELECT event.*, workflow.run_id FROM event"
                    f" LEFT JOIN workflow ON workflow.id = event.workflow_id"
                    f" WHERE event.id IN ({_placeholders(emitted)}) ORDER BY event.id",
                    emitted,
                ).fetchall()
            ]
        self.activity.reconciled = True
        if events:
            self.signals.notify(EVENT_KEY)
        return events

    def _sweep_stall_actions(
        self, connection: Connection, report: Mapping[str, Any], now: datetime, emitted: list[int]
    ) -> None:
        """Ask once per eligible worker or orchestrator episode (#924).

        Withdraw only on confirmed recovery. The episode link, question,
        decision and Alice event commit together. An answer is never
        synthesized and workflow resumption stays with Alice.
        """

        now_iso = to_iso(now)
        if report["workflow_status"] not in LIVE_STATUS_VALUES:
            return
        rows = connection.execute(
            "SELECT * FROM stall_episode WHERE workflow_id = ?"
            " AND role IN ('worker', 'orchestrator')"
            " AND (cleared IS NULL OR"
            " escalation_question_id IN (SELECT id FROM operator_question"
            " WHERE answered IS NULL AND withdrawn IS NULL))",
            (report["workflow_id"],),
        ).fetchall()
        for row in rows:
            question_id = row["escalation_question_id"]
            payload = {
                "agent": row["actor"],
                "instance": row["instance"],
                "task_id": row["task_id"],
                "episode_id": row["id"],
            }
            if row["cleared"] is not None:
                # Loss, release, replacement or workflow changes end assessment,
                # but do not prove recovery or settle the operator's decision.
                if question_id is None or row["cleared_reason"] != "recovered":
                    continue
                cursor = connection.execute(
                    "UPDATE operator_question SET withdrawn = ?, withdrawn_by = 'hub',"
                    " withdrawal_reason = ? WHERE id = ? AND actor = 'hub' AND session IS NULL"
                    " AND answered IS NULL AND withdrawn IS NULL",
                    (
                        now_iso,
                        f"Stall episode {row['id']} cleared: {row['cleared_reason']}",
                        question_id,
                    ),
                )
                if cursor.rowcount:
                    event_id = self._add_event(
                        connection,
                        EventKind.STALL_ACTION,
                        payload
                        | {
                            "action": "question_withdrawn",
                            "question_id": question_id,
                            "cleared_reason": row["cleared_reason"],
                        },
                        str(row["workflow_id"]) if row["workflow_id"] is not None else None,
                    )
                    connection.execute(
                        "UPDATE operator_question SET settling_event_id = ? WHERE id = ?",
                        (event_id, question_id),
                    )
                    connection.execute(
                        "INSERT INTO decision (ts, summary, rationale, actor, workflow_id)"
                        " VALUES (?, ?, ?, 'hub', ?)",
                        (
                            now_iso,
                            f"Withdrew operator question {question_id}",
                            f"Stall episode {row['id']} cleared: {row['cleared_reason']}; "
                            "no authority granted",
                            str(row["workflow_id"]) if row["workflow_id"] is not None else None,
                        ),
                    )
                    emitted.append(event_id)
                continue
            action_min = report["stall_action_after_min"]
            if (
                not action_min
                or question_id is not None
                or row["workflow_id"] != report["workflow_id"]
            ):
                continue
            if row["role"] == "orchestrator":
                # #924: the orchestrator's own idle episode reaches the
                # operator too. Her episode is keyed by role, not session,
                # and sweep_stalls refreshed its instance above, so the
                # current assessment is the episode's assessment.
                current = self._assess_orchestrator(
                    connection,
                    now,
                    timedelta(minutes=action_min),
                    WorkflowStatus(report["workflow_status"]),
                    None,
                )
                if not current["stalled"]:
                    continue
                evidence = json.dumps(_stall_evidence(current) | {"reasons": current["reasons"]})
                question = (
                    f"Orchestrator {row['actor']} (instance {row['instance']}) "
                    f"has reached stall_action_after_min={action_min} in stall episode "
                    f"{row['id']}. "
                    f"Reasons and ages: {evidence}. "
                    "Inspect latest PR comments, orchestrator state and manual recovery "
                    "guidance (#223). "
                    "What should happen next? This question authorizes no process control, "
                    "task reassignment or lease change."
                )
            else:
                agent_row = connection.execute(
                    "SELECT * FROM agent WHERE name = ?", (row["actor"],)
                ).fetchone()
                if agent_row is None or agent_row["worker_instance_id"] != row["instance"]:
                    continue
                current = self._assess_worker(
                    connection, _agent(agent_row), now, timedelta(minutes=action_min), None
                )
                if not current["stalled"]:
                    continue
                evidence = json.dumps(_stall_evidence(current) | {"reasons": current["reasons"]})
                question = (
                    f"Worker {row['actor']} (instance {row['instance']}, task {row['task_id']}) "
                    f"has reached stall_action_after_min={action_min} in stall episode "
                    f"{row['id']}. "
                    f"Reasons and ages: {evidence}. "
                    "Inspect latest PR comments, worker state and manual recovery "
                    "guidance (#223). "
                    "What should happen next? This question authorizes no process control, "
                    "task reassignment or lease change."
                )
            question_id = self._ask_operator_question(
                connection, row["workflow_id"], question, None, actor="hub", session=None
            )
            connection.execute(
                "UPDATE stall_episode SET escalation_question_id = ? WHERE id = ?",
                (question_id, row["id"]),
            )
            emitted.append(
                self._add_event(
                    connection,
                    EventKind.STALL_ACTION,
                    payload
                    | {
                        "action": "operator_question",
                        "question_id": question_id,
                        "stall_action_after_min": action_min,
                        "reasons": current["reasons"],
                    }
                    | _stall_evidence(current),
                    str(row["workflow_id"]) if row["workflow_id"] is not None else None,
                )
            )

    def stall_episodes(self, *, open_only: bool = False) -> list[dict[str, Any]]:
        """Recorded stall episodes, oldest first."""

        query = "SELECT * FROM stall_episode"
        if open_only:
            query += " WHERE cleared IS NULL"
        with database(self.path) as connection:
            rows = connection.execute(query + " ORDER BY id").fetchall()
        return [_stall_episode(row) for row in rows]


def _path_within(candidate: str, root: str) -> bool:
    """True when `candidate` resolves to `root` or a directory below it."""

    try:
        path = os.path.normcase(str(Path(candidate).resolve()))
        base = os.path.normcase(str(Path(root).resolve()))
    except (OSError, RuntimeError):
        return False
    return path == base or path.startswith(base + os.sep)


def _joined_orchestrator_row(connection: Connection) -> Row | None:
    row: Row | None = connection.execute(
        "SELECT * FROM agent WHERE standing_role = 'orchestrator' AND status = 'idle'"
    ).fetchone()
    return row


def _require_matching_claimant(row: Row, profile: AgentProfile, claimant: Claimant) -> None:
    mismatches = _claimant_mismatches(row, profile, claimant)
    if mismatches:
        raise TakeoverRefusedError(
            "takeover refused: " + "; ".join(mismatches) + ". " + TAKEOVER_REFUSED_REMEDY
        )


def _claimant_mismatches(row: Row, profile: AgentProfile, claimant: Claimant) -> list[str]:
    """Describe each field where a re-registering claimant differs from the row (#510)."""

    mismatches: list[str] = []
    kind = row["workspace_kind"]
    if kind in ("worktree", "adopted") and row["workspace_path"]:
        held = row["workspace_path"]
        if claimant.bridge_path is None or not _path_within(claimant.bridge_path, held):
            mismatches.append(
                f"workspace: held {held}, claimant {claimant.bridge_path or '(unreported)'}"
            )
    elif kind == "clone" and row["workspace_id"]:
        held_id = row["workspace_id"]
        # A clone row is only ever recorded from an explicit `HUB_WORKSPACE`
        # join, so a claimant that did not name one is not in that clone.
        claimed = claimant.bridge_workspace_id if claimant.explicit else None
        if claimed != held_id:
            mismatches.append(f"workspace: held {held_id}, claimant {claimed or '(unreported)'}")
    for key, held, incoming in (
        ("harness", row["harness"], profile.harness),
        ("provider", row["provider"], profile.provider),
    ):
        if held != UNKNOWN and incoming != UNKNOWN and held != incoming:
            mismatches.append(f"{key}: held {held}, claimant {incoming}")
    if (
        row["model_source"] == ModelSource.ENV.value
        and profile.model_source == ModelSource.ENV
        and row["model"] != profile.model
    ):
        mismatches.append(f"model: held {row['model']}, claimant {profile.model}")
    return mismatches


# Evidence copied into an episode and its event: ages and IDs, never text.
_EVIDENCE_KEYS = (
    "redelivery_count",
    "last_redelivery_at",
    "last_redelivery_age_s",
    "failed_task_call_count",
    "last_failed_task_call_at",
    "last_failed_task_call_age_s",
    "threshold_s",
    "silence_s",
    "last_call",
    "last_call_age_s",
    "holding",
    "heartbeat_age_s",
    "task_id",
    "progress_age_s",
    "session",
    "unattempted_events",
    "stale_events",
)


def _stall_evidence(assessment: Mapping[str, Any]) -> dict[str, Any]:
    return {key: assessment[key] for key in _EVIDENCE_KEYS if key in assessment}


def _cleared_reason(row: Row, report: Mapping[str, Any], first_sweep: bool) -> str:
    """Why an open episode no longer holds, for the report."""

    if first_sweep:
        return "hub_restarted"
    if row["workflow_id"] != report["workflow_id"]:
        return "workflow_changed"
    status = report["workflow_status"]
    if status == WorkflowStatus.DONE.value:
        return "workflow_done"
    if status == WorkflowStatus.ABANDONED.value:
        return "workflow_abandoned"
    if status == WorkflowStatus.PAUSED.value:
        return "workflow_paused"
    if row["role"] == "worker":
        assessment = report["agents"].get(row["actor"])
        if assessment is None:
            return "agent_removed"
        if assessment.get("suppressed") in ("released", "lost", "detached"):
            return str(assessment["suppressed"])
        if assessment.get("instance") != row["instance"]:
            return "superseded"
    return "recovered"


def _operator_notice(row: Row) -> dict[str, Any]:
    payload = _json_object(row["payload_json"]) or {}
    return {
        "id": row["id"],
        "workflow_id": row["workflow_id"],
        "agent": row["agent"],
        "kind": row["kind"],
        "exit_code": payload.get("exit_code"),
        "last_harness_error": payload.get("last_harness_error"),
        "attempts": payload.get("attempts"),
        "next_retry_at": payload.get("next_retry_at"),
        "raised_at": row["created"],
        "updated_at": row["updated"],
        "cleared": row["cleared"],
        "cleared_reason": row["cleared_reason"],
    }


def _stall_episode(row: Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "workflow_id": row["workflow_id"],
        "role": row["role"],
        "actor": row["actor"],
        "instance": row["instance"],
        "task_id": row["task_id"],
        "started": row["started"],
        "assessed": row["assessed"],
        "cleared": row["cleared"],
        "cleared_reason": row["cleared_reason"],
        "reasons": json.loads(row["reasons_json"]),
        "evidence": json.loads(row["evidence_json"]),
        "event_id": row["event_id"],
        "escalation_question_id": row["escalation_question_id"],
    }


def _placeholders(values: Sequence[object]) -> str:
    return ", ".join("?" * len(values))


def _parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _age_seconds(value: str | None, now: datetime) -> float | None:
    if not value:
        return None
    return max(0.0, (now - _parse_timestamp(value)).total_seconds())
