from __future__ import annotations

import importlib.util
import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "archive-run.py"
SPEC = importlib.util.spec_from_file_location("archive_run", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
collector = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collector)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def record(path: Path, **fields: str) -> None:
    write(path, json.dumps(fields) + "\n")


def state_for(run: Path) -> Path:
    worktrees = run / "worktrees"
    write(worktrees / "robomate-root.json", "{}")
    state = worktrees / run.name / "state"
    state.mkdir(parents=True)
    return state


def create_records(db: sqlite3.Connection, *runs: tuple[str, str]) -> None:
    db.executescript(
        "CREATE TABLE workflow (run_id TEXT, status TEXT, statement_sha256 TEXT, created TEXT);"
        "CREATE TABLE statement (sha256 TEXT, bytes BLOB);"
    )
    for run_id, status in runs:
        statement = f"Work for {run_id}\n".encode()
        digest = sha256(statement).hexdigest()
        db.execute("INSERT INTO workflow VALUES (?, ?, ?, ?)", (run_id, status, digest, run_id))
        db.execute("INSERT INTO statement VALUES (?, ?)", (digest, statement))
    db.commit()


def test_archive_collects_each_workflow_and_a_standalone_wal_backup(tmp_path: Path) -> None:
    source = tmp_path / "source"
    run = source / "my-run"
    state = state_for(run)
    for run_id in ("run1", "run2"):
        directory = state / "runs" / run_id
        record(directory / "manifest.json", pr_url=f"https://example.com/pull/{run_id}")
        write(directory / "report.md", "Final report")
        write(directory / "closeout/index.json", "{}")
        write(directory / "post-run/report.md", f"Post-run review {run_id}")
        write(directory / "denise/tmp/excluded.txt", "scratch")
        write(directory / "denise/reports/consultation.md", "diagnosis")
    write(state / "logs/hub.log", "service log")
    write(run / "logs/hub.log", "launcher log")
    write(run / "logs/charlie.log", "agent log")
    for path in (run / "logs/charlie.log.lock", run / "tmp/cache", state.parent / "token/token"):
        write(path, "excluded")
    extras = tmp_path / "supplement"
    write(extras / run.name / "run.toml", "config")
    write(
        source / "post-run-reports/reviewed/post-run-report.other-my-run.md", "Post-run review run2"
    )
    write(source / "post-run-reports/reviewed/prr-record.other-my-run.json", "{}")
    write(source / "post-run-reports/reviewed/post-run-report.unrelated-my-run.md", "wrong report")
    destination = tmp_path / "archive"
    args = ["--runs-root", str(source), "--output", str(destination), "--extras", str(extras)]

    with closing(sqlite3.connect(state / "hub.db")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        create_records(db, ("run1", "done"), ("run2", "abandoned"))
        assert (state / "hub.db-wal").stat().st_size > 0
        assert collector.main(args) == 0

    archive = destination / run.name
    with closing(sqlite3.connect(archive / "hub/hub.db")) as backup:
        assert backup.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert backup.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert backup.execute("SELECT run_id FROM workflow ORDER BY run_id").fetchall() == [
            ("run1",),
            ("run2",),
        ]
    assert (archive / "logs/hub/hub.log").read_text() == "service log"
    assert (archive / "logs/launcher/hub.log").read_text() == "launcher log"
    assert (archive / "hub/robomate-root.json").is_file()
    assert (archive / "runs/run2/post-run/report.md").read_text() == "Post-run review run2"
    assert (archive / "runs/run1/closeout/index.json").is_file()
    assert (archive / "runs/run2/statement.md").read_bytes() == b"Work for run2\n"
    assert (archive / "runs/run2/denise/reports/consultation.md").is_file()
    assert (archive / "extras/run.toml").read_text() == "config"
    assert (archive / "post-run-reports/reviewed/prr-record.other-my-run.json").is_file()
    assert not list(archive.rglob("post-run-report.unrelated-my-run.md"))
    assert not list(archive.rglob("excluded.txt"))
    assert not list(archive.rglob("*.lock"))
    assert not list(archive.rglob("token"))
    assert collector.main(args) == 1
    assert (archive / "runs/run2/statement.md").read_bytes() == b"Work for run2\n"


def test_archive_only_exports_recorded_conversations_and_continues_the_batch(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    run = source / "finished"
    state = state_for(run)
    pending = state_for(source / "unfinished")
    with closing(sqlite3.connect(state / "hub.db")) as db:
        create_records(db, ("run1", "done"))
    with closing(sqlite3.connect(pending / "hub.db")) as db:
        create_records(db, ("run2", "queued"))
    record(
        state / "sessions/alice.jsonl", agent="alice", harness="opencode", conversation_id="ses_one"
    )
    record(
        state / "sessions/bob.jsonl", agent="bob", harness="opencode", conversation_id="ses_missing"
    )
    record(
        state / "runs/run1/post-run/record.json", harness="codex", conversation_id="exact-codex-id"
    )
    codex = tmp_path / "codex"
    write(codex / "archived_sessions/rollout-2026-exact-codex-id.jsonl", "matching rollout")
    write(codex / "archived_sessions/rollout-2026-other-id.jsonl", "unrelated rollout")
    db_path = tmp_path / "opencode.db"
    with closing(sqlite3.connect(db_path)) as db:
        db.executescript(
            "CREATE TABLE session_v2 (id TEXT, share_url TEXT);"
            "CREATE TABLE session_message (id TEXT, session_id TEXT, seq INTEGER, data TEXT);"
            "CREATE TABLE session_part "
            "(message_id TEXT, session_id TEXT, ordinal INTEGER, data TEXT);"
            "CREATE TABLE credential (secret TEXT);"
            "INSERT INTO session_v2 VALUES ('ses_one', 'private share');"
            "INSERT INTO session_v2 VALUES ('ses_unrelated', NULL);"
            "INSERT INTO session_message VALUES ('message', 'ses_one', 1, 'selected');"
            "INSERT INTO session_message VALUES ('other', 'ses_unrelated', 1, 'unrelated');"
            "INSERT INTO session_part VALUES ('message', 'ses_one', 0, 'selected part');"
            "INSERT INTO credential VALUES ('private login');"
        )
    destination = tmp_path / "archive"
    assert (
        collector.main(
            [
                "--runs-root",
                str(source),
                "--output",
                str(destination),
                "--opencode-db",
                str(db_path),
                "--codex-home",
                str(codex),
            ]
        )
        == 1
    )
    archive = destination / run.name
    assert not (destination / "unfinished").exists()
    assert not list(destination.glob(".archive-*"))
    entry = archive / "transcripts/opencode/ses_one/session.json"
    exported = json.loads(entry.read_text())
    assert exported["session"] == {"id": "ses_one"}
    assert [row["data"] for row in exported["messages"]] == ["selected"]
    assert [row["data"] for row in exported["parts"]] == ["selected part"]
    assert not list(archive.rglob("*other-id.jsonl"))
    assert len(list(archive.rglob("*exact-codex-id.jsonl"))) == 1
    inventory = json.loads((archive / "inventory.json").read_text())
    assert (
        next(row for row in inventory["transcripts"] if row["conversation_id"] == "ses_missing")[
            "status"
        ]
        == "missing"
    )
