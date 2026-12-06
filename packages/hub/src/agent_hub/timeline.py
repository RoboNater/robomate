"""Read-only, payload-free operator timeline projection (M4 Step 6b, #724).

Projects interleaved hub records across workflow, event, task, decision,
message, gate_reading, operator_question and agent_closeout_report inside one
SQLite read transaction (stable snapshot) using closed-set labels and validated
identifiers/SHAs/PR URLs only.

By default, never emits untrusted prose (decision summaries/keys/rationales,
task titles/instructions, question/answer/withdrawal text, worker progress,
report prose or raw event payloads). With `notes=True`, attaches only each
`task_progress` note at its event record and each task's title at its task
record, rendered escaped, single-line and bounded to 160 columns with `...`,
under the fixed label `untrusted agent text`.
"""

from __future__ import annotations

import base64
import binascii
import heapq
import json
import math
import re
from collections.abc import Iterable, Mapping
from contextlib import suppress
from sqlite3 import Connection, Row
from typing import Any

from agent_hub_common import (
    EventKind,
    EventState,
    ImplementerOutcome,
    MetaKeys,
    ReviewerVerdict,
    StandingRole,
    TaskRole,
    TaskState,
    WorkflowStatus,
)

from .closeout_export import single_line
from .merge_gate import CiStatus, Mergeable, PrState
from .run_report import validate_run_id
from .stored_results import read_result

TIMELINE_SOURCES: tuple[str, ...] = (
    "closeout_report",
    "decision",
    "event",
    "gate_reading",
    "message",
    "operator_question",
    "task",
    "workflow",
)
_TIMELINE_SOURCE_SET = frozenset(TIMELINE_SOURCES)

DEFAULT_TIMELINE_LIMIT = 100
MAX_TIMELINE_LIMIT = 500
MAX_FOLLOW_WAIT_S = 60.0
# Matches cli._STATUS_NOTE_WIDTH (160 columns with "..." truncation marker).
TIMELINE_NOTE_WIDTH = 160
UNTRUSTED_LABEL = "untrusted agent text"
UNKNOWN_LABEL = "unknown"

_WORKFLOW_STATUSES = frozenset(item.value for item in WorkflowStatus)
_TASK_ROLES = frozenset(item.value for item in TaskRole)
_TASK_STATES = frozenset(item.value for item in TaskState)
_EVENT_KINDS = frozenset(item.value for item in EventKind)
_EVENT_STATES = frozenset(item.value for item in EventState)
_STANDING_ROLES = frozenset(item.value for item in StandingRole)
_IMPLEMENTER_OUTCOMES = frozenset(item.value for item in ImplementerOutcome)
_REVIEWER_VERDICTS = frozenset(item.value for item in ReviewerVerdict)
_PR_STATES = frozenset(item.value for item in PrState) | {UNKNOWN_LABEL}
_CI_STATES = frozenset(item.value for item in CiStatus) | {UNKNOWN_LABEL}
_MERGEABLE_STATES = frozenset(item.value for item in Mergeable)
_MERGE_STATE_STATUSES = frozenset(
    {"BEHIND", "BLOCKED", "CLEAN", "DIRTY", "DRAFT", "HAS_HOOKS", "UNKNOWN", "UNSTABLE"}
)
_MESSAGE_DIRECTIONS = frozenset({"to_alice", "from_alice"})
_MESSAGE_KINDS = frozenset(
    {
        "join",
        "check_in",
        "checkin",
        "assignment",
        "progress",
        "question",
        "reply",
        "result",
        "state_override",
        "closeout_report",
    }
)
# Only records whose NULL run always means hub-level keep the `hub` scope:
# host pauses are always written without a run, and `agent_released` arrived
# with run attribution (#723), so no earlier rows can exist. Every other
# record without a stored run is labelled `no_run` (#759).
_HUB_SCOPED_EVENT_KINDS = frozenset(
    {
        EventKind.HOST_PAUSED.value,
        EventKind.AGENT_RELEASED.value,
    }
)
_CLOSEOUT_TIMINGS = frozenset({"collected_before_closeout", "after_closeout"})
_STALL_ACTIONS = frozenset({"operator_question", "question_withdrawn"})
_CLEARED_REASONS = frozenset(
    {
        "hub_restarted",
        "workflow_changed",
        "workflow_done",
        "workflow_abandoned",
        "workflow_paused",
        "agent_removed",
        "released",
        "lost",
        "detached",
        "superseded",
        "recovered",
    }
)
_TASK_PROGRESS_DIAGNOSTICS = frozenset({"repeated_assignment"})

_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SHA64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PR_URL_RE = re.compile(
    r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/pull/([1-9][0-9]*)$"
)
_MR_URL_RE = re.compile(
    r"^https://[A-Za-z0-9.-]+/(?:[A-Za-z0-9._-]+/)+-/merge_requests/([1-9][0-9]*)$"
)
# ASCII digits only: a date line is built from these validated digits and never
# from raw stored text.
_ISO_TIMESTAMP_RE = re.compile(r"^([0-9]{4}-[0-9]{2}-[0-9]{2})T([0-9]{2}:[0-9]{2}:[0-9]{2})")

# Fixed SQL table and row-id/timestamp columns per source.
_SOURCE_SPECS: dict[str, tuple[str, str, str, bool]] = {
    # source: (table, id_col, ts_col, has_workflow_id)
    "closeout_report": ("agent_closeout_report", "rowid", "submitted_at", True),
    "decision": ("decision", "id", "ts", True),
    "event": ("event", "id", "ts", True),
    "gate_reading": ("gate_reading", "id", "ts", True),
    "message": ("message", "id", "ts", True),
    "operator_question": ("operator_question", "id", "asked", True),
    "task": ("task", "rowid", "created", True),
    "workflow": ("workflow", "rowid", "created", True),
}


def format_untrusted_text(value: str) -> str:
    """Escape controls, flatten line breaks, and cap to 160 columns with `...`."""

    escaped = single_line(value)
    if len(escaped) <= TIMELINE_NOTE_WIDTH:
        return escaped
    return escaped[: TIMELINE_NOTE_WIDTH - 3] + "..."


