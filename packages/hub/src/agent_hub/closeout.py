"""Run-keyed retrospective collection. Reports are data, never authority.

All mutations use the store's SQLite write lock, including expiry, release and
finalization. This module deliberately does not implement the #216 renderer.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from sqlite3 import Connection, Row
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from agent_hub_common import (
    CLOSEOUT_WAIT_DEFAULT_S,
    CLOSEOUT_WAIT_MAX_S,
    MAX_TYPED_RESULT_BYTES,
    AgentCloseoutReport,
    EventKind,
    to_iso,
)
from pydantic import ValidationError

from .database import database
from .signals import EVENT_KEY, context_key
from .store import ConflictError, NotFoundError, PayloadTooLargeError, closeout_pending_findings

if TYPE_CHECKING:
    from .store import HubStore


_WORKER_REPORT_PENDING = (
    "e.author_kind = 'worker' AND e.missing_reason IS NULL"
    " AND NOT EXISTS (SELECT 1 FROM agent_closeout_report r WHERE r.workflow_id = e.workflow_id"
    " AND r.author = e.author)"
)


class SafeCloseoutError(ValueError):
    """A closeout error constructed without report content."""


def _validation_message(exc: ValidationError) -> str:
    # Unknown keys are user-controlled, as are Pydantic messages and contexts.
    fields = {
        "summary",
        "outstanding_items",
        "finding_id",
        "url",
        "reason",
        "lessons",
        "claims",
        "text",
        "verification",
        "evidence",
        "source",
        "action",
    }
    kinds = {
        "extra_forbidden",
        "string_type",
        "missing",
        "list_type",
        "model_type",
        "string_too_short",
        "string_too_long",
        "string_pattern_mismatch",
        "too_long",
        "literal_error",
        "value_error",
    }
    safe_messages = {
        "Value error, an outstanding item needs a URL or a reason; link to the issue or "
        "comment, or explain why no URL is available",
        "Value error, url must be an absolute HTTPS issue or comment reference",
        "Value error, a verified claim requires evidence; cite the check or source, or set "
        "verification=unverified",
    }
    errors = exc.errors(include_input=False, include_context=False, include_url=False)
    details = []
    for error in errors[:50]:
        loc = (
            ".".join(
                str(part) if isinstance(part, int) or part in fields else "<field>"
                for part in error["loc"]
            )
            or "<report>"
        )
        kind = error["type"] if error["type"] in kinds else "invalid"
        detail = f"{loc}: {kind}"
        if kind == "value_error" and error["msg"] in safe_messages:
            detail += f" ({error['msg'].removeprefix('Value error, ')})"
        details.append(detail)
    if len(errors) > 50:
        details.append(f"{len(errors) - 50} further errors omitted")
    return (
        "invalid AgentCloseoutReport; expected summary, "
        "outstanding_items[{summary, finding_id?, url?, reason?}], lessons[str], "
        "claims[...]; " + "; ".join(details)
    )


def _run(connection: Connection, run_id: str) -> Row:
    row: Row | None = connection.execute(
        "SELECT * FROM workflow WHERE run_id = ?", (run_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError(
            "unknown closeout run_id; use the run_id from the closeout request or get_state for "
            "the orchestrator"
        )
    return row


def _collection(connection: Connection, workflow_id: str) -> Row:
    row: Row | None = connection.execute(
        "SELECT * FROM closeout_collection WHERE workflow_id = ?", (workflow_id,)
    ).fetchone()
    if row is None:
        raise ConflictError(
            "closeout reports have not been requested for this run; Alice can call "
            "request_closeout_reports for the live run"
        )
    return row


def record_losses(connection: Connection) -> None:
    """Known loss ends waiting immediately, independently of paused deadlines."""
    connection.execute(
        "UPDATE closeout_expected SET missing_reason = 'worker_lost'"
        " WHERE author_kind = 'worker' AND missing_reason IS NULL"
        " AND workflow_id IN (SELECT workflow_id FROM closeout_collection"
        " WHERE finalized_at IS NULL)"
        " AND author IN (SELECT name FROM agent WHERE status = 'lost')"
        " AND NOT EXISTS (SELECT 1 FROM agent_closeout_report r"
        " WHERE r.workflow_id = closeout_expected.workflow_id"
        " AND r.author = closeout_expected.author)"
    )


def _expire(connection: Connection, workflow_id: str, now: str) -> None:
    collection = _collection(connection, workflow_id)
    record_losses(connection)
    if collection["paused_at"] is None and now >= collection["deadline"]:
        connection.execute(
            "UPDATE closeout_expected SET missing_reason = CASE"
            " WHEN author IN (SELECT name FROM agent WHERE status = 'lost') THEN 'worker_lost'"
            " WHEN author IN (SELECT name FROM agent WHERE status = 'released') THEN"
            " 'agent_released'"
            " ELSE 'deadline_expired' END"
            " WHERE workflow_id = ? AND author_kind = 'worker' AND missing_reason IS NULL"
            " AND author NOT IN (SELECT author FROM agent_closeout_report WHERE workflow_id = ?)",
            (workflow_id, workflow_id),
        )


def remember(store: HubStore, connection: Connection) -> None:
    """Retain run membership at join/activation, including agents later lost.

    Membership freezes when collection begins. Tasks supply historical membership
    for runs created before v27, whose old join history cannot be reconstructed.
    """
    run = store._live_row(connection)
    if (
        run is None
        or connection.execute(
            "SELECT 1 FROM closeout_collection WHERE workflow_id = ?", (run["id"],)
        ).fetchone()
    ):
        return
    connection.execute(
        "INSERT OR IGNORE INTO closeout_expected (workflow_id, author, author_kind, context_id)"
        " SELECT ?, name, CASE WHEN standing_role = 'orchestrator' THEN 'orchestrator'"
        " ELSE 'worker' END, context_id FROM agent WHERE status IN ('idle', 'busy')",
        (run["id"],),
    )


def _effective_closeout_timeout(run_policy_json: str | None, timeout_s: float | None) -> float:
    """Resolve the bounded collection window (#386).

    An explicit `timeout_s` overrides the run policy. When omitted, the run's
    `closeout_wait_s` applies (default for policies stored without it).
    Both are bounded to (0, `CLOSEOUT_WAIT_MAX_S`].
    """

    if timeout_s is None:
        from .store import _json_object

        stored = _json_object(run_policy_json) or {}
        raw = stored.get("closeout_wait_s", CLOSEOUT_WAIT_DEFAULT_S)
    else:
        raw = timeout_s
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(
            f"closeout timeout_s must be greater than zero and at most {CLOSEOUT_WAIT_MAX_S}"
        )
    if not math.isfinite(float(raw)) or not 0 < float(raw) <= CLOSEOUT_WAIT_MAX_S:
        raise ValueError(
            f"closeout timeout_s must be greater than zero and at most {CLOSEOUT_WAIT_MAX_S}"
        )
    return float(raw)


def request(
    store: HubStore, run_id: str, author: str, session: str, timeout_s: float | None = None
) -> dict[str, Any]:
    contexts: list[str] = []
    with database(store.path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        run = _run(connection, run_id)
        effective_timeout = _effective_closeout_timeout(run["policy_json"], timeout_s)
        if run["status"] not in ("active", "paused", "escalated"):
            raise ConflictError(
                "closeout collection requires a live run; read run_id and status in get_state "
                "before requesting reports"
            )
        # The caller's identity comes from the orchestrator transport, never a
        # report field. The authenticated session may predate M2 join.
        existing = connection.execute(
            "SELECT * FROM closeout_collection WHERE workflow_id = ?", (run["id"],)
        ).fetchone()
        if existing is None:
            remember(store, connection)
            now = store._now()
            connection.execute(
                "INSERT INTO closeout_collection (workflow_id, requested_at, deadline, paused_at)"
                " VALUES (?, ?, ?, ?)",
                (
                    run["id"],
                    to_iso(now),
                    to_iso(now + timedelta(seconds=effective_timeout)),
                    to_iso(now) if run["status"] == "paused" else None,
                ),
            )
            connection.execute(
                "INSERT OR IGNORE INTO closeout_expected"
                " (workflow_id, author, author_kind, context_id)"
                " SELECT DISTINCT ?, a.name, 'worker', a.context_id FROM task t"
                " JOIN agent a ON a.name = t.assignee WHERE t.workflow_id = ?",
                (run["id"], run["id"]),
            )
            participants = connection.execute(
                "SELECT author AS name, context_id FROM closeout_expected"
                " WHERE workflow_id = ? AND author_kind = 'worker'",
                (run["id"],),
            ).fetchall()
            contexts.extend(agent["context_id"] for agent in participants)
            orchestrators = connection.execute(
                "SELECT author FROM closeout_expected WHERE workflow_id = ?"
                " AND author_kind = 'orchestrator'",
                (run["id"],),
            ).fetchall()
            if orchestrators and not any(row["author"] == author for row in orchestrators):
                raise ConflictError("orchestrator is not a member of this run")
            if any(agent["name"] == author for agent in participants):
                raise ConflictError("orchestrator author conflicts with a worker in this run")
            connection.execute(
                "INSERT OR IGNORE INTO closeout_expected (workflow_id, author,"
                " author_kind, context_id)"
                " VALUES (?, ?, 'orchestrator', ?)",
                (run["id"], author, session),
            )
        else:
            expected = connection.execute(
                "SELECT author FROM closeout_expected WHERE workflow_id = ? AND"
                " author_kind = 'orchestrator' AND author = ?",
                (run["id"], author),
            ).fetchone()
            if expected is None or expected["author"] != author:
                raise ConflictError("orchestrator is not a member of this closeout collection")
    for context in contexts:
        store.signals.notify(context_key(context))
    store.signals.notify(EVENT_KEY)
    return read(store, run_id)


def submit(
    store: HubStore, run_id: str, author: str, session: str, kind: str, report: Any
) -> dict[str, Any]:
    # Check credentials before validation, and never put input values in errors.
    raw = json.dumps(report, ensure_ascii=False)

    def strings(value: Any) -> list[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, dict):
            return [text for key, item in value.items() for text in strings(key) + strings(item)]
        if isinstance(value, list):
            return [text for item in value for text in strings(item)]
        return []

    if any(
        secret and secret in text for text in strings(report) for secret in store.known_credentials
    ):
        raise ValueError("closeout report contains a known credential; omit credentials")
    if len(raw.encode("utf-8")) > MAX_TYPED_RESULT_BYTES:
        raise PayloadTooLargeError(
            "closeout report exceeds 32 KiB; shorten the summary and use forge links for evidence"
        )
    try:
        parsed = AgentCloseoutReport.model_validate(report)
    except ValidationError as exc:
        raise SafeCloseoutError(_validation_message(exc)) from None
    canonical = json.dumps(
        parsed.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    contact = "Alice" if kind == "worker" else "the operator"
    with database(store.path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        run = _run(connection, run_id)
        collection = _collection(connection, run["id"])
        expected = connection.execute(
            "SELECT * FROM closeout_expected WHERE workflow_id = ? AND author = ?",
            (run["id"], author),
        ).fetchone()
        if expected is None or expected["author_kind"] != kind:
            raise ConflictError(
                "caller is not an expected author in this run; check run_id against the "
                f"closeout request and ask {contact} if participation is missing"
            )
        if run["status"] not in ("active", "paused", "escalated") or collection["finalized_at"]:
            raise ConflictError(
                "closeout collection is finalized; submissions require an open collection. Send "
                f"any outstanding item to {contact} through the forge"
            )
        if kind == "worker":
            agent = store._require_agent(connection, author)
            if agent.status.value in ("released", "lost"):
                raise ConflictError(
                    "closeout author is released or lost; only an active worker can report. Ask "
                    "Alice to coordinate recovery with the operator"
                )
            if agent.worker_instance_id != session or agent.context_id != expected["context_id"]:
                raise ConflictError(
                    "closeout author session does not match this run; report the mismatch to "
                    "Alice so she can check the run identity"
                )
        previous = connection.execute(
            "SELECT * FROM agent_closeout_report WHERE workflow_id = ? AND author = ?",
            (run["id"], author),
        ).fetchone()
        if previous is not None:
            if previous["report_json"] != canonical:
                raise ConflictError(
                    "a different final closeout report is already stored; only an identical "
                    f"retry is accepted. Send corrections to {contact} through the forge"
                )
            return _receipt(previous, run_id)
        _expire(connection, run["id"], store._now_iso())
        missing = connection.execute(
            "SELECT missing_reason FROM closeout_expected WHERE workflow_id = ? AND author = ?",
            (run["id"], author),
        ).fetchone()
        if missing["missing_reason"]:
            raise ConflictError(
                "closeout submission window has ended for this author; submit while collection "
                f"is open or send outstanding items to {contact} through the forge"
            )
        findings: set[str] = set()
        for task in connection.execute(
            "SELECT result_json FROM task WHERE workflow_id = ? AND role = 'reviewer'", (run["id"],)
        ):
            result = json.loads(task["result_json"] or "{}")
            for key in ("blocking_findings", "nonblocking_findings"):
                findings.update(item["id"] for item in result.get(key, []))
        if any(
            item.finding_id and item.finding_id not in findings for item in parsed.outstanding_items
        ):
            raise SafeCloseoutError(
                "closeout finding_id does not refer to a finding in this run; use an ID from a "
                "typed review result or omit finding_id and link the forge comment"
            )
        report_id, submitted_at = uuid4().hex, store._now_iso()
        connection.execute(
            "INSERT INTO agent_closeout_report VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                run["id"],
                author,
                report_id,
                submitted_at,
                session,
                "collected_before_closeout" if kind == "worker" else "after_closeout",
                canonical,
            ),
        )
        # Alice's own report already returns its receipt; queueing it would give
        # her only something to acknowledge, and the final ack held the whole
        # hub wait before release/done (#610). Workers' reports still wake her
        # to read the collection.
        if kind == "worker":
            store._add_event(
                connection,
                EventKind.CLOSEOUT_REPORT_SUBMITTED,
                {"run_id": run_id, "author": author, "report_id": report_id},
                str(run["id"]),
            )
        receipt = {
            "report_id": report_id,
            "run_id": run_id,
            "author": author,
            "submitted_at": submitted_at,
        }
    store.signals.notify(EVENT_KEY)
    return receipt


def _receipt(row: Row, run_id: str) -> dict[str, Any]:
    return {
        "report_id": row["report_id"],
        "run_id": run_id,
        "author": row["author"],
        "submitted_at": row["submitted_at"],
    }


def pending_report_reason(author_kind: str) -> str:
    return "awaiting_orchestrator_report" if author_kind == "orchestrator" else "awaiting_report"


def read(store: HubStore, run_id: str) -> dict[str, Any]:
    with database(store.path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        run = _run(connection, run_id)
        collection = _collection(connection, run["id"])
        _expire(connection, run["id"], store._now_iso())
        reports = connection.execute(
            "SELECT r.*, e.author_kind FROM agent_closeout_report r JOIN closeout_expected e"
            " USING (workflow_id, author) WHERE r.workflow_id = ? ORDER BY r.rowid",
            (run["id"],),
        ).fetchall()
        missing = connection.execute(
            "SELECT author, author_kind, missing_reason FROM closeout_expected"
            " WHERE workflow_id = ? AND author NOT IN"
            " (SELECT author FROM agent_closeout_report WHERE workflow_id = ?)"
            " ORDER BY author",
            (run["id"], run["id"]),
        ).fetchall()
        return {
            "run_id": run_id,
            "deadline": collection["deadline"],
            "finalized": collection["finalized_at"] is not None,
            "reports": [
                _receipt(row, run_id)
                | {
                    "author_kind": row["author_kind"],
                    "timing": row["timing"],
                    "report": json.loads(row["report_json"]),
                }
                for row in reports
            ],
            "submitted": [row["author"] for row in reports],
            "missing": [
                {
                    "author": row["author"],
                    "reason": row["missing_reason"] or pending_report_reason(row["author_kind"]),
                }
                for row in missing
            ],
        }


def assignment_due(connection: Connection, workflow_id: str) -> bool:
    """The collection has completed its worker wait and CLOSE-OUT needs routing."""
    return bool(
        connection.execute(
            "SELECT 1 FROM closeout_collection c WHERE c.workflow_id = ?"
            " AND c.finalized_at IS NULL"
            " AND NOT EXISTS (SELECT 1 FROM closeout_expected e"
            f" WHERE e.workflow_id = c.workflow_id AND {_WORKER_REPORT_PENDING})"
            " AND NOT EXISTS (SELECT 1 FROM task t WHERE t.workflow_id = c.workflow_id"
            " AND t.role = 'closeout' AND (t.state != 'canceled' OR t.result_json IS NOT NULL))",
            (workflow_id,),
        ).fetchone()
    )


def pending(store: HubStore, connection: Connection, author: str) -> dict[str, Any] | None:
    row: Row | None = connection.execute(
        "SELECT w.run_id, c.* FROM closeout_expected e JOIN closeout_collection c"
        " USING (workflow_id)"
        " JOIN workflow w ON w.id = e.workflow_id WHERE e.author = ? AND e.author_kind = 'worker'"
        " AND c.finalized_at IS NULL AND e.missing_reason IS NULL AND w.status IN"
        " ('active', 'paused', 'escalated')"
        " AND NOT EXISTS (SELECT 1 FROM agent_closeout_report r WHERE r.workflow_id ="
        " e.workflow_id AND r.author = e.author)",
        (author,),
    ).fetchone()
    if row is None:
        return None
    _expire(connection, row["workflow_id"], store._now_iso())
    if row["paused_at"] is None and store._now_iso() >= row["deadline"]:
        return None
    instructions = (
        "Submit one AgentCloseoutReport with submit_closeout_report before release. "
        "Before writing outstanding_items or making any claim about the change request "
        "(that it is open, merged, or has checks pending) or any other forge state "
        "(whether a remote branch exists, whether a follow-up issue has been filed and "
        "at what URL, or what state any other issue is in), verify that claim live at "
        "write time rather than inferring it from a remembered guide rule or an earlier "
        "read: re-read its current state from the forge with your forge appendix's "
        "change-request state read (for a branch, the appendix's branch-existence read; "
        "for an issue, the appendix's issue read), and record where the claim is made "
        "how you verified it (the read, what it showed, and the time of the read). For a "
        "remote branch, report exactly one of three outcomes: present, absent only on "
        "confirmed absence, or unverified when the lookup fails; a failed lookup is "
        "unverified, never absent or deleted. Do not discard stderr when relying on an "
        "exit code. If a "
        "forge-state claim cannot be verified live, mark it unverified where you make "
        "it and do not assert it as fact. Report what that read shows, with the time of "
        "the read. Before listing a finding as outstanding or resolved, check its state "
        "in the hub's closeout context and report that state, not your memory of the "
        "review. If an item concerns the PR/MR description, re-read the description "
        "with your forge appendix's change-request description read before restating "
        "it, and give the time of the read. "
        "Include summary, outstanding_items (each item needs summary, optional "
        "finding_id, and a url or a reason; a url must be an absolute HTTPS issue or "
        "comment reference), lessons (a list of strings), and claims "
        "(verified requires evidence). "
        "A finding_id must be recorded in a typed review result; cite findings added "
        "later only as PR comments by URL. Omit credentials and transcripts. This worker"
        " retrospective is "
        "collected_before_closeout; the later CloseoutResult is authoritative. "
        "Then await_assignment again."
    )
    return {
        "closeout_requested": True,
        "run_id": row["run_id"],
        "deadline": row["deadline"],
        "instructions": instructions,
        "closeout_context": {
            "pending_findings": closeout_pending_findings(connection, str(row["workflow_id"]))
        },
    }


def finalize(connection: Connection, workflow_id: str, now: str) -> None:
    if connection.execute(
        "SELECT 1 FROM closeout_collection WHERE workflow_id = ?", (workflow_id,)
    ).fetchone():
        _expire(connection, workflow_id, now)
    connection.execute(
        "UPDATE closeout_collection SET finalized_at = ? WHERE workflow_id = ? AND"
        " finalized_at IS NULL",
        (now, workflow_id),
    )
    connection.execute(
        "UPDATE closeout_expected SET missing_reason = COALESCE(missing_reason, 'run_finalized')"
        " WHERE workflow_id = ? AND author NOT IN (SELECT author FROM"
        " agent_closeout_report WHERE workflow_id = ?)",
        (workflow_id, workflow_id),
    )


def shift(connection: Connection, workflow_id: str, seconds: float) -> None:
    row: Row | None = connection.execute(
        "SELECT * FROM closeout_collection WHERE workflow_id = ? AND finalized_at IS NULL",
        (workflow_id,),
    ).fetchone()
    if row is not None:
        deadline = datetime.fromisoformat(row["deadline"].replace("Z", "+00:00")) + timedelta(
            seconds=seconds
        )
        connection.execute(
            "UPDATE closeout_collection SET deadline = ? WHERE workflow_id = ?",
            (to_iso(deadline), workflow_id),
        )


def inbox_window(store: HubStore) -> tuple[bool, float | None, int]:
    """Expire outstanding worker windows and bound Alice's next inbox sleep.

    Only a newly ended window returns true, so subsequent inbox calls can hold
    normally. Paused windows have no timer; resume notifies the inbox and the
    next read uses their shifted deadline.
    """
    ended = False
    remaining: list[float] = []
    with database(store.path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            "SELECT DISTINCT c.* FROM closeout_collection c JOIN closeout_expected e"
            " USING (workflow_id) JOIN workflow w ON w.id = c.workflow_id"
            " WHERE c.finalized_at IS NULL AND c.paused_at IS NULL"
            f" AND w.status IN ('active', 'escalated') AND {_WORKER_REPORT_PENDING}"
        ).fetchall()
        now = store._now()
        for row in rows:
            deadline = datetime.fromisoformat(row["deadline"].replace("Z", "+00:00"))
            seconds = (deadline - now).total_seconds()
            if seconds <= 0:
                _expire(connection, row["workflow_id"], to_iso(now))
                ended = True
            else:
                remaining.append(seconds)
        expired_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM closeout_expected WHERE missing_reason = 'deadline_expired'"
            ).fetchone()[0]
        )
    return ended, min(remaining) if remaining else None, expired_count
