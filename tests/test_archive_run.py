from __future__ import annotations

import ctypes
import importlib.util
import json
import re
import sqlite3
import stat
import sys
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from agent_hub.database import initialize_database
from agent_hub.store import HubStore

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str, relative: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


collector = _load_script("archive_run", "scripts/archive-run.py")
hub_report = _load_script("hub_report_for_archive", "scripts/hub-report.py")


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def record(path: Path, **fields: Any) -> None:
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


def _windows_dacl_sddl(path: Path) -> str:
    """Return the NTFS DACL SDDL string for *path* on native Windows."""
    if sys.platform != "win32":
        raise AssertionError("_windows_dacl_sddl is Windows-only")
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    se_file_object = 1
    dacl_security_information = 0x00000004
    sddl_revision_1 = 1

    advapi32.GetNamedSecurityInfoW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = ctypes.c_uint
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_uint),
    ]
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    p_sd = ctypes.c_void_p()
    err = advapi32.GetNamedSecurityInfoW(
        str(path),
        se_file_object,
        dacl_security_information,
        None,
        None,
        None,
        None,
        ctypes.byref(p_sd),
    )
    assert err == 0, f"GetNamedSecurityInfoW failed with error {err}"
    p_str = ctypes.c_void_p()
    try:
        ok = advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            p_sd,
            sddl_revision_1,
            dacl_security_information,
            ctypes.byref(p_str),
            None,
        )
        assert ok != 0, (
            f"ConvertSecurityDescriptorToStringSecurityDescriptorW failed: "
            f"{ctypes.get_last_error()}"
        )
        assert p_str.value is not None
        try:
            sddl = ctypes.wstring_at(p_str.value)
        finally:
            kernel32.LocalFree(p_str)
    finally:
        kernel32.LocalFree(p_sd)
    return sddl


def _sddl_trustees(sddl: str) -> set[str]:
    aces = re.findall(r"\(([^()]+)\)", sddl)
    assert aces, f"Expected at least one ACE in SDDL: {sddl}"
    return {ace.split(";")[5] for ace in aces}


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
        record(
            directory / "post-run/record.json",
            harness="codex",
            conversation_id=f"post-run-{run_id}",
        )
        write(directory / "denise/tmp/excluded.txt", "scratch")
        write(directory / "denise/reports/consultation.md", "diagnosis")
    write(state / "logs/hub.log", "service log")
    write(run / "logs/hub.log", "launcher log")
    write(run / "logs/alice.log", "alice log")
    write(run / "logs/bob.log", "bob log")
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
    with closing(sqlite3.connect(archive / "state/hub.db")) as backup:
        assert backup.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert backup.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert backup.execute("SELECT run_id FROM workflow ORDER BY run_id").fetchall() == [
            ("run1",),
            ("run2",),
        ]
    assert (archive / "state/logs/hub.log").read_text(encoding="utf-8") == "service log"
    assert (archive / "logs/launcher/hub.log").read_text(encoding="utf-8") == "launcher log"
    assert (archive / "robomate-root.json").is_file()
    assert (archive / "state/runs/run2/post-run/report.md").read_text(
        encoding="utf-8"
    ) == "Post-run review run2"
    assert (archive / "state/runs/run1/closeout/index.json").is_file()
    assert (archive / "state/runs/run2/statement.md").read_bytes() == b"Work for run2\n"
    assert (archive / "state/runs/run2/denise/reports/consultation.md").is_file()
    assert (archive / "extras/run.toml").read_text(encoding="utf-8") == "config"
    assert (archive / "post-run-reports/reviewed/prr-record.other-my-run.json").is_file()
    assert not list(archive.rglob("post-run-report.unrelated-my-run.md"))
    assert not list(archive.rglob("excluded.txt"))
    assert not list(archive.rglob("*.lock"))
    assert not list(archive.rglob("token"))
    inventory = json.loads((archive / "inventory.json").read_text(encoding="utf-8"))
    assert inventory["hub_state_dir"] == "state"
    assert inventory["post_run_reports"]["status"] == "collected"
    # Existing archive is never overwritten.
    assert collector.main(args) == 1
    assert (archive / "state/runs/run2/statement.md").read_bytes() == b"Work for run2\n"


