"""Global comparative analytics database and CSV export engine."""

from __future__ import annotations

import csv
import io
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def analytics_db_path() -> Path:
    """Return the machine-wide analytics database path beside hubs.json."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        configured = Path(os.environ.get("XDG_STATE_HOME", ""))
        base = configured if configured.is_absolute() else Path.home() / ".local" / "state"
    return base / "robomate" / "analytics.db"


def init_analytics_db(path: Path | None = None) -> Path:
    """Initialize global analytics.db with WAL mode and busy timeout."""
    target = path or analytics_db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(target) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS run_summary (
                run_id TEXT PRIMARY KEY,
                workflow_id TEXT,
                issue_key TEXT,
                date TEXT NOT NULL,
                status TEXT NOT NULL,
                harness_alice TEXT,
                harness_bob TEXT,
                harness_charlie TEXT,
                model_bob TEXT,
                input_tokens INTEGER DEFAULT 0,
                output_tokens INTEGER DEFAULT 0,
                reasoning_tokens INTEGER DEFAULT 0,
                cache_read_tokens INTEGER DEFAULT 0,
                cache_write_tokens INTEGER DEFAULT 0,
                total_credits REAL DEFAULT 0.0,
                review_rounds INTEGER DEFAULT 0,
                duration_seconds REAL DEFAULT 0.0,
                created_at TEXT NOT NULL,
                completed_at TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_run_summary_date ON run_summary(date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_run_summary_issue ON run_summary(issue_key)")
    return target


def upsert_run_summary(
    hub_db_path: Path,
    run_id: str,
    analytics_path: Path | None = None,
) -> dict[str, Any] | None:
    """Read run statistics from a workspace hub.db and upsert one aggregated row into analytics.db."""
    if not hub_db_path.exists():
        return None

    target = init_analytics_db(analytics_path)

    # 1. Read facts from local workspace hub.db
    with sqlite3.connect(hub_db_path) as hub_conn:
        hub_conn.row_factory = sqlite3.Row
        hub_conn.execute("PRAGMA busy_timeout = 5000")

        wf = hub_conn.execute(
            "SELECT id, run_id, status, goal, created FROM workflow WHERE run_id = ? LIMIT 1",
            (run_id,),
        ).fetchone()

        if wf is None:
            return None

        # Extract issue key from goal / headline if present (e.g. RTR-4739)
        import re
        goal_text = wf["goal"] or ""
        issue_match = re.search(r"\b([A-Z]+-\d+)\b", goal_text)
        issue_key = issue_match.group(1) if issue_match else "N/A"

        # Agents and harnesses
        agents_rows = hub_conn.execute(
            "SELECT name, standing_role, harness, model FROM agent"
        ).fetchall()
        agents_by_role = {row["standing_role"]: dict(row) for row in agents_rows}
        harness_alice = agents_by_role.get("orchestrator", {}).get("harness") or "codex"
        harness_bob = agents_by_role.get("implementer", {}).get("harness") or "codex"
        harness_charlie = agents_by_role.get("reviewer", {}).get("harness") or "claude-code"
        model_bob = agents_by_role.get("implementer", {}).get("model") or "gpt-5.6-terra"

        # Token totals from token_accounting
        token_stats = None
        try:
            token_stats = hub_conn.execute(
                """
                SELECT
                    COALESCE(SUM(input_tokens), 0) as input_tokens,
                    COALESCE(SUM(output_tokens), 0) as output_tokens,
                    COALESCE(SUM(reasoning_tokens), 0) as reasoning_tokens,
                    COALESCE(SUM(cache_read_tokens), 0) as cache_read_tokens,
                    COALESCE(SUM(cache_write_tokens), 0) as cache_write_tokens,
                    COALESCE(SUM(estimated_credits), 0.0) as total_credits
                FROM token_accounting
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            pass

        # Review rounds
        review_rounds = hub_conn.execute(
            "SELECT COUNT(*) FROM task WHERE workflow_id = ? AND role = 'reviewer'",
            (wf["id"],),
        ).fetchone()[0]

    record = {
        "run_id": run_id,
        "workflow_id": wf["id"],
        "issue_key": issue_key,
        "date": (wf["created"] or datetime.now(UTC).isoformat())[:10],
        "status": wf["status"],
        "harness_alice": harness_alice,
        "harness_bob": harness_bob,
        "harness_charlie": harness_charlie,
        "model_bob": model_bob,
        "input_tokens": token_stats["input_tokens"] if token_stats else 0,
        "output_tokens": token_stats["output_tokens"] if token_stats else 0,
        "reasoning_tokens": token_stats["reasoning_tokens"] if token_stats else 0,
        "cache_read_tokens": token_stats["cache_read_tokens"] if token_stats else 0,
        "cache_write_tokens": token_stats["cache_write_tokens"] if token_stats else 0,
        "total_credits": round(float(token_stats["total_credits"]), 4) if token_stats else 0.0,
        "review_rounds": review_rounds,
        "duration_seconds": 0.0,
        "created_at": wf["created"] or datetime.now(UTC).isoformat(),
        "completed_at": datetime.now(UTC).isoformat() if wf["status"] in ("completed", "abandoned") else None,
    }

    # 2. Concurrency-safe single summary upsert with busy_timeout
    with sqlite3.connect(target) as analytics_conn:
        analytics_conn.execute("PRAGMA journal_mode = WAL")
        analytics_conn.execute("PRAGMA busy_timeout = 10000")
        columns = ", ".join(record.keys())
        placeholders = ", ".join(f":{k}" for k in record.keys())
        update_set = ", ".join(
            f"{k} = excluded.{k}"
            for k in record.keys()
            if k not in ("run_id", "created_at")
        )
        sql = f"""
            INSERT INTO run_summary ({columns}) VALUES ({placeholders})
            ON CONFLICT(run_id) DO UPDATE SET {update_set}
        """
        analytics_conn.execute(sql, record)

    return record


def export_metrics_csv(
    analytics_path: Path | None = None,
    out_path: Path | None = None,
) -> str:
    """Export all completed and in-flight run summaries to a CSV string/file."""
    target = analytics_path or analytics_db_path()
    if not target.exists():
        init_analytics_db(target)

    output = io.StringIO()
    fieldnames = [
        "run_id",
        "issue_key",
        "date",
        "status",
        "harness_alice",
        "harness_bob",
        "harness_charlie",
        "model_bob",
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "total_credits",
        "review_rounds",
        "duration_seconds",
        "created_at",
        "completed_at",
    ]

    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()

    with sqlite3.connect(target) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        rows = conn.execute("SELECT * FROM run_summary ORDER BY date DESC, rowid DESC").fetchall()
        for row in rows:
            row_dict = {k: row[k] if k in row.keys() else "" for k in fieldnames}
            writer.writerow(row_dict)

    csv_text = output.getvalue()
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(csv_text, encoding="utf-8")

    return csv_text
