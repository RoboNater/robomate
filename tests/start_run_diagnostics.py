"""Test-only observers for the isolated hand-resume smoke run (#761)."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from time import monotonic
from typing import Any

from agent_hub_common.clock import utcnow_iso
from agent_hub_common.registry import process_alive


def _record(path: Path, event: str, **fields: Any) -> None:
    try:
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"ts": utcnow_iso(), "event": event, **fields}) + "\n")
    except OSError as exc:
        print(f"hand-resume diagnostics: {path.name}: {exc}", file=sys.stderr)


def _bridge_processes(root: Path) -> dict[int, bool | None]:
    processes: dict[int, bool | None] = {}
    for path in root.glob("bob-bridge-*.jsonl"):
        try:
            pid = int(path.stem.removeprefix("bob-bridge-"))
        except ValueError:
            continue
        try:
            processes[pid] = process_alive(pid)
        except (OSError, OverflowError):
            processes[pid] = None
    return processes


def observe_bob_bridge(root: Path) -> None:
    from worker_mcp.client import WorkerHubClient

    path = root / f"bob-bridge-{os.getpid()}.jsonl"
    join = WorkerHubClient.join
    heartbeat = WorkerHubClient.heartbeat

    async def observed_join(
        client: WorkerHubClient, name: str, role: str, **kwargs: Any
    ) -> dict[str, Any]:
        if name == "bob":
            _record(
                path,
                "bridge_join",
                takeover=kwargs.get("takeover", False),
                instance=client.worker_instance_id,
                heartbeat_s=client.settings.heartbeat_s,
            )
        return await join(client, name, role, **kwargs)

    async def observed_heartbeat(client: WorkerHubClient, *, detach: bool = False) -> bool:
        if client.settings.agent_name != "bob":
            return await heartbeat(client, detach=detach)
        started = monotonic()
        _record(path, "heartbeat_started", detach=detach)
        try:
            accepted = await heartbeat(client, detach=detach)
        except (Exception, asyncio.CancelledError) as exc:
            _record(
                path,
                "heartbeat_interrupted",
                detach=detach,
                error=type(exc).__name__,
                elapsed_s=round(monotonic() - started, 3),
            )
            raise
        _record(
            path,
            "heartbeat_ack",
            detach=detach,
            accepted=accepted,
            elapsed_s=round(monotonic() - started, 3),
        )
        return accepted

    WorkerHubClient.join = observed_join  # type: ignore[method-assign, assignment]
    WorkerHubClient.heartbeat = observed_heartbeat  # type: ignore[method-assign, assignment]


def observe_hub(root: Path) -> None:
    from agent_hub.store import HubStore, TaskRecord

    path = root / "hub-heartbeat-diagnostics.jsonl"
    lose_agents = HubStore._lose_agents
    assign_task = HubStore.assign_task

    def observed_lose_agents(
        store: HubStore, connection: sqlite3.Connection, cutoff: str
    ) -> list[int]:
        emitted = lose_agents(store, connection, cutoff)
        if emitted:
            _record(
                path,
                "worker_loss_sweep",
                cutoff=cutoff,
                event_ids=emitted,
                bob_bridge_pids_alive=_bridge_processes(root),
            )
        return emitted

    def observed_assign_task(
        store: HubStore, agent: str, role: str, *args: Any, **kwargs: Any
    ) -> TaskRecord:
        if (agent, role) != ("bob", "closeout"):
            return assign_task(store, agent, role, *args, **kwargs)
        _record(path, "closeout_assignment_started", bob_bridge_pids_alive=_bridge_processes(root))
        try:
            task = assign_task(store, agent, role, *args, **kwargs)
        except Exception as exc:
            _record(path, "closeout_assignment_failed", error=type(exc).__name__)
            raise
        _record(path, "closeout_assigned", task_created=task.created)
        return task

    HubStore._lose_agents = observed_lose_agents  # type: ignore[method-assign, assignment]
    HubStore.assign_task = observed_assign_task  # type: ignore[method-assign, assignment]


def failure_details(root: Path, database: Path) -> str:
    details = [f"Bob bridge PIDs alive before cleanup: {_bridge_processes(root)}"]
    try:
        # Read only, with no lock wait and no creation when hub startup failed.
        with closing(
            sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0)
        ) as connection:
            losses = connection.execute(
                "SELECT id, ts, payload_json FROM event WHERE kind = 'agent_lost'"
                " AND json_extract(payload_json, '$.agent') = 'bob' ORDER BY id"
            ).fetchall()
            details.append(f"Bob worker loss events (id, ts, payload): {losses}")
            calls = connection.execute(
                "SELECT started, finished, status FROM call_log"
                " WHERE boundary = 'a2a' AND actor = 'bob' AND tool = 'heartbeat'"
                " ORDER BY rowid DESC LIMIT 30"
            ).fetchall()
            details.append(
                f"Bob heartbeat calls at hub (started, finished, HTTP status): {calls[::-1]}"
            )
    except sqlite3.Error as exc:
        details.append(f"Hub database diagnostics unavailable: {exc}")
    paths = [root / "hub-heartbeat-diagnostics.jsonl", *sorted(root.glob("bob-bridge-*.jsonl"))]
    for path in paths:
        try:
            rows = path.read_text(encoding="utf-8", errors="replace").splitlines()
            trace = "\n".join(rows if len(rows) <= 61 else [rows[0], "...", *rows[-60:]])
        except OSError as exc:
            trace = f"(unavailable: {exc.strerror})"
        details.append(f"--- {path.name} ---\n{trace or '(empty trace)'}")
    return "\n".join(details)