def test_hub_report_reads_generated_archive_state_dir_directly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Criterion 1: hub-report.py --state-dir finds DB, sessions, and telemetry."""
    t0 = datetime(2026, 12, 20, 8, 0, 0, tzinfo=UTC)

    def ts(offset_s: float) -> str:
        return (
            (t0 + timedelta(seconds=offset_s))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )

    run = tmp_path / "source" / "completed-run"
    state = state_for(run)
    initialize_database(state / "hub.db")
    store = HubStore(state / "hub.db", clock=lambda: t0)
    workflow_id = store.start_workflow("Address RoboNater/robomate#1066", source="submit:stdin")
    workflow = store.get_workflow(workflow_id)
    assert workflow is not None and isinstance(workflow["run_id"], str)
    run_id = workflow["run_id"]
    store.register_worker("bob")
    task = store.assign_task("bob", "implementer", "IMPLEMENT for #1066", "Do the work")
    store.submit_result(
        task.id,
        "bob",
        {
            "outcome": "completed",
            "summary": "Done",
            "pr_url": "https://github.com/RoboNater/robomate/pull/1066",
            "head_sha": "a" * 40,
        },
    )
    with closing(sqlite3.connect(state / "hub.db")) as db:
        db.execute("UPDATE workflow SET status = 'done' WHERE id = ?", (workflow_id,))
        db.commit()

    # Launcher session records (model history + conversation IDs) and bridge telemetry
    record(
        state / "sessions/bob.jsonl",
        event="start",
        agent="bob",
        run_id=run_id,
        harness="codex",
        provider="openai",
        model="gpt-5-codex",
        effort="high",
        conversation_id="conv-bob-1",
        ts=ts(5),
    )
    bridge_rows = [
        {
            "event": "tool_call",
            "agent": "bob",
            "tool": "join",
            "call_id": "c1",
            "phase": "success",
            "outcome": "registered",
            "timestamp": ts(10),
            "duration_s": 0.5,
            "mcp_request_bytes": 120,
            "mcp_result_bytes": 480,
            "http_request_bytes": 150,
            "http_response_bytes": 510,
        },
        {
            "event": "tool_call",
            "agent": "bob",
            "tool": "submit_result",
            "call_id": "c2",
            "phase": "success",
            "outcome": "ok",
            "timestamp": ts(120),
            "duration_s": 1.0,
            "task_id": task.id,
            "mcp_request_bytes": 200,
            "mcp_result_bytes": 100,
            "http_request_bytes": 240,
            "http_response_bytes": 140,
        },
    ]
    write(
        state / "sessions/bob-bridge.jsonl",
        "\n".join(json.dumps(row) for row in bridge_rows) + "\n",
    )

    destination = tmp_path / "archive"
    assert collector.main(["--run-dir", str(run), "--output", str(destination)]) == 0
    capsys.readouterr()

    archive_state = destination / run.name / "state"
    assert hub_report.main(["--state-dir", str(archive_state), "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)

    assert report["workflow"]["status"] == "done"
    assert len(report["tasks"]) == 1
    agents = {agent["name"]: agent for agent in report["agents"]}
    bob = agents["bob"]
    assert bob["calls_source"] == "telemetry"
    assert bob["calls"]["total"] == 2
    assert bob["bytes"]["mcp"]["sent"] == 320
    assert bob["bytes"]["mcp"]["received"] == 580
    # Model entry from launcher sessions/bob.jsonl is picked up automatically
    assert any(entry["model"] == "gpt-5-codex" for entry in bob["models"])


def test_inventory_records_missing_and_failed_evidence_while_publishing_partial_archive(
    tmp_path: Path,
) -> None:
    """Criterion 2: missing closeout, post-run reports, logs, sessions, and transcripts."""
    run = tmp_path / "source" / "partial-run"
    state = state_for(run)
    with closing(sqlite3.connect(state / "hub.db")) as db:
        create_records(db, ("run1", "done"), ("run2", "done"))
    # run1: missing manifest, final report, closeout, post-run report & record
    # run2: malformed manifest.json and malformed post-run/record.json, empty closeout dir
    write(state / "runs/run2/manifest.json", "{not-json")
    write(state / "runs/run2/post-run/record.json", "{not-json")
    (state / "runs/run2/closeout").mkdir(parents=True)
    # Only alice has a session record, and her recorded transcript is absent from store
    record(
        state / "sessions/alice.jsonl",
        agent="alice",
        run_id="run1",
        harness="opencode",
        conversation_id="ses_absent",
    )
    destination = tmp_path / "archive"
    empty_opencode = tmp_path / "missing-opencode.db"

    assert (
        collector.main(
            [
                "--run-dir",
                str(run),
                "--output",
                str(destination),
                "--opencode-db",
                str(empty_opencode),
            ]
        )
        == 0
    )

    archive = destination / run.name
    assert archive.is_dir()
    inventory = json.loads((archive / "inventory.json").read_text(encoding="utf-8"))
    assert inventory["partial"] is True
    assert inventory["post_run_reports"]["status"] == "missing"

    runs_by_id = {entry["run_id"]: entry for entry in inventory["runs"]}
    run1_art = runs_by_id["run1"]["artifacts"]
    assert run1_art["statement"]["status"] == "collected"
    assert run1_art["manifest"]["status"] == "missing"
    assert run1_art["final_report"]["status"] == "missing"
    assert run1_art["closeout"]["status"] == "missing"
    assert run1_art["post_run_report"]["status"] == "missing"
    assert run1_art["post_run_record"]["status"] == "missing"

    run2_art = runs_by_id["run2"]["artifacts"]
    assert run2_art["manifest"]["status"] == "failed"
    assert run2_art["post_run_record"]["status"] == "failed"
    assert run2_art["closeout"]["status"] == "missing"

    gap_keys = {(gap["artifact"], gap["scope"], gap["status"]) for gap in inventory["gaps"]}
    assert ("closeout", "run1", "missing") in gap_keys
    assert ("closeout", "run2", "missing") in gap_keys
    assert ("post_run_report", "run1", "missing") in gap_keys
    assert ("post_run_record", "run1", "missing") in gap_keys
    assert ("post_run_record", "run2", "failed") in gap_keys
    assert ("manifest", "run1", "missing") in gap_keys
    assert ("manifest", "run2", "failed") in gap_keys
    assert ("final_report", "run1", "missing") in gap_keys
    assert ("central_post_run_report", "post-run-reports", "missing") in gap_keys
    assert ("hub_log", "hub", "missing") in gap_keys
    assert ("launcher_log", "hub", "missing") in gap_keys
    assert ("session_record", "hub", "missing") in gap_keys
    assert ("bridge_telemetry", "hub", "missing") in gap_keys
    assert ("transcript", "run1/alice", "missing") in gap_keys
    assert len(inventory["notes"]) == len(inventory["gaps"])


def test_negative_security_fixture_excludes_secrets_scratch_and_links(tmp_path: Path) -> None:
    """Triage rec 3: token/, denise/configs/, denise/tmp/, and out-of-tree links stay out."""
    outside = tmp_path / "outside-secret"
    write(outside / "secret.txt", "TOP-SECRET-OUT-OF-TREE")
    outside_file = tmp_path / "outside-file.txt"
    write(outside_file, "TOP-SECRET-FILE")

    run = tmp_path / "source" / "sec-run"
    state = state_for(run)
    with closing(sqlite3.connect(state / "hub.db")) as db:
        create_records(db, ("run1", "done"))

    # Sensitive & excluded directories
    write(state.parent / "token/token", "bearer-secret-token")
    write(state / "runs/run1/denise/configs/private.toml", "api_key = 'secret'")
    write(state / "runs/run1/denise/tmp/scratch.txt", "denise-scratch")
    write(state / "runs/run1/denise/reports/allowed.md", "allowed-denise-report")
    write(run / "tmp/run-scratch.txt", "run-scratch")
    write(run / "logs/bob.log.lock", "lock-content")
    write(state / "runs/run1/closeout/index.json", '{"ok": true}')

    # Out-of-tree link inside allowlisted trees (closeout/ and denise/reports/)
    link_dir = state / "runs/run1/denise/reports/escape-dir"
    link_file = state / "runs/run1/closeout/escape-file.txt"
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(outside), str(link_dir))
        assert link_dir.is_junction()
        # Creating file symlinks may require Developer Mode on Windows; junction is tested above.
        with suppress(OSError):
            link_file.symlink_to(outside_file)
    else:
        link_dir.symlink_to(outside, target_is_directory=True)
        link_file.symlink_to(outside_file)

    destination = tmp_path / "archive"
    assert collector.main(["--run-dir", str(run), "--output", str(destination)]) == 0

    archive = destination / run.name
    assert (archive / "state/runs/run1/denise/reports/allowed.md").is_file()
    assert (archive / "state/runs/run1/closeout/index.json").is_file()

    all_paths = [p.relative_to(archive).as_posix() for p in archive.rglob("*")]
    assert not any("token" in p for p in all_paths), f"token leaked: {all_paths}"
    assert not any("denise/configs" in p for p in all_paths), f"denise/configs leaked: {all_paths}"
    assert not any("denise/tmp" in p for p in all_paths), f"denise/tmp leaked: {all_paths}"
    assert not any("run-scratch" in p for p in all_paths), f"tmp leaked: {all_paths}"
    assert not any(p.endswith(".lock") for p in all_paths), f"lock leaked: {all_paths}"
    assert not any("escape-" in p or "secret.txt" in p for p in all_paths), (
        f"out-of-tree link leaked: {all_paths}"
    )


def test_windows_python_version_guard_rejects_pre_3_12_4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Criterion 3: runtime check enforces Python 3.12.4+ on Windows."""
    monkeypatch.setattr(collector.sys, "platform", "win32")
    monkeypatch.setattr(collector.sys, "version_info", (3, 12, 3, "final", 0))
    with pytest.raises(RuntimeError, match="3.12.4"):
        collector.check_platform_requirements()

    run = tmp_path / "source" / "win-run"
    run.mkdir(parents=True)
    with pytest.raises(SystemExit) as exc:
        collector.main(["--run-dir", str(run), "--output", str(tmp_path / "out")])
    assert exc.value.code == 1
    assert "3.12.4" in capsys.readouterr().err

    # 3.12.4+ is accepted on Windows
    monkeypatch.setattr(collector.sys, "version_info", (3, 12, 4, "final", 0))
    collector.check_platform_requirements()

    # 3.12.0 is accepted on POSIX
    monkeypatch.setattr(collector.sys, "platform", "linux")
    monkeypatch.setattr(collector.sys, "version_info", (3, 12, 0, "final", 0))
    collector.check_platform_requirements()


