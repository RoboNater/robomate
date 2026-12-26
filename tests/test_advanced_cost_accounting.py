"""Tests for advanced cost accounting, anomaly watchdog, and model advisory."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from agent_hub.accounting import CallAccounting
from agent_hub.analytics_export import get_model_leaderboard, record_benchmark_score
from agent_hub.database import initialize_database
from agent_hub_common.accounting import CallRecord
from agent_hub_common.clock import utcnow_iso
from agent_hub_common.cost_accounting import (
    ModelTier,
    TokenPoolManager,
    classify_model_tier,
    compute_credits,
    evaluate_model_fit,
    resolve_rates,
)


def test_model_pricing_and_tiers() -> None:
    # Amazon Ergo (cheap orchestration)
    ergo_rate = resolve_rates("amazon-ergo")
    assert ergo_rate.input_per_m == 0.15
    assert ergo_rate.output_per_m == 0.60
    assert classify_model_tier("amazon-ergo") == ModelTier.TINY

    # Genesis 11 (cost-effective implementation)
    genesis_rate = resolve_rates("genesis-11")
    assert genesis_rate.input_per_m == 0.50
    assert genesis_rate.output_per_m == 2.00
    assert classify_model_tier("genesis-11") == ModelTier.MEDIUM

    # Claude Opus (high-cost frontier)
    opus_rate = resolve_rates("claude-opus-4-6")
    assert opus_rate.input_per_m == 15.00
    assert opus_rate.output_per_m == 75.00
    assert classify_model_tier("claude-opus-4-6") == ModelTier.LARGE

    # Claude Sonnet
    sonnet_rate = resolve_rates("claude-3-7-sonnet")
    assert sonnet_rate.input_per_m == 3.00
    assert sonnet_rate.output_per_m == 15.00

    # Cache read discount (~90%)
    cost_cached = compute_credits(cache_read_tokens=1_000_000, model_name="claude-3-7-sonnet")
    assert cost_cached == 0.30


def test_evaluate_model_fit_warnings() -> None:
    # Alice with Opus should produce an orchestration cost warning
    alice_fit = evaluate_model_fit("alice", "claude-opus-4-6", task_size="medium")
    assert alice_fit["warning"] is not None
    assert "orchestrat" in alice_fit["warning"].lower()
    assert "Ergo" in alice_fit["recommendation"]

    # Charlie with tiny model should produce review defect risk warning
    charlie_fit = evaluate_model_fit("charlie", "amazon-ergo", task_size="medium")
    assert charlie_fit["warning"] is not None
    assert "subtle bugs" in charlie_fit["warning"].lower()
    assert "Sonnet" in charlie_fit["recommendation"] or "Opus" in charlie_fit["recommendation"]

    # Bob with Opus on medium task should warn about token drain
    bob_fit = evaluate_model_fit("bob", "claude-opus-4-6", task_size="medium")
    assert bob_fit["warning"] is not None
    assert "drain" in bob_fit["warning"].lower()
    assert "Genesis" in bob_fit["recommendation"]

    # Bob with Genesis on medium task should be balanced
    bob_balanced = evaluate_model_fit("bob", "genesis-11", task_size="medium")
    assert bob_balanced["warning"] is None


def test_anomaly_watchdog_detects_polling_loop(tmp_path: Path) -> None:
    db_path = tmp_path / "hub.db"
    initialize_database(db_path)
    accounting = CallAccounting(database_path=db_path, enabled=True)
    ts = utcnow_iso()

    # Simulate an agent calling 'whoami' 5 times in rapid succession without 'await_assignment'
    for _ in range(5):
        accounting.record(
            CallRecord(
                boundary="a2a",
                actor="bob",
                tool="whoami",
                started=ts,
                finished=ts,
                outcome="ok",
                bytes_in=500,
                bytes_out=2000,
                status=200,
            )
        )

    summary = accounting.get_token_summary()
    assert summary["loop_detected"] is True
    assert summary["anomaly_count"] >= 1
    anom = summary["anomalies"][0]
    assert anom["anomaly_type"] == "polling_loop"
    assert anom["actor"] == "bob"
    assert anom["tool"] == "whoami"


def test_anomaly_watchdog_burst_activity(tmp_path: Path) -> None:
    db_path = tmp_path / "hub.db"
    initialize_database(db_path)
    accounting = CallAccounting(database_path=db_path, enabled=True)
    ts = utcnow_iso()

    # 12 calls with varying tools to trigger burst activity detection
    tools = ["tool_a", "tool_b", "tool_c", "tool_d"]
    for i in range(12):
        accounting.record(
            CallRecord(
                boundary="a2a",
                actor="charlie",
                tool=tools[i % len(tools)],
                started=ts,
                finished=ts,
                outcome="ok",
                bytes_in=1000,
                bytes_out=5000,
                status=200,
            )
        )

    summary = accounting.get_token_summary()
    assert summary["anomaly_count"] >= 1
    burst_events = [a for a in summary["anomalies"] if a["anomaly_type"] == "burst_rate"]
    assert len(burst_events) == 1
    assert burst_events[0]["actor"] == "charlie"


def test_call_accounting_dynamic_model_resolution(tmp_path: Path) -> None:
    db_path = tmp_path / "hub.db"
    initialize_database(db_path)
    ts = utcnow_iso()

    # Register agent with custom model
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO agent (name, status, standing_role, model, last_seen)
            VALUES ('ergo_alice', 'idle', 'orchestrator', 'amazon-ergo', :ts)
            """,
            {"ts": ts},
        )

    accounting = CallAccounting(database_path=db_path, enabled=True)
    accounting.record(
        CallRecord(
            boundary="a2a",
            actor="ergo_alice",
            tool="get_state",
            started=ts,
            finished=ts,
            outcome="ok",
            bytes_in=400,
            bytes_out=4000,
            status=200,
        )
    )

    summary = accounting.get_token_summary()
    assert "ergo_alice" in summary["by_actor"]
    assert "amazon-ergo" in summary["by_model"]


