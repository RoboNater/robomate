import csv
import io
from pathlib import Path

from agent_hub.analytics_export import export_metrics_csv, init_analytics_db, upsert_run_summary
from agent_hub.database import initialize_database


def test_init_and_export_empty_analytics(tmp_path: Path) -> None:
    db_path = tmp_path / "analytics.db"
    init_analytics_db(db_path)
    assert db_path.exists()

    csv_text = export_metrics_csv(analytics_path=db_path)
    reader = csv.reader(io.StringIO(csv_text))
    header = next(reader)
    assert "run_id" in header
    assert "total_credits" in header


def test_upsert_and_export_run_summary(tmp_path: Path) -> None:
    hub_db = tmp_path / "hub.db"
    initialize_database(hub_db)

    # Missing run returns None
    result = upsert_run_summary(hub_db, "nonexistent-run", analytics_path=tmp_path / "analytics.db")
    assert result is None

    # Missing hub db returns None
    assert upsert_run_summary(tmp_path / "missing.db", "run-1") is None
