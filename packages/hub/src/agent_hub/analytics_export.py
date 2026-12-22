"""Global comparative analytics database and CSV export engine."""

from __future__ import annotations

import contextlib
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
                model_alice TEXT,
                model_bob TEXT,
                model_charlie TEXT,
                input_tokens INTEGER DEFAULT 0,
                output_tokens INTEGER DEFAULT 0,
                reasoning_tokens INTEGER DEFAULT 0,
                cache_read_tokens INTEGER DEFAULT 0,
                cache_write_tokens INTEGER DEFAULT 0,
                total_credits REAL DEFAULT 0.0,
                quality_score REAL DEFAULT 0.0,
                efficiency_index REAL DEFAULT 0.0,
                recall_blocking REAL,
                false_positives INTEGER DEFAULT 0,
                review_rounds INTEGER DEFAULT 0,
                duration_seconds REAL DEFAULT 0.0,
                created_at TEXT NOT NULL,
                completed_at TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_run_summary_date ON run_summary(date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_run_summary_issue ON run_summary(issue_key)")

        # Migration columns if run_summary table previously existed with fewer columns
        info_rows = conn.execute("PRAGMA table_info(run_summary)").fetchall()
        existing_cols = {row[1] for row in info_rows}
        for col_def in (
            "model_alice TEXT",
            "model_charlie TEXT",
            "quality_score REAL DEFAULT 0.0",
            "efficiency_index REAL DEFAULT 0.0",
            "recall_blocking REAL",
            "false_positives INTEGER DEFAULT 0",
        ):
            col_name = col_def.split()[0]
            if col_name not in existing_cols:
                with contextlib.suppress(sqlite3.OperationalError):
                    conn.execute(f"ALTER TABLE run_summary ADD COLUMN {col_def}")

        # Benchmark evaluations table (from rbm-bench replays)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS benchmark_scores (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                case_id TEXT NOT NULL,
                case_kind TEXT NOT NULL,
                role TEXT NOT NULL,
                model TEXT NOT NULL,
                harness TEXT,
                quality_score REAL DEFAULT 0.0,
                recall_blocking REAL,
                false_positives INTEGER DEFAULT 0,
                total_credits REAL DEFAULT 0.0,
                efficiency_index REAL DEFAULT 0.0,
                workflow_status TEXT,
                checks_json TEXT,
                ts TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bench_model ON benchmark_scores(model)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bench_role ON benchmark_scores(role)")
    return target


def upsert_run_summary(
    hub_db_path: Path,
    run_id: str,
    analytics_path: Path | None = None,
) -> dict[str, Any] | None:
    """Read run statistics from a workspace hub.db and upsert one row into analytics.db."""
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
        model_alice = agents_by_role.get("orchestrator", {}).get("model") or "amazon-ergo"
        model_bob = agents_by_role.get("implementer", {}).get("model") or "genesis-11"
        model_charlie = agents_by_role.get("reviewer", {}).get("model") or "claude-3-7-sonnet"

        # Token totals from token_accounting
        token_stats = None
        with contextlib.suppress(sqlite3.OperationalError):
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
        "model_alice": model_alice,
        "model_bob": model_bob,
        "model_charlie": model_charlie,
        "input_tokens": token_stats["input_tokens"] if token_stats else 0,
        "output_tokens": token_stats["output_tokens"] if token_stats else 0,
        "reasoning_tokens": token_stats["reasoning_tokens"] if token_stats else 0,
        "cache_read_tokens": token_stats["cache_read_tokens"] if token_stats else 0,
        "cache_write_tokens": token_stats["cache_write_tokens"] if token_stats else 0,
        "total_credits": round(float(token_stats["total_credits"]), 4) if token_stats else 0.0,
        "review_rounds": review_rounds,
        "duration_seconds": 0.0,
        "created_at": wf["created"] or datetime.now(UTC).isoformat(),
        "completed_at": (
            datetime.now(UTC).isoformat() if wf["status"] in ("completed", "abandoned") else None
        ),
    }

    # 2. Concurrency-safe single summary upsert with busy_timeout
    with sqlite3.connect(target) as analytics_conn:
        analytics_conn.execute("PRAGMA journal_mode = WAL")
        analytics_conn.execute("PRAGMA busy_timeout = 10000")
        columns = ", ".join(record)
        placeholders = ", ".join(f":{k}" for k in record)
        update_set = ", ".join(
            f"{k} = excluded.{k}" for k in record if k not in ("run_id", "created_at")
        )
        sql = f"""
            INSERT INTO run_summary ({columns}) VALUES ({placeholders})
            ON CONFLICT(run_id) DO UPDATE SET {update_set}
        """
        analytics_conn.execute(sql, record)

    return record


