#!/usr/bin/env python3
"""Measure hub request latency with `HUB_CALL_ACCOUNTING=0` vs `1` (#23).

Runs the same scripted hub workload twice in a temporary state directory — once
with call accounting off and once with it on — and reports request latency
(p50, p95, max) and SQLite lock errors for each. The workload models a live
hub at production rates:

- 4 workers heartbeating every 30 s, phase-shifted across the interval;
- bursty A2A calls (`tasks/get`, `/whoami`, `/guides/...`) and `/rpc`
  `hub.info` calls;
- held `message/stream` `await_assignment` calls running alongside the bursts.

Held-stream wall time is the requested hold, not accounting overhead, so those
calls are counted separately and excluded from the ordinary-request latency
percentiles. A synchronous accounting write that exceeds the plan's threshold
(p95 added latency > 5 ms, or any SQLITE_BUSY under load) is reported as
requiring buffered writes.

    uv run --locked python dev/bench-call-accounting.py
    uv run --locked python dev/bench-call-accounting.py --duration-s 10 --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import sqlite3
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from agent_hub import create_app
from agent_hub.store import DEFAULT_GOAL
from agent_hub_common import SCHEMA_VERSION, HubSettings, MetaKeys

TOKEN = "bench-call-accounting-token"
BASE_URL = "http://bench.example"
BENCH_SESSION = "0d6f4b5e-1a2b-4c3d-8e9f-a0b1c2d3e4f5"
WORKERS = ("bob", "charlie", "dave", "erin")
HELD_WORKERS = ("dave", "erin")
DEFAULT_WORKERS = 4
DEFAULT_HEARTBEAT_INTERVAL_S = 30.0
DEFAULT_DURATION_S = 30.0
DEFAULT_BURST_INTERVAL_S = 1.0
DEFAULT_BURST_SIZE = 8
DEFAULT_HOLD_S = 1.0
P95_THRESHOLD_MS = 5.0


@dataclass(slots=True)
class ModeResult:
    accounting: bool
    ordinary_latencies_ms: list[float] = field(default_factory=list)
    heartbeat_calls: int = 0
    burst_calls: int = 0
    held_streams: int = 0
    request_errors: int = 0
    lock_errors: int = 0
    error_samples: list[str] = field(default_factory=list)
    call_log_rows: int = 0

    def summary(self) -> dict[str, Any]:
        latencies = self.ordinary_latencies_ms
        return {
            "accounting": self.accounting,
            "samples": len(latencies),
            "p50_ms": round(_percentile(latencies, 50), 3),
            "p95_ms": round(_percentile(latencies, 95), 3),
            "max_ms": round(max(latencies), 3) if latencies else 0.0,
            "mean_ms": round(statistics.fmean(latencies), 3) if latencies else 0.0,
            "heartbeat_calls": self.heartbeat_calls,
            "burst_calls": self.burst_calls,
            "held_streams": self.held_streams,
            "request_errors": self.request_errors,
            "lock_errors": self.lock_errors,
            "call_log_rows": self.call_log_rows,
        }


class LockErrorCounter(logging.Handler):
    """Count hub log records reporting SQLite lock contention."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        text = self.format(record)
        lowered = text.lower()
        if "database is locked" in lowered or "sqlite_busy" in lowered:
            self.messages.append(text)


def _percentile(values: list[float], quantile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(quantile / 100.0 * len(ordered)) - 1)
    return ordered[index]