def encode_cursor(ts: str, source: str, row_id: int) -> str:
    """Encode a stable timeline pagination cursor."""

    payload = json.dumps(
        {"v": 1, "ts": ts, "source": source, "id": row_id},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")


def decode_cursor(cursor: object) -> tuple[str, str, int]:
    """Validate and decode a timeline pagination cursor."""

    if not isinstance(cursor, str) or not cursor or len(cursor) > 512:
        raise ValueError("invalid timeline cursor")
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise ValueError("invalid timeline cursor") from exc
    if not isinstance(data, dict) or set(data.keys()) != {"v", "ts", "source", "id"}:
        raise ValueError("invalid timeline cursor")
    if data["v"] != 1:
        raise ValueError("invalid timeline cursor")
    ts = data["ts"]
    source = data["source"]
    row_id = data["id"]
    if (
        not isinstance(ts, str)
        or not ts
        or not isinstance(source, str)
        or source not in _TIMELINE_SOURCE_SET
        or not isinstance(row_id, int)
        or isinstance(row_id, bool)
        or row_id < 1
    ):
        raise ValueError("invalid timeline cursor")
    return ts, source, row_id


def validate_watermarks(raw: object) -> dict[str, int]:
    """Validate per-source ID watermarks for follow/reconnect."""

    if not isinstance(raw, dict):
        raise ValueError("invalid timeline watermarks; expected an object")
    unknown = set(raw.keys()) - _TIMELINE_SOURCE_SET
    if unknown:
        raise ValueError(f"invalid timeline watermark source(s): {', '.join(sorted(unknown))}")
    result: dict[str, int] = {source: 0 for source in TIMELINE_SOURCES}
    for key, value in raw.items():
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"invalid timeline watermark for {key}; expected non-negative integer")
        result[key] = value
    return result


def validate_limit(limit: object) -> int:
    if limit is None:
        return DEFAULT_TIMELINE_LIMIT
    if (
        not isinstance(limit, int)
        or isinstance(limit, bool)
        or not 1 <= limit <= MAX_TIMELINE_LIMIT
    ):
        raise ValueError(f"limit must be an integer between 1 and {MAX_TIMELINE_LIMIT}")
    return limit


def validate_tail(tail: object) -> int:
    if not isinstance(tail, int) or isinstance(tail, bool) or not 1 <= tail <= MAX_TIMELINE_LIMIT:
        raise ValueError(f"tail must be an integer between 1 and {MAX_TIMELINE_LIMIT}")
    return tail


def validate_wait_s(wait_s: object) -> float:
    if wait_s is None:
        return 0.0
    if (
        not isinstance(wait_s, (int, float))
        or isinstance(wait_s, bool)
        or not math.isfinite(wait_s)
        or not 0.0 <= float(wait_s) <= MAX_FOLLOW_WAIT_S
    ):
        raise ValueError(f"wait_s must be a finite number between 0 and {MAX_FOLLOW_WAIT_S:g}")
    return float(wait_s)


def _closed(value: object, allowed: frozenset[str]) -> str:
    return value if isinstance(value, str) and value in allowed else UNKNOWN_LABEL