def record_benchmark_score(
    results_path: Path,
    analytics_path: Path | None = None,
) -> dict[str, Any] | None:
    """Read rbm-bench results directory and record quality & efficiency in analytics.db."""
    score_file = results_path / "score.json"
    if not score_file.exists():
        return None

    import json

    score_data = json.loads(score_file.read_text(encoding="utf-8"))
    config_file = results_path / "config.json"
    config_data = (
        json.loads(config_file.read_text(encoding="utf-8")) if config_file.exists() else {}
    )
    summary_file = results_path / "summary.json"
    summary_data = (
        json.loads(summary_file.read_text(encoding="utf-8")) if summary_file.exists() else {}
    )

    run_id = results_path.name
    case_path = config_data.get("case", "")
    case_id = Path(case_path).stem if case_path else summary_data.get("case", "unknown_case")
    case_kind = summary_data.get("kind", "review" if "recall_blocking" in score_data else "refix")

    # Determine evaluated role and model
    role = "reviewer" if case_kind == "review" else "implementer"
    model = (
        config_data.get("charlie_model")
        if role == "reviewer"
        else (config_data.get("bob_model") or "unknown_model")
    )
    harness = (
        config_data.get("charlie_harness")
        if role == "reviewer"
        else (config_data.get("bob_harness") or "unknown_harness")
    )

    # Compute Quality Score (0.0 to 1.0)
    quality_score = 0.0
    recall_blocking = score_data.get("recall_blocking")
    false_positives = score_data.get("false_positives", 0)

    if case_kind == "review":
        raw_recall = float(recall_blocking or 0.0)
        # Deduct small penalty for false positives
        quality_score = max(0.0, round(raw_recall - (0.05 * false_positives), 3))
    else:
        # Refix validation checks
        checks = score_data.get("checks", {})
        if checks:
            passed = sum(1 for v in checks.values() if v is True)
            quality_score = round(passed / len(checks), 3)
        elif score_data.get("workflow_status") == "completed":
            quality_score = 0.8

    # Extract total credits from hub-report.json or summary
    total_credits = 0.0
    hub_report_file = results_path / "hub-report.json"
    if hub_report_file.exists():
        with contextlib.suppress(Exception):
            hr = json.loads(hub_report_file.read_text(encoding="utf-8"))
            total_credits = float(hr.get("credits") or hr.get("total_credits") or 0.0)

    if total_credits <= 0.0:
        # Fallback default estimate if hub report had call accounting off
        total_credits = 0.5 if role == "reviewer" else 5.0

    # Efficiency Index = (Quality Score / Total Credits) * 100
    efficiency_index = round((quality_score / max(total_credits, 0.02)) * 100, 2)

    entry = {
        "run_id": run_id,
        "case_id": case_id,
        "case_kind": case_kind,
        "role": role,
        "model": model,
        "harness": harness,
        "quality_score": quality_score,
        "recall_blocking": recall_blocking,
        "false_positives": false_positives,
        "total_credits": round(total_credits, 4),
        "efficiency_index": efficiency_index,
        "workflow_status": score_data.get("workflow_status")
        or summary_data.get("workflow_status", "unknown"),
        "checks_json": json.dumps(score_data.get("checks", {})),
        "ts": datetime.now(UTC).isoformat(),
    }

    target = init_analytics_db(analytics_path)
    with sqlite3.connect(target) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 10000")
        columns = ", ".join(entry)
        placeholders = ", ".join(f":{k}" for k in entry)
        conn.execute(
            f"INSERT INTO benchmark_scores ({columns}) VALUES ({placeholders})",
            entry,
        )

        # Also update run_summary with quality & efficiency if present
        conn.execute(
            """
            UPDATE run_summary
            SET quality_score = :quality_score,
                efficiency_index = :efficiency_index,
                recall_blocking = :recall_blocking,
                false_positives = :false_positives
            WHERE run_id = :run_id
            """,
            {
                "quality_score": quality_score,
                "efficiency_index": efficiency_index,
                "recall_blocking": recall_blocking,
                "false_positives": false_positives,
                "run_id": run_id,
            },
        )

    return entry


def get_model_leaderboard(
    role: str | None = None,
    analytics_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Return model rankings sorted by bang-for-the-buck (efficiency index)."""
    target = init_analytics_db(analytics_path)

    where_clause = ""
    params: dict[str, Any] = {}
    if role:
        where_clause = "WHERE role = :role"
        params["role"] = role

    query = f"""
        SELECT
            model,
            role,
            COUNT(*) as sample_count,
            ROUND(AVG(quality_score), 3) as avg_quality,
            ROUND(AVG(total_credits), 3) as avg_credits,
            ROUND(AVG(efficiency_index), 2) as avg_efficiency
        FROM benchmark_scores
        {where_clause}
        GROUP BY model, role
        ORDER BY avg_efficiency DESC, avg_quality DESC
    """
    with sqlite3.connect(target) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]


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
        "model_alice",
        "model_bob",
        "model_charlie",
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "total_credits",
        "quality_score",
        "efficiency_index",
        "recall_blocking",
        "false_positives",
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
            data = dict(row)
            row_dict = {k: data.get(k, "") for k in fieldnames}
            writer.writerow(row_dict)

    csv_text = output.getvalue()
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(csv_text, encoding="utf-8")

    return csv_text