def _rpc_payload(method: str, params: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": uuid4().hex, "method": method, "params": params}


def _message(
    text: str,
    *,
    context_id: str | None = None,
    task_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "messageId": uuid4().hex,
        "role": "user",
        "parts": [{"kind": "text", "text": text}],
    }
    if context_id is not None:
        body["contextId"] = context_id
    if task_id is not None:
        body["taskId"] = task_id
    if metadata is not None:
        body["metadata"] = metadata
    return {"message": body}


def _write_guides(guides: Path) -> None:
    for name in ("worker", "implementer", "orchestrator"):
        (guides / f"{name}.md").write_text(f"# {name} guide\n", encoding="utf-8")
    (guides / "forge").mkdir(parents=True, exist_ok=True)
    (guides / "forge" / "github.md").write_text("# appendix\n", encoding="utf-8")


async def _timed(
    result: ModeResult,
    client: httpx.AsyncClient,
    kind: str,
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    expect_success: bool = True,
) -> httpx.Response | None:
    started = time.perf_counter()
    try:
        response = await client.request(method, path, json=json_body, headers=headers)
    except Exception as exc:  # A failed request is reported, never hidden.
        result.request_errors += 1
        result.error_samples.append(f"{kind}: {type(exc).__name__}: {exc}")
        return None
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    result.ordinary_latencies_ms.append(elapsed_ms)
    if expect_success:
        if response.status_code >= 400:
            result.request_errors += 1
            result.error_samples.append(
                f"{kind}: HTTP {response.status_code} {response.text[:120]}"
            )
        elif response.headers.get("content-type", "").startswith("application/json"):
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict) and "error" in payload:
                result.request_errors += 1
                result.error_samples.append(f"{kind}: JSON-RPC error {payload['error']!r}"[:160])
    return response