def test_published_archive_has_private_permissions(tmp_path: Path) -> None:
    """Criterion 3: verify 0o700 mode on POSIX and protected private DACL on native Windows."""
    run = tmp_path / "source" / "perm-run"
    state = state_for(run)
    with closing(sqlite3.connect(state / "hub.db")) as db:
        create_records(db, ("run1", "done"))
    write(state / "runs/run1/closeout/index.json", "{}")
    record(state / "sessions/bob.jsonl", agent="bob", run_id="run1")
    output = tmp_path / "private-out"

    assert collector.main(["--run-dir", str(run), "--output", str(output)]) == 0
    archive = output / run.name
    assert archive.is_dir()

    if sys.platform == "win32":
        allowed_trustees = {"SY", "BA", "OW"}
        root_sddl = _windows_dacl_sddl(archive)
        assert root_sddl.startswith("D:P"), f"Expected protected DACL on archive root: {root_sddl}"
        assert _sddl_trustees(root_sddl) <= allowed_trustees, (
            f"Unexpected trustees on archive root: {root_sddl}"
        )
        for child in (
            archive / "state" / "hub.db",
            archive / "inventory.json",
            archive / "state" / "runs" / "run1" / "closeout" / "index.json",
            archive / "state" / "sessions" / "bob.jsonl",
        ):
            child_sddl = _windows_dacl_sddl(child)
            assert _sddl_trustees(child_sddl) <= allowed_trustees, (
                f"Unexpected trustees on {child.name}: {child_sddl}"
            )
    else:
        assert stat.S_IMODE(output.stat().st_mode) == 0o700
        assert stat.S_IMODE(archive.stat().st_mode) == 0o700


