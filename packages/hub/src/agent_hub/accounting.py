"""Per-call byte accounting persisted by the HTTP hub (#78).

Every A2A request a worker makes and every MCP row the bridge ships is
recorded as byte counts, never as payload text: issue bodies, questions and
results are untrusted, and the accounting must not become a second place they
land. The labels a record carries — actor, tool, outcome, task id — are either
drawn from closed sets or validated against the hub's own identifiers.

Off by default for the standalone app; `robomate up` enables it by default.
Each call becomes a row in `call_log`, so a per-agent tally is a
`GROUP BY actor` that survives a hub restart; `HUB_CALL_LOG_JSONL`
additionally appends the same record to a file.
Nothing here writes to stdout (#7), and a failure to record is logged to
stderr rather than breaking the call it describes.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import AsyncIterable, AsyncIterator, Callable
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from agent_hub_common import MetaKeys, WorkflowStatus
from agent_hub_common.accounting import CallRecord, hub_id
from agent_hub_common.clock import to_iso, utcnow_iso
from agent_hub_common.cost_accounting import compute_credits

from .database import database

logger = logging.getLogger(__name__)

UNKNOWN_ACTOR = "unknown"
# #23: record() buffers rows and the writer thread flushes at this row count or
# interval, plus synchronously on terminal workflow transitions and shutdown.
CALL_LOG_BATCH_SIZE = 64
CALL_LOG_FLUSH_INTERVAL_S = 5.0
# Hard bound: if the writer cannot keep up, record() flushes synchronously as
# backpressure rather than growing memory without limit.
CALL_LOG_MAX_BUFFER = 1024
_TERMINAL_STATUSES = (WorkflowStatus.DONE.value, WorkflowStatus.ABANDONED.value)
_LIVE_STATUSES = (
    WorkflowStatus.ACTIVE.value,
    WorkflowStatus.PAUSED.value,
    WorkflowStatus.ESCALATED.value,
)
_INSERT_COLUMNS = (
    "boundary, actor, tool, outcome, status, bytes_in, bytes_out, content_bytes, "
    "repeat_bytes, task_id, workflow_id, started, finished"
)
_INSERT_PLACEHOLDERS = ", ".join(f":{name}" for name in _INSERT_COLUMNS.split(", "))


@dataclass(slots=True)
class TokenRecord:
    actor: str
    run_id: str | None = None
    workflow_id: str | None = None
    task_id: str | None = None
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    estimated_credits: float = 0.0
    consecutive_failures: int = 0
    duration_ms: int = 0
    ts: str | None = None


@dataclass(slots=True)
class CallAccounting:
    """Buffer call records and persist them to `call_log` and optional JSONL.

    `record` does no SQLite write on the request path: it attributes the row
    to a workflow (using the hub's cached lookup when supplied, else one
    SQLite query) and appends it to a bounded in-memory buffer. A background
    writer flushes at `batch_size` rows or `flush_interval_s`, and the hub
    flushes synchronously on terminal workflow transitions and shutdown.
    """

    database_path: Path
    enabled: bool = False
    jsonl_path: Path | None = None
    workflow_lookup: Callable[[], str | None] | None = None
    batch_size: int = CALL_LOG_BATCH_SIZE
    flush_interval_s: float = CALL_LOG_FLUSH_INTERVAL_S
    max_buffer_size: int = CALL_LOG_MAX_BUFFER
    _buffer: list[dict[str, Any]] = field(default_factory=list, init=False, repr=False)
    _buffer_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _flush_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _wakeup: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _stop: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _writer: threading.Thread | None = field(default=None, init=False, repr=False)

    def start(self) -> None:
        """Start the background writer thread (no-op when disabled)."""

        if not self.enabled or self._writer is not None:
            return
        self._stop.clear()
        self._writer = threading.Thread(
            target=self._writer_loop, name="hub-call-log-flusher", daemon=True
        )
        self._writer.start()

    def close(self) -> None:
        """Stop the writer thread and flush everything synchronously."""

        self._stop.set()
        self._wakeup.set()
        writer = self._writer
        if writer is not None:
            writer.join()
            self._writer = None
        self.flush()

    def _writer_loop(self) -> None:
        while not self._stop.is_set():
            self._wakeup.wait(timeout=self.flush_interval_s)
            self._wakeup.clear()
            if self._stop.is_set():
                break
            self.flush()

    def _write_batch(self, batch: list[dict[str, Any]]) -> bool:
        """Write a batch of call records to the database and optional JSONL.

        Returns ``True`` if the SQLite insertion succeeded; otherwise ``False``.
        """
        persisted = False
        try:
            with database(self.database_path) as connection:
                connection.executemany(
                    f"INSERT INTO call_log ({_INSERT_COLUMNS}) VALUES ({_INSERT_PLACEHOLDERS})",
                    batch,
                )
                persisted = True
        except Exception:
            for fields in batch:
                logger.exception(
                    "Could not record %s call %s",
                    fields["boundary"],
                    fields["tool"],
                )
        if self.jsonl_path is not None:
            try:
                self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
                with self.jsonl_path.open("a", encoding="utf-8") as stream:
                    for fields in batch:
                        stream.write(json.dumps(fields, sort_keys=True) + "\n")
            except OSError:
                logger.exception("Could not append call accounting to %s", self.jsonl_path)
        return persisted

    def record(self, record: CallRecord) -> bool:
        """Add a call record to the in‑memory buffer.

        The workflow ID is resolved using ``_workflow_id``; if that fails we log
        the error and store ``None``. The actual SQLite insertion happens later
        in ``_write_batch`` when the buffer is flushed.
        """
        fields = asdict(record)
        try:
            fields["workflow_id"] = self._workflow_id()
        except Exception:
            logger.exception("Could not record %s call %s", record.boundary, record.tool)
            fields["workflow_id"] = None
        with self._buffer_lock:
            self._buffer.append(fields)
            buffered = len(self._buffer)
        if buffered >= self.batch_size:
            self._wakeup.set()
        if buffered >= self.max_buffer_size:
            # Backpressure keeps the buffer bounded if the writer stalls.
            self.flush()
        return True

    def flush(self) -> bool:
        """Write all buffered rows in one SQLite transaction and JSONL append."""

        with self._flush_lock:
            with self._buffer_lock:
                if not self._buffer:
                    return True
                batch = self._buffer
                self._buffer = []
            return self._write_batch(batch)

    def _workflow_id(self) -> str | None:
        """Return the current workflow ID, or ``None`` if unavailable.

        If a ``workflow_lookup`` callable is supplied it is used; otherwise we
        query the ``workflow`` table for the first active/paused/escalated row.
        """
        if self.workflow_lookup is not None:
            return self.workflow_lookup()
        try:
            with database(self.database_path) as connection:
                row = connection.execute(
                    "SELECT id FROM workflow "
                    "WHERE status IN ('active', 'paused', 'escalated') "
                    "ORDER BY rowid LIMIT 1"
                ).fetchone()
                return None if row is None else row["id"]
        except Exception:
            logger.exception("Could not resolve workflow ID")
            return None

    def record_tokens(self, record: TokenRecord) -> bool:
        if not self.enabled:
            return False
        fields = asdict(record)
        try:
            with database(self.database_path) as connection:
                if not fields.get("run_id") or not fields.get("workflow_id"):
                    row = connection.execute(
                        "SELECT id, run_id FROM workflow "
                        "WHERE status IN ('active', 'paused', 'escalated') "
                        "ORDER BY rowid LIMIT 1"
                    ).fetchone()
                    if row is None:
                        row = connection.execute(
                            "SELECT id, run_id FROM workflow ORDER BY rowid DESC LIMIT 1"
                        ).fetchone()
                    if row is not None:
                        fields["workflow_id"] = fields.get("workflow_id") or row["id"]
                        fields["run_id"] = fields.get("run_id") or row["run_id"]

                if not fields.get("run_id"):
                    fields["run_id"] = "unknown_run"

                if not fields.get("estimated_credits"):
                    fields["estimated_credits"] = compute_credits(
                        input_tokens=fields["input_tokens"],
                        output_tokens=fields["output_tokens"],
                        reasoning_tokens=fields["reasoning_tokens"],
                        cache_read_tokens=fields["cache_read_tokens"],
                        cache_write_tokens=fields["cache_write_tokens"],
                        model_name=fields.get("model"),
                    )

                if not fields.get("ts"):
                    fields["ts"] = utcnow_iso()

                columns = ", ".join(fields)
                placeholders = ", ".join(f":{name}" for name in fields)
                connection.execute(
                    f"INSERT INTO token_accounting ({columns}) VALUES ({placeholders})", fields
                )
                return True
        except Exception:
            logger.exception("Could not record token accounting for %s", record.actor)
            return False

    def get_token_summary(self, run_id: str | None = None) -> dict[str, Any]:
        """Aggregate token accounting for a run or the latest workflow."""
        try:
            with database(self.database_path) as connection:
                where_clause = ""
                params: dict[str, Any] = {}
                if run_id:
                    where_clause = "WHERE run_id = :run_id"
                    params["run_id"] = run_id
                else:
                    wf = connection.execute(
                        "SELECT run_id FROM workflow ORDER BY rowid DESC LIMIT 1"
                    ).fetchone()
                    if wf and wf["run_id"]:
                        where_clause = "WHERE run_id = :run_id"
                        params["run_id"] = wf["run_id"]

                query = f"""
                    SELECT
                        COUNT(*) as call_count,
                        COALESCE(SUM(input_tokens), 0) as total_input_tokens,
                        COALESCE(SUM(output_tokens), 0) as total_output_tokens,
                        COALESCE(SUM(reasoning_tokens), 0) as total_reasoning_tokens,
                        COALESCE(SUM(cache_read_tokens), 0) as total_cache_read_tokens,
                        COALESCE(SUM(cache_write_tokens), 0) as total_cache_write_tokens,
                        COALESCE(SUM(estimated_credits), 0.0) as total_credits
                    FROM token_accounting {where_clause}
                """
                totals = dict(connection.execute(query, params).fetchone() or {})

                by_actor_query = f"""
                    SELECT
                        actor,
                        COUNT(*) as call_count,
                        COALESCE(SUM(input_tokens), 0) as input_tokens,
                        COALESCE(SUM(output_tokens), 0) as output_tokens,
                        COALESCE(SUM(reasoning_tokens), 0) as reasoning_tokens,
                        COALESCE(SUM(cache_read_tokens), 0) as cache_read_tokens,
                        COALESCE(SUM(cache_write_tokens), 0) as cache_write_tokens,
                        COALESCE(SUM(estimated_credits), 0.0) as credits
                    FROM token_accounting {where_clause}
                    GROUP BY actor
                """
                by_actor = {
                    row["actor"]: dict(row)
                    for row in connection.execute(by_actor_query, params).fetchall()
                }

                by_task_query = f"""
                    SELECT
                        COALESCE(task_id, 'no_task') as task_id,
                        COUNT(*) as call_count,
                        COALESCE(SUM(input_tokens), 0) as input_tokens,
                        COALESCE(SUM(output_tokens), 0) as output_tokens,
                        COALESCE(SUM(reasoning_tokens), 0) as reasoning_tokens,
                        COALESCE(SUM(cache_read_tokens), 0) as cache_read_tokens,
                        COALESCE(SUM(cache_write_tokens), 0) as cache_write_tokens,
                        COALESCE(SUM(estimated_credits), 0.0) as credits,
                        MAX(consecutive_failures) as max_consecutive_failures
                    FROM token_accounting {where_clause}
                    GROUP BY task_id
                """
                by_task = {
                    row["task_id"]: dict(row)
                    for row in connection.execute(by_task_query, params).fetchall()
                }

                return {
                    "totals": totals,
                    "by_actor": by_actor,
                    "by_task": by_task,
                }
        except Exception:
            logger.exception("Could not get token summary")
            return {"totals": {}, "by_actor": {}, "by_task": {}}


def prune_call_log(
    database_path: Path,
    *,
    now: datetime,
    retain_runs: int,
    retain_days: int,
) -> int:
    """Delete call_log rows outside the retention window (#23).

    Terminal workflows (`done`, `abandoned`) are ranked by durable insertion
    order (`workflow.rowid DESC`). Rows are deleted for a terminal workflow
    beyond the newest `retain_runs` or whose last activity is older than
    `retain_days`; a workflow's last activity is `MAX(call_log.finished)` for
    its rows, falling back to
    `COALESCE(workflow.delivery_verified_at, workflow.abandoned_at, workflow.created)`
    when it has none. Hub-level rows (`workflow_id IS NULL`) older than
    `retain_days` are deleted too. Live (`active`, `paused`, `escalated`) and
    `queued` workflow rows are never touched. Returns the number of rows deleted.
    """

    if retain_runs < 1 or retain_days < 1:
        raise ValueError("retain_runs and retain_days must be positive integers")
    cutoff = to_iso(now - timedelta(days=retain_days))
    with database(database_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        terminal = connection.execute(
            "SELECT w.id AS id,"
            " COALESCE("
            "   (SELECT MAX(c.finished) FROM call_log c WHERE c.workflow_id = w.id),"
            "   w.delivery_verified_at, w.abandoned_at, w.created"
            " ) AS last_activity"
            " FROM workflow w"
            f" WHERE w.status IN ({', '.join('?' for _ in _TERMINAL_STATUSES)})"
            " ORDER BY w.rowid DESC",
            _TERMINAL_STATUSES,
        ).fetchall()
        doomed: list[str] = []
        for rank, row in enumerate(terminal):
            last_activity = row["last_activity"]
            if rank >= retain_runs or last_activity is None or last_activity < cutoff:
                doomed.append(str(row["id"]))
        deleted = 0
        if doomed:
            placeholders = ", ".join("?" for _ in doomed)
            cursor = connection.execute(
                f"DELETE FROM call_log WHERE workflow_id IN ({placeholders})", doomed
            )
            deleted += max(cursor.rowcount, 0)
        cursor = connection.execute(
            "DELETE FROM call_log WHERE workflow_id IS NULL AND finished < ?", (cutoff,)
        )
        deleted += max(cursor.rowcount, 0)
    return deleted


# -- A2A boundary -------------------------------------------------------------


@dataclass(slots=True)
class A2ACall:
    """What the protocol learns about the caller while serving one request."""

    tool: str
    started: str = field(default_factory=utcnow_iso)
    actor: str = UNKNOWN_ACTOR
    task_id: str | None = None
    outcome: str | None = None


_current_a2a: ContextVar[A2ACall | None] = ContextVar("current_a2a_call", default=None)


def begin_a2a(tool: str) -> A2ACall:
    call = A2ACall(tool=tool)
    _current_a2a.set(call)
    return call


def note_a2a(
    *, actor: str | None = None, task_id: str | None = None, outcome: str | None = None
) -> None:
    """Label the request being served; a no-op when accounting is off.

    `actor` must be a registered agent's name and `outcome` a closed-set label;
    the callers in `protocol` pass only those.
    """

    call = _current_a2a.get()
    if call is None:
        return
    if actor is not None:
        call.actor = actor
    if task_id is not None:
        call.task_id = hub_id(task_id)
    if outcome is not None:
        call.outcome = outcome


def a2a_tool(payload: Any) -> str:
    """Name the worker intent a JSON-RPC body carries, from a closed set.

    The names are worker-mcp's tool names, so hub and worker logs join on them.
    """

    if not isinstance(payload, dict):
        return "invalid"
    method = payload.get("method")
    if method in ("tasks/get", "tasks/cancel"):
        return str(method)
    params = payload.get("params")
    message = params.get("message") if isinstance(params, dict) else None
    if method not in ("message/send", "message/stream") or not isinstance(message, dict):
        return "invalid"
    metadata = message.get("metadata")
    kind = metadata.get(MetaKeys.KIND) if isinstance(metadata, dict) else None
    if method == "message/stream":
        return "ask_orchestrator" if message.get("taskId") is not None else "await_assignment"
    if kind == "closeout_report":
        return "submit_closeout_report"
    if message.get("taskId") is None:
        return "heartbeat" if kind == "heartbeat" else "join"
    return "submit_result" if kind == "result" else "report_progress"


async def counted_stream(
    body: AsyncIterable[str | bytes | memoryview], on_done: Callable[[int], None]
) -> AsyncIterator[str | bytes | memoryview]:
    """Pass a streaming body through, reporting its size once it ends."""

    sent = 0
    try:
        async for chunk in body:
            sent += len(chunk.encode("utf-8")) if isinstance(chunk, str) else len(chunk)
            yield chunk
    finally:
        on_done(sent)