def test_token_pool_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GENESIS_TOKEN_US", "tok_us_12345")
    monkeypatch.setenv("GENESIS_TOKEN_GLOBAL", "tok_global_67890")
    monkeypatch.setenv("GENESIS_TOKEN", "tok_global_67890")
    monkeypatch.setenv("ROBOMATE_TOKEN_POOL", "global")

    manager = TokenPoolManager()
    assert manager.get_active_pool() == "global"

    prev, new_pool = manager.switch_pool("us")
    assert prev == "global"
    assert new_pool == "us"
    assert manager.get_active_pool() == "us"

    # Auto-switch on 429 quota exhaustion
    switched = manager.auto_switch_on_exhaustion("HTTP 429: monthly credit quota exceeded")
    assert switched is True
    assert manager.get_active_pool() == "global"


def test_benchmark_score_recording_and_leaderboard(tmp_path: Path) -> None:
    analytics_db = tmp_path / "test_analytics.db"

    # Setup mock rbm-bench results directory
    res_dir = tmp_path / "eval_results_run_01"
    res_dir.mkdir()
    (res_dir / "score.json").write_text(
        json.dumps(
            {
                "status": "scored",
                "recall_blocking": 0.85,
                "false_positives": 1,
                "workflow_status": "completed",
            }
        ),
        encoding="utf-8",
    )
    (res_dir / "config.json").write_text(
        json.dumps(
            {
                "case": "cases/review-307-r1.json",
                "charlie_model": "claude-3-7-sonnet",
                "charlie_harness": "claude-code",
            }
        ),
        encoding="utf-8",
    )
    (res_dir / "summary.json").write_text(
        json.dumps({"case": "review-307-r1", "kind": "review", "workflow_status": "completed"}),
        encoding="utf-8",
    )
    (res_dir / "hub-report.json").write_text(json.dumps({"total_credits": 0.40}), encoding="utf-8")

    entry = record_benchmark_score(res_dir, analytics_path=analytics_db)
    assert entry is not None
    assert entry["model"] == "claude-3-7-sonnet"
    assert entry["quality_score"] == 0.80  # 0.85 - 0.05*1
    assert entry["efficiency_index"] == 200.0  # (0.80 / 0.40) * 100

    leaderboard = get_model_leaderboard(analytics_path=analytics_db)
    assert len(leaderboard) == 1
    assert leaderboard[0]["model"] == "claude-3-7-sonnet"
    assert leaderboard[0]["avg_quality"] == 0.80
    assert leaderboard[0]["avg_efficiency"] == 200.0