def test_statement_hash_mismatch_and_linked_sqlite_sidecar_are_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """r1-2: tampered statement digest and linked SQLite sidecars fail without publishing."""
    # 1. Statement SHA-256 mismatch
    bad_stmt_run = tmp_path / "source" / "bad-stmt"
    bad_state = state_for(bad_stmt_run)
    with closing(sqlite3.connect(bad_state / "hub.db")) as db:
        db.executescript(
            "CREATE TABLE workflow (run_id TEXT, status TEXT, statement_sha256 TEXT, created TEXT);"
            "CREATE TABLE statement (sha256 TEXT, bytes BLOB);"
        )
        wrong_digest = "0" * 64
        db.execute(
            "INSERT INTO workflow VALUES (?, ?, ?, ?)",
            ("run1", "done", wrong_digest, "run1"),
        )
        db.execute("INSERT INTO statement VALUES (?, ?)", (wrong_digest, b"tampered statement\n"))
        db.commit()

    out_stmt = tmp_path / "out-stmt"
    assert collector.main(["--run-dir", str(bad_stmt_run), "--output", str(out_stmt)]) == 1
    assert "hash disagrees" in capsys.readouterr().err
    assert not (out_stmt / bad_stmt_run.name).exists()
    assert not list(out_stmt.glob(".archive-*"))

    # 2. Linked SQLite sidecar (-wal symlink on POSIX / junction on Windows)
    linked_run = tmp_path / "source" / "linked-wal"
    linked_state = state_for(linked_run)
    with closing(sqlite3.connect(linked_state / "hub.db")) as db:
        create_records(db, ("run1", "done"))
    outside_target = tmp_path / "outside-wal"
    wal_sidecar = linked_state / "hub.db-wal"
    if sys.platform == "win32":
        import _winapi

        outside_target.mkdir()
        _winapi.CreateJunction(str(outside_target), str(wal_sidecar))
    else:
        outside_target.write_text("external", encoding="utf-8")
        wal_sidecar.symlink_to(outside_target)

    out_wal = tmp_path / "out-wal"
    assert collector.main(["--run-dir", str(linked_run), "--output", str(out_wal)]) == 1
    assert "Linked SQLite sidecar" in capsys.readouterr().err
    assert not (out_wal / linked_run.name).exists()
    assert not list(out_wal.glob(".archive-*"))