async def _run_mode(args: argparse.Namespace, accounting: bool) -> ModeResult:
    result = ModeResult(accounting=accounting)
    counter = LockErrorCounter()
    root_logger = logging.getLogger()
    root_logger.addHandler(counter)
    try:
        with tempfile.TemporaryDirectory(prefix=f"bench-call-accounting-{accounting}-") as tmp:
            root = Path(tmp)
            state = root / "state"
            guides = root / "guides"
            guides.mkdir(parents=True)
            _write_guides(guides)
            settings = HubSettings.from_env(
                {
                    "HUB_STATE_DIR": str(state),
                    "HUB_CALL_ACCOUNTING": "1" if accounting else "0",
                    "HUB_TOKEN": TOKEN,
                    "HUB_GUIDES_DIR": str(guides),
                    "HUB_LOG_FILE": "-",
                    "HUB_SWEEP_INTERVAL_S": "3600",
                }
            )
            app = create_app(
                settings,
                hub_info={
                    "hub_id": "benchmark-hub",
                    "name": "bench",
                    "repo_root": str(root),
                    "checkout": str(root),
                    "origin": "https://github.com/example/robomate.git",
                    "forge": "github",
                    "url": BASE_URL,
                    "default_branch": "main",
                    "state_dir": str(state),
                },
            )
            store = app.state.store
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url=BASE_URL,
                    headers={"Authorization": f"Bearer {TOKEN}"},
                    timeout=30.0,
                ) as client,
            ):
                store.start_workflow(DEFAULT_GOAL)
                workers = [name for name in WORKERS[: args.workers]]
                instances = {name: f"bench-{name}" for name in WORKERS}
                contexts = {}
                for name in WORKERS:
                    agent = store.register_worker(name, worker_instance_id=instances[name])
                    contexts[name] = agent.context_id
                bob = "bob"
                task = store.assign_task(
                    bob,
                    "implementer",
                    "Benchmark accounting",
                    "Measure call accounting overhead.",
                    lease_min=120,
                )

                async def heartbeat_call(name: str) -> None:
                    metadata = {
                        MetaKeys.KIND: "heartbeat",
                        MetaKeys.AGENT: name,
                        MetaKeys.WORKER_INSTANCE_ID: instances[name],
                        MetaKeys.SCHEMA_VERSION: SCHEMA_VERSION,
                    }
                    await _timed(
                        result,
                        client,
                        "heartbeat",
                        "POST",
                        "/a2a",
                        json_body=_rpc_payload(
                            "message/send", _message("HEARTBEAT", metadata=metadata)
                        ),
                    )
                    result.heartbeat_calls += 1

                async def tasks_get_call() -> None:
                    await _timed(
                        result,
                        client,
                        "tasks/get",
                        "POST",
                        "/a2a",
                        json_body=_rpc_payload("tasks/get", {"id": task.id, "historyLength": 0}),
                    )

                async def rpc_hub_info_call() -> None:
                    await _timed(
                        result,
                        client,
                        "rpc hub.info",
                        "POST",
                        "/rpc",
                        json_body=_rpc_payload("hub.info", {}),
                        headers={
                            "X-Robomate-Actor": "alice",
                            "X-Robomate-Session": BENCH_SESSION,
                        },
                    )

                async def whoami_call(name: str) -> None:
                    await _timed(
                        result,
                        client,
                        "whoami",
                        "GET",
                        "/whoami",
                        headers={"X-Hub-Agent": name},
                    )

                async def guide_call(name: str) -> None:
                    await _timed(
                        result,
                        client,
                        "guide",
                        "GET",
                        "/guides/worker.md",
                        headers={"X-Hub-Agent": name},
                    )

                async def heartbeat_loop(
                    name: str, offset_s: float, started: float, deadline: float
                ) -> None:
                    next_at = offset_s
                    while next_at <= args.duration_s:
                        delay = started + next_at - time.monotonic()
                        if delay > 0:
                            await asyncio.sleep(delay)
                        if time.monotonic() > deadline + 0.05:
                            return
                        await heartbeat_call(name)
                        next_at += args.heartbeat_interval_s

                async def held_stream(name: str, deadline: float) -> None:
                    metadata = {
                        MetaKeys.TIMEOUT_S: args.hold_s,
                        MetaKeys.WORKER_INSTANCE_ID: instances[name],
                    }
                    while time.monotonic() < deadline:
                        payload = _rpc_payload(
                            "message/stream",
                            _message("NEXT", context_id=contexts[name], metadata=metadata),
                        )
                        try:
                            async with client.stream("POST", "/a2a", json=payload) as response:
                                await response.aread()
                                if response.status_code >= 400:
                                    result.request_errors += 1
                                    result.error_samples.append(
                                        f"held stream: HTTP {response.status_code}"
                                    )
                        except Exception as exc:
                            result.request_errors += 1
                            result.error_samples.append(f"held stream: {type(exc).__name__}: {exc}")
                        result.held_streams += 1

                async def burst() -> None:
                    calls: list[Any] = [
                        tasks_get_call(),
                        tasks_get_call(),
                        tasks_get_call(),
                        rpc_hub_info_call(),
                        rpc_hub_info_call(),
                        whoami_call(bob),
                        guide_call(bob),
                        guide_call(workers[-1]),
                    ]
                    selected = calls[: args.burst_size]
                    result.burst_calls += len(selected)
                    await asyncio.gather(*selected, return_exceptions=True)

                async def burst_loop(deadline: float) -> None:
                    # Offset the cadence from the 5 s accounting flush boundary so
                    # bursts do not deterministically coincide with it.
                    next_at = time.monotonic() + 0.37
                    while time.monotonic() < deadline:
                        delay = next_at - time.monotonic()
                        if delay > 0:
                            await asyncio.sleep(delay)
                        if time.monotonic() >= deadline:
                            return
                        await burst()
                        next_at += args.burst_interval_s

                started = time.monotonic()
                deadline = started + args.duration_s
                heartbeat_tasks = [
                    asyncio.create_task(
                        heartbeat_loop(
                            name,
                            index * args.heartbeat_interval_s / len(workers),
                            started,
                            deadline,
                        )
                    )
                    for index, name in enumerate(workers)
                ]
                held_tasks = [
                    asyncio.create_task(held_stream(name, deadline))
                    for name in HELD_WORKERS
                    if name in workers
                ]
                burst_task = asyncio.create_task(burst_loop(deadline))
                await asyncio.gather(
                    *heartbeat_tasks,
                    *held_tasks,
                    burst_task,
                    return_exceptions=True,
                )
                for task_handle in (*heartbeat_tasks, *held_tasks, burst_task):
                    if not task_handle.done():
                        task_handle.cancel()
                await asyncio.gather(
                    *heartbeat_tasks,
                    *held_tasks,
                    burst_task,
                    return_exceptions=True,
                )

            with sqlite3.connect(settings.database_path) as connection:
                result.call_log_rows = int(
                    connection.execute("SELECT COUNT(*) FROM call_log").fetchone()[0]
                )
    finally:
        root_logger.removeHandler(counter)
    result.lock_errors = len(counter.messages)
    for message in counter.messages[:3]:
        result.error_samples.append(f"lock: {message.splitlines()[0][:160]}")
    return result