def _optional_closed(value: object, allowed: frozenset[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _identifier(value: object, *, allow_done_policy: bool = False) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if allow_done_policy and value in ("done policy", "abandon policy"):
        return value
    return value if _IDENTIFIER_RE.fullmatch(value) else UNKNOWN_LABEL


def _id_token(value: object) -> str | None:
    return value if isinstance(value, str) and _ID_RE.fullmatch(value) else None


def _sha40(value: object) -> str | None:
    return value.lower() if isinstance(value, str) and _SHA40_RE.fullmatch(value) else None


def _sha64(value: object) -> str | None:
    return value.lower() if isinstance(value, str) and _SHA64_RE.fullmatch(value) else None


def _pr_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().rstrip("/")
    if _PR_URL_RE.fullmatch(text) or _MR_URL_RE.fullmatch(text):
        return text
    return None


def _pr_ref(url: str | None) -> str | None:
    if not url:
        return None
    match = _PR_URL_RE.fullmatch(url)
    if match:
        return f"PR #{match.group(1)}"
    match = _MR_URL_RE.fullmatch(url)
    if match:
        return f"MR !{match.group(1)}"
    return None


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _bool_or_none(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    return None


def _float_or_none(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _json_dict(raw: object) -> dict[str, Any]:
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_message_kind(parts_json: object) -> str:
    if not isinstance(parts_json, str):
        return UNKNOWN_LABEL
    try:
        parts = json.loads(parts_json)
    except ValueError:
        return UNKNOWN_LABEL
    if not isinstance(parts, list):
        return UNKNOWN_LABEL
    for part in parts:
        if not isinstance(part, dict):
            continue
        meta = part.get("metadata")
        if isinstance(meta, dict):
            kind = meta.get(MetaKeys.KIND.value) or meta.get("hub.kind")
            if isinstance(kind, str):
                return kind if kind in _MESSAGE_KINDS else UNKNOWN_LABEL
    return UNKNOWN_LABEL


def _scope_fields(
    workflow_id: str | None,
    workflow_runs: Mapping[str, str],
    *,
    is_hub_scoped: bool = False,
) -> tuple[str, str | None]:
    if workflow_id is not None:
        return "run", workflow_runs.get(workflow_id)
    if is_hub_scoped:
        return "hub", None
    return "no_run", None


def _project_workflow(row: Row, workflow_runs: Mapping[str, str]) -> dict[str, Any]:
    run_id = row["run_id"] if isinstance(row["run_id"], str) else None
    snapshot: dict[str, Any] = {
        "status": _closed(row["status"], _WORKFLOW_STATUSES),
    }
    branch = _identifier(row["branch"])
    if branch is not None and branch != UNKNOWN_LABEL:
        snapshot["branch"] = branch
    pr_url = _pr_url(row["pr_url"])
    if pr_url is not None:
        snapshot["pr_url"] = pr_url
    approved_sha = _sha40(row["approved_sha"])
    if approved_sha is not None:
        snapshot["approved_sha"] = approved_sha
    merged_sha = _sha40(row["delivery_merged_sha"])
    if merged_sha is not None:
        snapshot["delivery_merged_sha"] = merged_sha
    record: dict[str, Any] = {
        "ts": str(row["created"]),
        "source": "workflow",
        "row_id": int(row["row_id"]),
        "kind": "workflow",
        "scope": "run",
        "run_id": run_id,
        "snapshot": snapshot,
    }
    sha = _sha64(row["statement_sha256"])
    if sha is not None:
        record["statement_sha256"] = sha
    return record


def _project_event(
    row: Row,
    workflow_runs: Mapping[str, str],
    task_roles: Mapping[str, str],
    *,
    notes: bool,
) -> dict[str, Any]:
    raw_kind = row["kind"]
    kind = _closed(raw_kind, _EVENT_KINDS)
    state = _closed(row["state"], _EVENT_STATES)
    workflow_id = str(row["workflow_id"]) if row["workflow_id"] is not None else None
    is_hub = workflow_id is None and kind in _HUB_SCOPED_EVENT_KINDS
    scope, run_id = _scope_fields(workflow_id, workflow_runs, is_hub_scoped=is_hub)
    payload = _json_dict(row["payload_json"])

    record: dict[str, Any] = {
        "ts": str(row["ts"]),
        "source": "event",
        "row_id": int(row["row_id"]),
        "kind": kind,
        "scope": scope,
        "run_id": run_id,
        "state": state,
        "delivery_attempts": int(row["delivery_attempts"] or 0),
    }
    if row["delivered_at"] is not None:
        record["delivered_at"] = str(row["delivered_at"])
    if row["acked_at"] is not None:
        record["acked_at"] = str(row["acked_at"])

    # Extract only closed-set fields and validated IDs/SHAs/PR URLs per event kind.
    if kind == EventKind.WORK_SUBMITTED.value:
        payload_run = payload.get("run_id")
        if isinstance(payload_run, str) and record["run_id"] is None:
            with suppress(ValueError):
                record["run_id"] = validate_run_id(payload_run)
        stmt_sha = _sha64(payload.get("statement_sha256"))
        if stmt_sha is not None:
            record["statement_sha256"] = stmt_sha
    elif kind == EventKind.AGENT_CHECKED_IN.value:
        agent = _identifier(payload.get("agent"))
        if agent is not None:
            record["agent"] = agent
        standing_role = _optional_closed(payload.get("standing_role"), _STANDING_ROLES)
        if standing_role is not None:
            record["role"] = standing_role
        harness = _identifier(payload.get("harness"))
        if harness is not None:
            record["harness"] = harness
    elif kind == EventKind.AGENT_RELEASED.value:
        agent = _identifier(payload.get("agent"))
        if agent is not None:
            record["agent"] = agent
        released_by = _identifier(payload.get("released_by"), allow_done_policy=True)
        if released_by is not None:
            record["released_by"] = released_by
    elif kind in (EventKind.TASK_COMPLETED, EventKind.TASK_FAILED, EventKind.TASK_CANCELED):
        task_id = _id_token(payload.get("task_id"))
        if task_id is not None:
            record["task_id"] = task_id
        agent = _identifier(payload.get("agent") or payload.get("assignee"))
        if agent is not None:
            record["agent"] = agent
        raw_role = payload.get("role") or (task_roles.get(task_id) if task_id is not None else None)
        role = _optional_closed(raw_role, _TASK_ROLES)
        if role is not None:
            record["role"] = role
        if kind == EventKind.TASK_CANCELED and payload.get("actor") == "operator":
            record["actor"] = "operator"
        result_obj = payload.get("result")
        result_map = result_obj if isinstance(result_obj, dict) else payload
        outcome = _optional_closed(result_map.get("outcome"), _IMPLEMENTER_OUTCOMES)
        if outcome is not None:
            record["outcome"] = outcome
        verdict = _optional_closed(result_map.get("verdict"), _REVIEWER_VERDICTS)
        if verdict is not None:
            record["verdict"] = verdict
        pr_url = _pr_url(result_map.get("pr_url"))
        if pr_url is not None:
            record["pr_url"] = pr_url
        head_sha = _sha40(result_map.get("reviewed_head_sha") or result_map.get("head_sha"))
        if head_sha is not None:
            record["head_sha"] = head_sha
    elif kind == EventKind.TASK_PROGRESS.value:
        task_id = _id_token(payload.get("task_id"))
        if task_id is not None:
            record["task_id"] = task_id
        agent = _identifier(payload.get("agent"))
        if agent is not None:
            record["agent"] = agent
        diagnostic = _optional_closed(payload.get("diagnostic"), _TASK_PROGRESS_DIAGNOSTICS)
        if diagnostic is not None:
            record["diagnostic"] = diagnostic
        if notes:
            raw_note = payload.get("note")
            if isinstance(raw_note, str) and raw_note:
                record["untrusted"] = {
                    "kind": "progress_note",
                    "label": UNTRUSTED_LABEL,
                    "text": format_untrusted_text(raw_note),
                }
    elif kind == EventKind.WORKER_QUESTION.value:
        task_id = _id_token(payload.get("task_id"))
        if task_id is not None:
            record["task_id"] = task_id
        agent = _identifier(payload.get("agent"))
        if agent is not None:
            record["agent"] = agent
        msg_id = _int_or_none(payload.get("message_id"))
        if msg_id is not None:
            record["message_id"] = msg_id
    elif kind == EventKind.USER_ANSWERED.value:
        qid = _int_or_none(payload.get("question_id"))
        if qid is not None:
            record["question_id"] = qid
    elif kind in (EventKind.LEASE_EXPIRED.value, EventKind.AGENT_LOST.value):
        agent = _identifier(payload.get("agent"))
        if agent is not None:
            record["agent"] = agent
        task_id = _id_token(payload.get("task_id"))
        if task_id is not None:
            record["task_id"] = task_id
    elif kind == EventKind.AGENT_STALLED.value:
        agent = _identifier(payload.get("agent"))
        if agent is not None:
            record["agent"] = agent
        task_id = _id_token(payload.get("task_id"))
        if task_id is not None:
            record["task_id"] = task_id
        episode_id = _int_or_none(payload.get("episode_id"))
        if episode_id is not None:
            record["episode_id"] = episode_id
    elif kind == EventKind.STALL_ACTION.value:
        action = _optional_closed(payload.get("action"), _STALL_ACTIONS)
        if action is not None:
            record["action"] = action
        qid = _int_or_none(payload.get("question_id"))
        if qid is not None:
            record["question_id"] = qid
        cleared = _optional_closed(payload.get("cleared_reason"), _CLEARED_REASONS)
        if cleared is not None:
            record["cleared_reason"] = cleared
        agent = _identifier(payload.get("agent") or payload.get("actor"))
        if agent is not None:
            record["agent"] = agent
    elif kind == EventKind.HOST_PAUSED.value:
        jump = _float_or_none(payload.get("clock_jump_s"))
        if jump is not None:
            record["clock_jump_s"] = jump
        shifted = _int_or_none(payload.get("shifted_task_leases"))
        if shifted is not None:
            record["shifted_task_leases"] = shifted
    elif kind == EventKind.CLOSEOUT_REPORT_SUBMITTED.value:
        author = _identifier(payload.get("author"))
        if author is not None:
            record["author"] = author
        report_id = _id_token(payload.get("report_id"))
        if report_id is not None:
            record["report_id"] = report_id
    elif kind in (EventKind.CI_SETTLED.value, EventKind.CI_WATCH_EXPIRED.value):
        pr_url = _pr_url(payload.get("pr_url"))
        if pr_url is not None:
            record["pr_url"] = pr_url
        head_sha = _sha40(payload.get("head_sha"))
        if head_sha is not None:
            record["head_sha"] = head_sha
        ci = _optional_closed(payload.get("ci"), _CI_STATES)
        if ci is not None:
            record["ci"] = ci

    return record


def _project_task(row: Row, workflow_runs: Mapping[str, str], *, notes: bool) -> dict[str, Any]:
    workflow_id = str(row["workflow_id"]) if row["workflow_id"] is not None else None
    scope, run_id = _scope_fields(workflow_id, workflow_runs)
    role = _closed(row["role"], _TASK_ROLES)
    state = _closed(row["state"], _TASK_STATES)
    snapshot: dict[str, Any] = {
        "state": state,
        "as_of": str(row["updated"]),
    }
    parsed = read_result(row)
    if parsed is not None:
        outcome = getattr(parsed, "outcome", None)
        if outcome is not None:
            closed_outcome = _optional_closed(str(outcome), _IMPLEMENTER_OUTCOMES)
            if closed_outcome is not None:
                snapshot["outcome"] = closed_outcome
        verdict = getattr(parsed, "verdict", None)
        if verdict is not None:
            closed_verdict = _optional_closed(str(verdict), _REVIEWER_VERDICTS)
            if closed_verdict is not None:
                snapshot["verdict"] = closed_verdict
        pr_url = _pr_url(getattr(parsed, "pr_url", None))
        if pr_url is not None:
            snapshot["pr_url"] = pr_url
        sha = _sha40(
            getattr(parsed, "reviewed_head_sha", None) or getattr(parsed, "head_sha", None)
        )
        if sha is not None:
            snapshot["head_sha"] = sha

    record: dict[str, Any] = {
        "ts": str(row["created"]),
        "source": "task",
        "row_id": int(row["row_id"]),
        "kind": "task",
        "scope": scope,
        "run_id": run_id,
        "task_id": _id_token(row["id"]) or UNKNOWN_LABEL,
        "role": role,
        "snapshot": snapshot,
    }
    assignee = _identifier(row["assignee"])
    if assignee is not None:
        record["assignee"] = assignee
    source_event_id = _int_or_none(row["source_event_id"])
    if source_event_id is not None:
        record["source_event_id"] = source_event_id
    pr_head_sha = _sha40(row["pr_head_sha"])
    if pr_head_sha is not None:
        record["pr_head_sha"] = pr_head_sha

    if notes:
        raw_title = row["title"]
        if isinstance(raw_title, str) and raw_title:
            record["untrusted"] = {
                "kind": "task_title",
                "label": UNTRUSTED_LABEL,
                "text": format_untrusted_text(raw_title),
            }
    return record


def _project_decision(row: Row, workflow_runs: Mapping[str, str]) -> dict[str, Any]:
    workflow_id = str(row["workflow_id"]) if row["workflow_id"] is not None else None
    scope, run_id = _scope_fields(workflow_id, workflow_runs, is_hub_scoped=False)
    record: dict[str, Any] = {
        "ts": str(row["ts"]),
        "source": "decision",
        "row_id": int(row["row_id"]),
        "kind": "decision",
        "scope": scope,
        "run_id": run_id,
        "decision_id": int(row["row_id"]),
    }
    actor = _identifier(row["actor"])
    if actor is not None:
        record["actor"] = actor
    return record


def _project_message(row: Row, workflow_runs: Mapping[str, str]) -> dict[str, Any]:
    workflow_id = str(row["workflow_id"]) if row["workflow_id"] is not None else None
    msg_kind = _extract_message_kind(row["parts_json"])
    scope, run_id = _scope_fields(workflow_id, workflow_runs)
    record: dict[str, Any] = {
        "ts": str(row["ts"]),
        "source": "message",
        "row_id": int(row["row_id"]),
        "kind": msg_kind,
        "scope": scope,
        "run_id": run_id,
        "message_id": int(row["row_id"]),
        "direction": _closed(row["direction"], _MESSAGE_DIRECTIONS),
    }
    sender = _identifier(row["sender"])
    if sender is not None:
        record["sender"] = sender
    task_id = _id_token(row["task_id"])
    if task_id is not None:
        record["task_id"] = task_id
    return record


def _project_gate_reading(row: Row, workflow_runs: Mapping[str, str]) -> dict[str, Any]:
    workflow_id = str(row["workflow_id"]) if row["workflow_id"] is not None else None
    scope, run_id = _scope_fields(workflow_id, workflow_runs, is_hub_scoped=False)
    record: dict[str, Any] = {
        "ts": str(row["ts"]),
        "source": "gate_reading",
        "row_id": int(row["row_id"]),
        "kind": "gate_reading",
        "scope": scope,
        "run_id": run_id,
        "gate_reading_id": int(row["row_id"]),
    }
    pr_url = _pr_url(row["pr_url"])
    if pr_url is not None:
        record["pr_url"] = pr_url
    pr_state = _optional_closed(row["pr_state"], _PR_STATES)
    if pr_state is not None:
        record["pr_state"] = pr_state
    ci = _optional_closed(row["ci"], _CI_STATES)
    if ci is not None:
        record["ci"] = ci
    mergeable = _optional_closed(row["mergeable"], _MERGEABLE_STATES)
    if mergeable is not None:
        record["mergeable"] = mergeable
    merge_state_status = _optional_closed(row["merge_state_status"], _MERGE_STATE_STATUSES)
    if merge_state_status is not None:
        record["merge_state_status"] = merge_state_status
    head_matches = _bool_or_none(row["head_matches"])
    if head_matches is not None:
        record["head_matches"] = head_matches
    base_behind_main = _bool_or_none(row["base_behind_main"])
    if base_behind_main is not None:
        record["base_behind_main"] = base_behind_main
    expected_sha = _sha40(row["expected_head_sha"])
    if expected_sha is not None:
        record["expected_head_sha"] = expected_sha
    current_sha = _sha40(row["current_head_sha"])
    if current_sha is not None:
        record["current_head_sha"] = current_sha
    merged_sha = _sha40(row["merged_sha"])
    if merged_sha is not None:
        record["merged_sha"] = merged_sha
    error_code = _int_or_none(row["error_code"])
    if error_code is not None:
        record["error_code"] = error_code
    return record


def _project_operator_question(row: Row, workflow_runs: Mapping[str, str]) -> dict[str, Any]:
    workflow_id = str(row["workflow_id"]) if row["workflow_id"] is not None else None
    scope, run_id = _scope_fields(workflow_id, workflow_runs)
    if row["withdrawn"] is not None:
        state = "withdrawn"
    elif row["answered"] is not None:
        state = "answered"
    else:
        state = "open"
    record: dict[str, Any] = {
        "ts": str(row["asked"]),
        "source": "operator_question",
        "row_id": int(row["row_id"]),
        "kind": "operator_question",
        "scope": scope,
        "run_id": run_id,
        "question_id": int(row["row_id"]),
        "state": state,
    }
    actor = _identifier(row["actor"])
    if actor is not None:
        record["actor"] = actor
    waiting_task = _id_token(row["waiting_on_task_id"])
    if waiting_task is not None:
        record["waiting_on_task_id"] = waiting_task
    waiting_agent = _identifier(row["waiting_on_agent"])
    if waiting_agent is not None:
        record["waiting_on_agent"] = waiting_agent
    if state == "answered":
        record["answered_at"] = str(row["answered"])
        answered_by = _identifier(row["answered_by"])
        if answered_by is not None:
            record["answered_by"] = answered_by
    elif state == "withdrawn":
        record["withdrawn_at"] = str(row["withdrawn"])
        withdrawn_by = _identifier(row["withdrawn_by"])
        if withdrawn_by is not None:
            record["withdrawn_by"] = withdrawn_by
        settling_id = _int_or_none(row["settling_event_id"])
        if settling_id is not None:
            record["settling_event_id"] = settling_id
    return record


def _project_closeout_report(row: Row, workflow_runs: Mapping[str, str]) -> dict[str, Any]:
    workflow_id = str(row["workflow_id"]) if row["workflow_id"] is not None else None
    scope, run_id = _scope_fields(workflow_id, workflow_runs)
    record: dict[str, Any] = {
        "ts": str(row["submitted_at"]),
        "source": "closeout_report",
        "row_id": int(row["row_id"]),
        "kind": "closeout_report",
        "scope": scope,
        "run_id": run_id,
        "timing": _closed(row["timing"], _CLOSEOUT_TIMINGS),
    }
    author = _identifier(row["author"])
    if author is not None:
        record["author"] = author
    report_id = _id_token(row["report_id"])
    if report_id is not None:
        record["report_id"] = report_id
    return record


def _select_columns(source: str) -> str:
    if source == "workflow":
        return (
            "rowid AS row_id, id, run_id, status, statement_sha256, branch, created,"
            " pr_url, approved_sha, delivery_merged_sha"
        )
    if source == "event":
        return (
            "id AS row_id, kind, payload_json, workflow_id, state,"
            " delivery_attempts, delivered_at, acked_at, ts"
        )
    if source == "task":
        return (
            "rowid AS row_id, id, workflow_id, assignee, role, title, state,"
            " result_json, created, updated, pr_head_sha, source_event_id"
        )
    if source == "decision":
        return "id AS row_id, ts, actor, workflow_id"
    if source == "message":
        return "id AS row_id, task_id, workflow_id, sender, direction, parts_json, ts"
    if source == "gate_reading":
        return (
            "id AS row_id, ts, workflow_id, pr_url, expected_head_sha, current_head_sha,"
            " pr_state, head_matches, ci, mergeable, merge_state_status,"
            " base_behind_main, error_code, merged_sha"
        )
    if source == "operator_question":
        return (
            "id AS row_id, workflow_id, asked, actor, answered, answered_by,"
            " waiting_on_task_id, waiting_on_agent, withdrawn, withdrawn_by, settling_event_id"
        )
    if source == "closeout_report":
        return "rowid AS row_id, workflow_id, author, report_id, submitted_at, timing"
    raise ValueError(f"unknown timeline source {source!r}")


def _project_row(
    source: str,
    row: Row,
    workflow_runs: Mapping[str, str],
    task_roles: Mapping[str, str],
    *,
    notes: bool,
) -> dict[str, Any]:
    if source == "workflow":
        return _project_workflow(row, workflow_runs)
    if source == "event":
        return _project_event(row, workflow_runs, task_roles, notes=notes)
    if source == "task":
        return _project_task(row, workflow_runs, notes=notes)
    if source == "decision":
        return _project_decision(row, workflow_runs)
    if source == "message":
        return _project_message(row, workflow_runs)
    if source == "gate_reading":
        return _project_gate_reading(row, workflow_runs)
    if source == "operator_question":
        return _project_operator_question(row, workflow_runs)
    if source == "closeout_report":
        return _project_closeout_report(row, workflow_runs)
    raise ValueError(f"unknown timeline source {source!r}")


def _count_no_run(connection: Connection) -> int:
    """Count records with NULL workflow_id that are not hub-scoped."""

    total = 0
    total += int(
        connection.execute("SELECT COUNT(*) FROM decision WHERE workflow_id IS NULL").fetchone()[0]
    )
    total += int(
        connection.execute(
            "SELECT COUNT(*) FROM gate_reading WHERE workflow_id IS NULL"
        ).fetchone()[0]
    )
    placeholders = ", ".join("?" for _ in _HUB_SCOPED_EVENT_KINDS)
    hub_kinds = tuple(sorted(_HUB_SCOPED_EVENT_KINDS))
    total += int(
        connection.execute(
            "SELECT COUNT(*) FROM event"
            f" WHERE workflow_id IS NULL AND kind NOT IN ({placeholders})",
            hub_kinds,
        ).fetchone()[0]
    )
    total += int(
        connection.execute("SELECT COUNT(*) FROM message WHERE workflow_id IS NULL").fetchone()[0]
    )
    return total


def _snapshot_watermarks(connection: Connection) -> dict[str, int]:
    watermarks: dict[str, int] = {}
    for source in TIMELINE_SOURCES:
        table, id_col, _, _ = _SOURCE_SPECS[source]
        value = connection.execute(f"SELECT COALESCE(MAX({id_col}), 0) FROM {table}").fetchone()[0]
        watermarks[source] = int(value)
    return watermarks


def _query_source_cursor(
    connection: Connection,
    source: str,
    *,
    workflow_id: str | None,
    cursor_tuple: tuple[str, str, int] | None,
    limit: int,
    workflow_runs: Mapping[str, str],
    task_roles: Mapping[str, str],
    notes: bool,
) -> list[dict[str, Any]]:
    table, id_col, ts_col, _ = _SOURCE_SPECS[source]
    cols = _select_columns(source)
    clauses: list[str] = []
    params: list[Any] = []
    if workflow_id is not None:
        if source == "workflow":
            clauses.append("id = ?")
        else:
            clauses.append("workflow_id = ?")
        params.append(workflow_id)
    if cursor_tuple is not None:
        c_ts, c_source, c_id = cursor_tuple
        if source > c_source:
            clauses.append(f"{ts_col} >= ?")
            params.append(c_ts)
        elif source == c_source:
            clauses.append(f"({ts_col} > ? OR ({ts_col} = ? AND {id_col} > ?))")
            params.extend((c_ts, c_ts, c_id))
        else:
            clauses.append(f"{ts_col} > ?")
            params.append(c_ts)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT {cols} FROM {table}{where} ORDER BY {ts_col} ASC, {id_col} ASC LIMIT ?"
    params.append(limit + 1)
    rows = connection.execute(sql, params).fetchall()
    return [_project_row(source, row, workflow_runs, task_roles, notes=notes) for row in rows]


def _query_source_watermarks(
    connection: Connection,
    source: str,
    *,
    workflow_id: str | None,
    after_id: int,
    limit: int,
    workflow_runs: Mapping[str, str],
    task_roles: Mapping[str, str],
    notes: bool,
) -> list[dict[str, Any]]:
    table, id_col, _, _ = _SOURCE_SPECS[source]
    cols = _select_columns(source)
    clauses = [f"{id_col} > ?"]
    params: list[Any] = [after_id]
    if workflow_id is not None:
        if source == "workflow":
            clauses.append("id = ?")
        else:
            clauses.append("workflow_id = ?")
        params.append(workflow_id)
    sql = f"SELECT {cols} FROM {table} WHERE {' AND '.join(clauses)} ORDER BY {id_col} ASC LIMIT ?"
    params.append(limit + 1)
    rows = connection.execute(sql, params).fetchall()
    return [_project_row(source, row, workflow_runs, task_roles, notes=notes) for row in rows]


def _query_source_tail(
    connection: Connection,
    source: str,
    *,
    workflow_id: str | None,
    limit: int,
    workflow_runs: Mapping[str, str],
    task_roles: Mapping[str, str],
    notes: bool,
) -> list[dict[str, Any]]:
    """Read at most `limit` newest rows from one source, without a full-history scan."""

    table, id_col, ts_col, _ = _SOURCE_SPECS[source]
    cols = _select_columns(source)
    clauses: list[str] = []
    params: list[Any] = []
    if workflow_id is not None:
        if source == "workflow":
            clauses.append("id = ?")
        else:
            clauses.append("workflow_id = ?")
        params.append(workflow_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT {cols} FROM {table}{where} ORDER BY {ts_col} DESC, {id_col} DESC LIMIT ?"
    params.append(limit)
    rows = connection.execute(sql, params).fetchall()
    return [_project_row(source, row, workflow_runs, task_roles, notes=notes) for row in rows]


def read_timeline_page(
    connection: Connection,
    *,
    run_id: str | None = None,
    cursor: str | None = None,
    after_watermarks: dict[str, int] | None = None,
    tail: int | None = None,
    limit: int = DEFAULT_TIMELINE_LIMIT,
    notes: bool = False,
) -> dict[str, Any]:
    """Read one bounded timeline page inside the caller's read snapshot transaction.

    `cursor` pages walk history forward, `after_watermarks` pages return records
    written after a prior `watermarks` snapshot, and `tail=N` returns the last N
    matching records. Cursor and tail reads also report `start_watermarks`, the
    per-source ID snapshot of this page's read, so a follower starts there
    instead of at the last catch-up page's watermarks (#758); `watermarks`
    stays null on `has_more` cursor pages.
    """

    if cursor is not None and after_watermarks is not None:
        raise ValueError("give either cursor or after_watermarks, not both")
    if tail is not None and (cursor is not None or after_watermarks is not None):
        raise ValueError("give tail without cursor or after_watermarks")
    checked_limit = validate_limit(limit)
    checked_tail = validate_tail(tail) if tail is not None else None
    if not isinstance(notes, bool):
        raise ValueError("notes must be a boolean")

    target_workflow_id: str | None = None
    checked_run_id: str | None = None
    if run_id is not None:
        checked_run_id = validate_run_id(run_id)
        wf_row = connection.execute(
            "SELECT id, run_id FROM workflow WHERE run_id = ?", (checked_run_id,)
        ).fetchone()
        if wf_row is None:
            from .store import NotFoundError

            raise NotFoundError(f"unknown run {checked_run_id}")
        target_workflow_id = str(wf_row["id"])

    cursor_tuple = decode_cursor(cursor) if cursor is not None else None
    watermarks_in = validate_watermarks(after_watermarks) if after_watermarks is not None else None

    workflow_runs = {
        str(r["id"]): str(r["run_id"])
        for r in connection.execute("SELECT id, run_id FROM workflow").fetchall()
    }
    task_roles = {
        str(r["id"]): str(r["role"])
        for r in connection.execute("SELECT id, role FROM task").fetchall()
    }
    no_run_count = _count_no_run(connection)
    run_attribution_unavailable = no_run_count > 0
    excluded_no_run = no_run_count if target_workflow_id is not None else 0

    start_watermarks: dict[str, int] | None = None
    watermarks: dict[str, int] | None

    if checked_tail is not None:
        tail_merged: list[dict[str, Any]] = []
        for source in TIMELINE_SOURCES:
            tail_merged.extend(
                _query_source_tail(
                    connection,
                    source,
                    workflow_id=target_workflow_id,
                    limit=checked_tail,
                    workflow_runs=workflow_runs,
                    task_roles=task_roles,
                    notes=notes,
                )
            )
        # Each source's newest N contain the global newest N (a row outside its
        # source's top N has N newer source rows, hence N newer rows overall).
        tail_merged.sort(key=lambda r: (r["ts"], r["source"], r["row_id"]))
        items = tail_merged[-checked_tail:]
        has_more = False
        next_cursor = None
        start_watermarks = _snapshot_watermarks(connection)
        watermarks = dict(start_watermarks)
    elif watermarks_in is None:
        # The caller's first page: this snapshot is the safe place to start
        # follow from once every cursor page has been printed (#758).
        start_watermarks = _snapshot_watermarks(connection)
        merged: list[dict[str, Any]] = []
        for source in TIMELINE_SOURCES:
            merged.extend(
                _query_source_cursor(
                    connection,
                    source,
                    workflow_id=target_workflow_id,
                    cursor_tuple=cursor_tuple,
                    limit=checked_limit,
                    workflow_runs=workflow_runs,
                    task_roles=task_roles,
                    notes=notes,
                )
            )
        merged.sort(key=lambda r: (r["ts"], r["source"], r["row_id"]))
        has_more = len(merged) > checked_limit
        items = merged[:checked_limit]
        next_cursor = (
            encode_cursor(items[-1]["ts"], items[-1]["source"], items[-1]["row_id"])
            if has_more and items
            else None
        )
        watermarks = _snapshot_watermarks(connection) if not has_more else None
    else:
        by_source: dict[str, list[dict[str, Any]]] = {}
        total_new = 0
        for source in TIMELINE_SOURCES:
            source_items = _query_source_watermarks(
                connection,
                source,
                workflow_id=target_workflow_id,
                after_id=watermarks_in[source],
                limit=checked_limit,
                workflow_runs=workflow_runs,
                task_roles=task_roles,
                notes=notes,
            )
            by_source[source] = source_items
            total_new += len(source_items)

        watermarks = dict(watermarks_in)
        next_cursor = None
        if total_new <= checked_limit:
            items = []
            for source in TIMELINE_SOURCES:
                source_items = by_source[source]
                if source_items:
                    watermarks[source] = max(watermarks[source], int(source_items[-1]["row_id"]))
                    items.extend(source_items)
            items.sort(key=lambda r: (r["ts"], r["source"], r["row_id"]))
            has_more = False
        else:
            # Pop from the front of each source's row_id-ordered list using a
            # min-heap keyed by (ts, source, row_id). Every source's returned
            # items therefore form a contiguous row_id prefix, so advancing each
            # source watermark to its last popped row_id never skips a row even
            # across backward clock steps.
            indices = {source: 0 for source in TIMELINE_SOURCES}
            heap: list[tuple[str, str, int]] = []
            for source in TIMELINE_SOURCES:
                if by_source[source]:
                    first = by_source[source][0]
                    heapq.heappush(heap, (first["ts"], source, int(first["row_id"])))
            items = []
            while heap and len(items) < checked_limit:
                _, src, _ = heapq.heappop(heap)
                idx = indices[src]
                chosen = by_source[src][idx]
                items.append(chosen)
                watermarks[src] = int(chosen["row_id"])
                nxt = idx + 1
                indices[src] = nxt
                if nxt < len(by_source[src]):
                    nxt_item = by_source[src][nxt]
                    heapq.heappush(heap, (nxt_item["ts"], src, int(nxt_item["row_id"])))
            items.sort(key=lambda r: (r["ts"], r["source"], r["row_id"]))
            has_more = True

    return {
        "run_id": checked_run_id,
        "notes": notes,
        "items": items,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "watermarks": watermarks,
        "start_watermarks": start_watermarks,
        "excluded_no_run": excluded_no_run,
        "run_attribution_unavailable": run_attribution_unavailable,
    }


def _timestamp_match(ts: object) -> re.Match[str] | None:
    if isinstance(ts, str):
        return _ISO_TIMESTAMP_RE.match(ts)
    return None


def _utc_date(ts: object) -> str | None:
    match = _timestamp_match(ts)
    return match.group(1) if match is not None else None


def _short_time(ts: object) -> str:
    match = _timestamp_match(ts)
    return match.group(2) if match is not None else "??:??:??"


def _short_snapshot_time(ts: object, row_date: str | None) -> str:
    """Render a snapshot time, adding its date when it differs from the row's."""

    match = _timestamp_match(ts)
    if match is None:
        return "??:??:??"
    date, time = match.group(1), match.group(2)
    if row_date is not None and date != row_date:
        return f"{date}T{time}Z"
    return time


def _short_id(value: object) -> str:
    if isinstance(value, str):
        return value[:8]
    return UNKNOWN_LABEL


def _short_sha(value: object) -> str | None:
    if isinstance(value, str) and _SHA40_RE.fullmatch(value):
        return value[:7]
    return None


def format_timeline_record(record: Mapping[str, Any], *, scoped_to_run: bool = False) -> str:
    """Render one timeline record as a readable, single-line operator row."""

    row_date = _utc_date(record.get("ts"))
    parts: list[str] = [_short_time(record.get("ts"))]
    if not scoped_to_run:
        scope = record.get("scope")
        if scope == "hub":
            parts.append("[hub]")
        elif scope == "no_run":
            parts.append("[no run]")
        elif scope == "run" and isinstance(record.get("run_id"), str):
            parts.append(f"[run:{record['run_id']}]")

    source = record.get("source")
    kind = record.get("kind")

    if source == "workflow":
        run_id = record.get("run_id") or UNKNOWN_LABEL
        parts.append(f"run {run_id} created")
        snap = record.get("snapshot")
        if isinstance(snap, Mapping):
            snap_parts: list[str] = []
            if snap.get("status"):
                snap_parts.append(f"status={snap['status']}")
            if snap.get("branch"):
                snap_parts.append(f"branch={snap['branch']}")
            pr_ref = _pr_ref(snap.get("pr_url"))
            if pr_ref:
                snap_parts.append(pr_ref)
            sha = _short_sha(snap.get("delivery_merged_sha") or snap.get("approved_sha"))
            if sha:
                snap_parts.append(f"@ {sha}")
            if snap_parts:
                parts.append(f"[snapshot: {' '.join(snap_parts)}]")
    elif source == "task":
        role = record.get("role") or UNKNOWN_LABEL
        parts.append(str(role))
        if record.get("assignee"):
            parts.append(str(record["assignee"]))
        parts.append("task assigned")
        if record.get("task_id"):
            parts.append(f"task={_short_id(record['task_id'])}")
        assigned_sha = _short_sha(record.get("pr_head_sha"))
        if assigned_sha:
            parts.append(f"@ {assigned_sha}")
        snap = record.get("snapshot")
        if isinstance(snap, Mapping):
            snap_parts = []
            if snap.get("state"):
                snap_parts.append(f"state={snap['state']}")
            if snap.get("as_of"):
                snap_parts.append(f"as_of={_short_snapshot_time(snap['as_of'], row_date)}")
            if snap.get("verdict"):
                snap_parts.append(f"verdict={snap['verdict']}")
            elif snap.get("outcome"):
                snap_parts.append(f"outcome={snap['outcome']}")
            pr_ref = _pr_ref(snap.get("pr_url"))
            if pr_ref:
                snap_parts.append(pr_ref)
            sha = _short_sha(snap.get("head_sha"))
            if sha:
                snap_parts.append(f"@ {sha}")
            if snap_parts:
                parts.append(f"[snapshot: {' '.join(snap_parts)}]")
    elif source == "event":
        if kind in (EventKind.TASK_COMPLETED, EventKind.TASK_FAILED, EventKind.TASK_CANCELED):
            if record.get("role"):
                parts.append(str(record["role"]))
            if record.get("agent"):
                parts.append(str(record["agent"]))
            parts.append("task")
            parts.append(kind.removeprefix("task_"))
            if record.get("actor"):
                parts.append(f"by={record['actor']}")
            if record.get("verdict"):
                parts.append(f"verdict={record['verdict']}")
            elif record.get("outcome"):
                parts.append(f"outcome={record['outcome']}")
            pr_ref = _pr_ref(record.get("pr_url"))
            if pr_ref:
                parts.append(pr_ref)
            sha = _short_sha(record.get("head_sha"))
            if sha:
                parts.append(f"@ {sha}")
            if not record.get("role") and not record.get("agent") and record.get("task_id"):
                parts.append(f"task={_short_id(record['task_id'])}")
        elif kind == EventKind.AGENT_CHECKED_IN.value:
            parts.append("event agent_checked_in")
            if record.get("agent"):
                parts.append(f"agent={record['agent']}")
            if record.get("role"):
                parts.append(f"role={record['role']}")
            if record.get("harness"):
                parts.append(f"harness={record['harness']}")
        elif kind == EventKind.AGENT_RELEASED.value:
            parts.append("event agent_released")
            if record.get("agent"):
                parts.append(f"agent={record['agent']}")
            if record.get("released_by"):
                parts.append(f"by={record['released_by']}")
        elif kind == EventKind.TASK_PROGRESS.value:
            parts.append("event task_progress")
            if record.get("agent"):
                parts.append(f"agent={record['agent']}")
            if record.get("task_id"):
                parts.append(f"task={_short_id(record['task_id'])}")
            if record.get("diagnostic"):
                parts.append(f"diagnostic={record['diagnostic']}")
        elif kind == EventKind.WORK_SUBMITTED.value:
            parts.append("event work_submitted")
            if record.get("run_id"):
                parts.append(f"run={record['run_id']}")
        elif kind == EventKind.WORKER_QUESTION.value:
            parts.append("event worker_question")
            if record.get("agent"):
                parts.append(f"agent={record['agent']}")
            if record.get("task_id"):
                parts.append(f"task={_short_id(record['task_id'])}")
        elif kind == EventKind.USER_ANSWERED.value:
            parts.append("event user_answered")
            if record.get("question_id") is not None:
                parts.append(f"question=#{record['question_id']}")
        elif kind in (EventKind.LEASE_EXPIRED.value, EventKind.AGENT_LOST.value):
            parts.append(f"event {kind}")
            if record.get("agent"):
                parts.append(f"agent={record['agent']}")
            if record.get("task_id"):
                parts.append(f"task={_short_id(record['task_id'])}")
        elif kind == EventKind.AGENT_STALLED.value:
            parts.append("event agent_stalled")
            if record.get("agent"):
                parts.append(f"agent={record['agent']}")
            if record.get("task_id"):
                parts.append(f"task={_short_id(record['task_id'])}")
        elif kind == EventKind.STALL_ACTION.value:
            parts.append("event stall_action")
            if record.get("action"):
                parts.append(f"action={record['action']}")
            if record.get("question_id") is not None:
                parts.append(f"question=#{record['question_id']}")
            if record.get("cleared_reason"):
                parts.append(f"cleared={record['cleared_reason']}")
        elif kind == EventKind.HOST_PAUSED.value:
            parts.append("event host_paused")
            if record.get("clock_jump_s") is not None:
                parts.append(f"jump={record['clock_jump_s']:g}s")
            if record.get("shifted_task_leases") is not None:
                parts.append(f"shifted={record['shifted_task_leases']}")
        elif kind == EventKind.CLOSEOUT_REPORT_SUBMITTED.value:
            parts.append("event closeout_report_submitted")
            if record.get("author"):
                parts.append(f"author={record['author']}")
        elif kind in (EventKind.CI_SETTLED.value, EventKind.CI_WATCH_EXPIRED.value):
            parts.append(f"event {kind}")
            if record.get("ci"):
                parts.append(f"ci={record['ci']}")
            pr_ref = _pr_ref(record.get("pr_url"))
            if pr_ref:
                parts.append(pr_ref)
            sha = _short_sha(record.get("head_sha"))
            if sha:
                parts.append(f"@ {sha}")
        else:
            parts.append(f"event {kind or UNKNOWN_LABEL}")
            if record.get("state"):
                parts.append(f"state={record['state']}")
    elif source == "decision":
        parts.append(f"decision #{record.get('decision_id', record.get('row_id', '?'))}")
        if record.get("actor"):
            parts.append(f"actor={record['actor']}")
    elif source == "message":
        parts.append(f"message #{record.get('message_id', record.get('row_id', '?'))}")
        parts.append(str(record.get("direction") or UNKNOWN_LABEL))
        parts.append(str(kind or UNKNOWN_LABEL))
        if record.get("sender"):
            parts.append(f"sender={record['sender']}")
        if record.get("task_id"):
            parts.append(f"task={_short_id(record['task_id'])}")
    elif source == "gate_reading":
        parts.append(f"gate #{record.get('gate_reading_id', record.get('row_id', '?'))}")
        pr_ref = _pr_ref(record.get("pr_url"))
        if pr_ref:
            parts.append(pr_ref)
        if record.get("pr_state"):
            parts.append(f"pr={record['pr_state']}")
        if record.get("ci"):
            parts.append(f"ci={record['ci']}")
        if record.get("mergeable"):
            parts.append(f"mergeable={record['mergeable']}")
        if record.get("head_matches") is not None:
            parts.append(f"head_matches={str(record['head_matches']).lower()}")
        sha = _short_sha(record.get("current_head_sha") or record.get("expected_head_sha"))
        if sha:
            parts.append(f"@ {sha}")
        merged_sha = _short_sha(record.get("merged_sha"))
        if merged_sha:
            parts.append(f"merged={merged_sha}")
    elif source == "operator_question":
        parts.append(f"question #{record.get('question_id', record.get('row_id', '?'))}")
        parts.append(str(record.get("state") or UNKNOWN_LABEL))
        if record.get("actor"):
            parts.append(f"actor={record['actor']}")
        if record.get("state") == "answered":
            if record.get("answered_by"):
                parts.append(f"by={record['answered_by']}")
            if record.get("answered_at"):
                parts.append(f"at={record['answered_at']}")
        elif record.get("state") == "withdrawn":
            if record.get("withdrawn_by"):
                parts.append(f"by={record['withdrawn_by']}")
            if record.get("withdrawn_at"):
                parts.append(f"at={record['withdrawn_at']}")
            if record.get("settling_event_id") is not None:
                parts.append(f"settling_event=#{record['settling_event_id']}")
        if record.get("waiting_on_task_id"):
            parts.append(f"task={_short_id(record['waiting_on_task_id'])}")
        if record.get("waiting_on_agent"):
            parts.append(f"worker={record['waiting_on_agent']}")
    elif source == "closeout_report":
        parts.append("closeout_report")
        if record.get("author"):
            parts.append(f"author={record['author']}")
        if record.get("timing"):
            parts.append(f"timing={record['timing']}")
    else:
        parts.append(str(source or UNKNOWN_LABEL))

    untrusted = record.get("untrusted")
    if isinstance(untrusted, Mapping) and isinstance(untrusted.get("text"), str):
        label = str(untrusted.get("label") or UNTRUSTED_LABEL)
        parts.append(f"{label}: {untrusted['text']}")

    return " ".join(parts)


def format_timeline_lines(
    records: Iterable[Mapping[str, Any]],
    *,
    scoped_to_run: bool = False,
    previous_date: str | None = None,
) -> tuple[list[str], str | None]:
    """Render text rows with a UTC date line before the first row and each date change.

    `previous_date` is the last date printed before these records, so `--follow`
    can carry it across pages and holds. A record whose timestamp cannot be
    parsed prints no date line and keeps the previous one; its row still shows
    `??:??:??`.
    """

    lines: list[str] = []
    last_date = previous_date
    for record in records:
        date = _utc_date(record.get("ts"))
        if date is not None and date != last_date:
            lines.append(f"-- {date} (UTC) --")
            last_date = date
        lines.append(format_timeline_record(record, scoped_to_run=scoped_to_run))
    return lines, last_date