def test_unsupported_harness_records_explicit_reason(tmp_path: Path) -> None:
    """r1-4: harnesses without a local transcript collector (e.g. devin) get an explicit reason."""
    run = tmp_path / "source" / "devin-run"
    state = state_for(run)
    with closing(sqlite3.connect(state / "hub.db")) as db:
        create_records(db, ("run1", "done"))
    record(
        state / "sessions/bob.jsonl",
        agent="bob",
        run_id="run1",
        harness="devin",
        conversation_id="devin-conv-1",
    )
    destination = tmp_path / "archive"
    assert collector.main(["--run-dir", str(run), "--output", str(destination)]) == 0
    inventory = json.loads((destination / run.name / "inventory.json").read_text(encoding="utf-8"))
    [transcript] = inventory["transcripts"]
    assert transcript["harness"] == "devin"
    assert transcript["status"] == "missing"
    assert "Unsupported harness" in transcript["reason"]
    assert any(
        gap["artifact"] == "transcript"
        and gap.get("harness") == "devin"
        and "Unsupported harness" in gap["reason"]
        for gap in inventory["gaps"]
    )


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
    exported = json.loads(entry.read_text(encoding="utf-8"))
    assert exported["session"] == {"id": "ses_one"}
    assert [row["data"] for row in exported["messages"]] == ["selected"]
    assert [row["data"] for row in exported["parts"]] == ["selected part"]
    assert not list(archive.rglob("*other-id.jsonl"))
    assert len(list(archive.rglob("*exact-codex-id.jsonl"))) == 1
    inventory = json.loads((archive / "inventory.json").read_text(encoding="utf-8"))
    assert (
        next(row for row in inventory["transcripts"] if row["conversation_id"] == "ses_missing")[
            "status"
        ]
        == "missing"
    )