def _format_table(off: dict[str, Any], on: dict[str, Any]) -> str:
    header = (
        f"{'HUB_CALL_ACCOUNTING':<20} {'samples':>7} {'p50 ms':>8} {'p95 ms':>8}"
        f" {'max ms':>8} {'lock errs':>9} {'req errs':>8} {'held':>5} {'rows':>6}"
    )
    rows = [header, "-" * len(header)]
    for item in (off, on):
        rows.append(
            f"{('0 (off)' if not item['accounting'] else '1 (on)'):<20} "
            f"{item['samples']:>7} {item['p50_ms']:>8.3f} {item['p95_ms']:>8.3f} "
            f"{item['max_ms']:>8.3f} {item['lock_errors']:>9} {item['request_errors']:>8} "
            f"{item['held_streams']:>5} {item['call_log_rows']:>6}"
        )
    return "\n".join(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration-s", type=float, default=DEFAULT_DURATION_S)
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--heartbeat-interval-s", type=float, default=DEFAULT_HEARTBEAT_INTERVAL_S)
    parser.add_argument("--burst-interval-s", type=float, default=DEFAULT_BURST_INTERVAL_S)
    parser.add_argument("--burst-size", type=int, default=DEFAULT_BURST_SIZE)
    parser.add_argument("--hold-s", type=float, default=DEFAULT_HOLD_S)
    parser.add_argument("--json", action="store_true", help="emit JSON instead of a table")
    args = parser.parse_args()
    if not 2 <= args.workers <= len(WORKERS):
        parser.error(f"--workers must be between 2 and {len(WORKERS)}")
    if args.duration_s <= 0 or args.burst_interval_s <= 0 or args.hold_s <= 0:
        parser.error("durations must be positive")
    if not 1 <= args.burst_size <= 8:
        parser.error("--burst-size must be between 1 and 8")
    if args.heartbeat_interval_s <= 0:
        parser.error("--heartbeat-interval-s must be positive")

    logging.basicConfig(level=logging.ERROR, format="%(levelname)s:%(name)s:%(message)s")
    off_result = asyncio.run(_run_mode(args, accounting=False))
    on_result = asyncio.run(_run_mode(args, accounting=True))
    off = off_result.summary()
    on = on_result.summary()
    added_p95 = round(on["p95_ms"] - off["p95_ms"], 3)
    added_p50 = round(on["p50_ms"] - off["p50_ms"], 3)
    verdict = (
        "exceeds threshold: buffer writes off the request path"
        if added_p95 > P95_THRESHOLD_MS or on["lock_errors"] > 0
        else "within threshold"
    )
    output = {
        "workload": {
            "workers": args.workers,
            "heartbeat_interval_s": args.heartbeat_interval_s,
            "duration_s": args.duration_s,
            "burst_interval_s": args.burst_interval_s,
            "burst_size": args.burst_size,
            "hold_s": args.hold_s,
        },
        "off": off,
        "on": on,
        "added_p50_ms": added_p50,
        "added_p95_ms": added_p95,
        "p95_threshold_ms": P95_THRESHOLD_MS,
        "verdict": verdict,
        "error_samples": (off_result.error_samples + on_result.error_samples)[:10],
    }
    if args.json:
        print(json.dumps(output, indent=2))
    else:
        print(_format_table(off, on))
        print(
            f"\nadded p50 {added_p50:+.3f} ms, added p95 {added_p95:+.3f} ms "
            f"(threshold {P95_THRESHOLD_MS:.0f} ms); {on['lock_errors']} lock error(s) -> {verdict}"
        )
        if output["error_samples"]:
            print("samples:", *output["error_samples"], sep="\n  ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
