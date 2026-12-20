"""Operator closeout views on pytest-owned isolated hubs (#356)."""

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
from agent_hub import create_app
from agent_hub.closeout_export import HEADER, fenced, literal
from agent_hub.database import database
from agent_hub.store import HubStore
from agent_hub_common import HubSettings, TaskState, WorkflowStatus
from agent_hub_common.token import load_or_create_token
from delivery_support import finish_run
from fastapi import FastAPI
from timing import FrozenClock


def report(summary: str = "Completed work.") -> dict[str, Any]:
    return {"summary": summary, "outstanding_items": [], "lessons": [], "claims": []}


def prepare(store: HubStore) -> str:
    for name in ("bob", "charlie"):
        store.register_worker(name, worker_instance_id=name + "-instance")
        task = store.assign_task(name, "implementer", "Work", "Work")
        store.submit_result(task.id, name, TaskState.COMPLETED, "Done")
    run_id = str(store.get_state()["workflow"]["run_id"])
    store.request_closeout_reports(run_id, "alice", "alice-session", 100)
    return run_id


def submit(store: HubStore, run_id: str, author: str, body: dict[str, Any]) -> None:
    agent = store.agent_by_name(author)
    assert agent is not None or author == "alice"
    session = "alice-session" if agent is None else agent.worker_instance_id
    store.submit_closeout_report(
        run_id, author, session, "orchestrator" if author == "alice" else "worker", body
    )


def done(store: HubStore) -> None:
    finish_run(store, "Done", actor="alice", session="alice-session")


def export_dir(store: HubStore, run_id: str) -> Path:
    return store._state_dir() / "runs" / run_id / "closeout"


@pytest.mark.parametrize("crash", [False, True])
async def test_export_status_restart_and_stopped_files(
    app: FastAPI,
    hub_store: HubStore,
    settings: HubSettings,
    frozen_clock: FrozenClock,
    crash: bool,
) -> None:
    async with app.router.lifespan_context(app):
        assert hub_store.status_summary()["closeout"]["state"] == "not_requested"
        run_id = prepare(hub_store)
        submit(hub_store, run_id, "bob", report("Built."))
        if crash:
            frozen_clock.advance(settings.lost_after_s + 101)
            bob = hub_store.agent_by_name("bob")
            assert bob is not None
            hub_store.heartbeat("bob", bob.worker_instance_id, None)
            hub_store.sweep(settings.lost_after_s)
        else:
            submit(hub_store, run_id, "charlie", report("Reviewed."))
        submit(hub_store, run_id, "alice", report("Orchestrated."))
        status = hub_store.status_summary()["closeout"]
        assert status["state"] == "collecting"
        assert status["submitted_count"] == (2 if crash else 3)
        assert status["expected_count"] == 3
        assert status["missing"] == (
            [{"author": "charlie", "reason": "worker_lost"}] if crash else []
        )
        assert {r["timing"] for r in status["submitted"]} == {
            "after_closeout",
            "collected_before_closeout",
        }
        assert "Built." not in json.dumps(status)
        stored = hub_store.get_closeout_reports(run_id)
        done(hub_store)
        final_status = hub_store.status_summary()["closeout"]
        assert final_status["state"] == "finalized"
        directory = export_dir(hub_store, run_id)
        index = json.loads((directory / "index.json").read_text())
        assert len(index["authors"]) == 3
        assert len(list(directory.glob("*.md"))) == len(stored["reports"])
        for saved in stored["reports"]:
            entry = next(e for e in index["authors"] if e["author"] == saved["author"])
            assert entry["report_id"] == saved["report_id"]
            assert entry["submitted_at"] == saved["submitted_at"]
            assert entry["timing"] == saved["timing"]
            content = (directory / entry["filename"]).read_text()
            assert HEADER in content
            assert fenced(saved["report"]["summary"]) in content
        if crash:
            assert next(e for e in index["authors"] if e["author"] == "charlie") == {
                "author": "charlie",
                "author_kind": "worker",
                "status": "missing",
                "reason": "worker_lost",
            }
        if os.name == "posix":
            assert directory.stat().st_mode & 0o777 == 0o700
            assert all(p.stat().st_mode & 0o777 == 0o600 for p in directory.iterdir())
    # Files can be read after the owning hub stops, with no DB or HTTP access.
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in directory.iterdir()}
    restarted = create_app(settings)
    frozen_clock.install(restarted.state.store)
    async with restarted.router.lifespan_context(restarted):
        assert restarted.state.store.status_summary()["closeout"] == final_status
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in directory.iterdir()} == before


def test_status_is_pure_even_after_deadline(store: HubStore, frozen_clock: FrozenClock) -> None:
    prepare(store)
    frozen_clock.advance(101)
    with database(store.path) as connection:
        before = list(connection.iterdump())
    status = store.status_summary()["closeout"]
    assert status["missing"] == [
        {"author": "alice", "reason": "awaiting_orchestrator_report"},
        {"author": "bob", "reason": "deadline_expired"},
        {"author": "charlie", "reason": "deadline_expired"},
    ]
    with database(store.path) as connection:
        assert list(connection.iterdump()) == before


@pytest.mark.parametrize("ending", ["done", "abandoned"])
async def test_export_failure_does_not_block_terminal_state_and_startup_retries(
    app: FastAPI,
    hub_store: HubStore,
    settings: HubSettings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    ending: str,
) -> None:
    from agent_hub import closeout_export

    async with app.router.lifespan_context(app):
        run_id = prepare(hub_store)
        submit(hub_store, run_id, "bob", report())
        with monkeypatch.context() as patch:
            write = closeout_export.atomic_write

            def fail_index(path: Path, content: str) -> None:
                if path.name == "index.json":
                    raise PermissionError("test failure")
                write(path, content)

            patch.setattr(closeout_export, "atomic_write", fail_index)
            if ending == "abandoned":
                hub_store.abandon(run_id)
            else:
                done(hub_store)
        assert hub_store.get_state()["workflow"]["status"] == ending
        assert hub_store.status_summary()["closeout"]["export_error"] == "PermissionError"
        assert "Closeout export failed" in caplog.text
        assert not (export_dir(hub_store, run_id) / "index.json").exists()
        assert (export_dir(hub_store, run_id).parent / "report.md").is_file()
    restarted = create_app(settings)
    async with restarted.router.lifespan_context(restarted):
        assert restarted.state.store.status_summary()["closeout"]["export_error"] is None
    assert (export_dir(hub_store, run_id) / "index.json").is_file()


def test_untrusted_content_and_colliding_unsafe_author_names(store: HubStore) -> None:
    run_id = prepare(store)
    hostile = (
        "\x1b[31m\x00\x85\u202e\u2028\u2029\n# heading <script>alert(1)</script> "
        "[link](javascript:evil) https://evil.test\n```\n~~~~\n``````\n"
        "0123456789abcdef0123456789abcdef01234567"
    )
    body = report(hostile)
    source_url = "https://evil.test/issues/1#<script>"
    body["outstanding_items"] = [
        {"summary": hostile, "reason": hostile},
        {"summary": hostile, "url": source_url},
    ]
    body["lessons"] = [hostile]
    body["claims"] = [
        {"text": hostile, "verification": "verified", "evidence": hostile},
        {"text": hostile, "verification": "unverified"},
    ]
    for name in ("bob", "charlie", "alice"):
        submit(store, run_id, name, body)
    # Normal API validates names; also cover legacy/corrupt imported author data.
    with database(store.path) as connection:
        connection.execute("PRAGMA defer_foreign_keys = ON")
        for old, new in (("bob", "../a/b\x1b\u202e"), ("charlie", "../a_b\x1b\u202e")):
            for table in ("closeout_expected", "agent_closeout_report"):
                connection.execute(f"UPDATE {table} SET author = ? WHERE author = ?", (new, old))
    done(store)
    directory = export_dir(store, run_id)
    index_text = (directory / "index.json").read_text()
    entries = json.loads(index_text)["authors"]
    assert len({e["filename"] for e in entries}) == 3
    content_checks = []
    for entry in entries:
        assert re.fullmatch(r"report-[0-9]+\.md", entry["filename"])
        content_checks.append(((directory / entry["filename"]).read_text(encoding="utf-8"), 1))
    run_report = (directory.parent / "report.md").read_text(encoding="utf-8")
    assert run_report == store.read_run_report(run_id)
    assert "No typed findings recorded." in run_report
    assert "Disposition ·" not in run_report
    assert "## Agent retrospectives\n" in run_report
    appendix = run_report.split("## Agent retrospectives\n", 1)[1]
    content_checks.append((appendix, 3))
    for content, expected_reports in content_checks:
        assert not any(c in content for c in ("\x1b", "\x00", "\x85", "\u202e", "\u2028", "\u2029"))
        assert "not certified by the hub" in content
        assert "Claim 1 (verified)" in content and "Claim 2 (unverified)" in content
        # Track CommonMark fences and compare the blocks with intended values.
        blocks: list[str] = []
        outside: list[str] = []
        current: list[str] | None = None
        fence_len = 0
        for line in content.splitlines():
            if current is None:
                if re.fullmatch(r"`{3,}", line):
                    fence_len = len(line)
                    current = []
                else:
                    outside.append(line)
            elif re.fullmatch(r"`+ *", line) and len(line.rstrip()) >= fence_len:
                blocks.append("\n".join(current))
                current = None
            else:
                current.append(line)
        assert current is None
        assert all(
            marker not in "\n".join(outside)
            for marker in ("# heading", "<script>", "https://evil.test", "~~~~")
        )
        assert blocks.count(literal(hostile)) == 8 * expected_reports
        assert blocks.count(source_url) == expected_reports
        assert any(
            "\n# heading" in block and "0123456789abcdef0123456789abcdef01234567" in block
            for block in blocks
        )
    assert "\x1b" not in json.dumps(store.status_summary()["closeout"], ensure_ascii=False)
    assert not (directory.parent / "a").exists()


@pytest.mark.parametrize("ending", ["all-three", "crashed-worker", "abandoned"])
def test_scripted_closeout_real_processes(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    ending: str,
) -> None:
    """Real HTTP workers, stdio MCP Alice and operator CLI, with offline exports."""
    import subprocess
    import sys
    from contextlib import ExitStack

    import httpx
    from conftest import TOKEN, reserve_port_block
    from timing import LIVENESS_S, wait_until_sync

    root = Path(__file__).resolve().parents[1]
    state = tmp_path / "state"
    state.mkdir()
    operator_file = tmp_path / "operator-token"
    load_or_create_token(None, operator_file, label="operator token")
    port = reserve_port_block()
    url = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "ROBOMATE_HUB_URL": url,
        "ROBOMATE_TOKEN": TOKEN,
        "PYTHONIOENCODING": "utf-8",
    }
    operator_env = env | {"ROBOMATE_OPERATOR_TOKEN_FILE": str(operator_file)}
    processes: list[subprocess.Popen[str]] = []
    with ExitStack() as stack:

        def launch(label: str, args: list[str], *, is_hub: bool = False) -> subprocess.Popen[str]:
            log = stack.enter_context((tmp_path / f"{label}.log").open("w", encoding="utf-8"))
            process = subprocess.Popen(
                args,
                env=operator_env if is_hub else env,
                cwd=tmp_path,
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
            )
            processes.append(process)
            return process

        def stop(process: subprocess.Popen[str]) -> None:
            if process.poll() is None:
                if os.name == "nt":
                    # Terminate the interpreter child as well as the Windows venv shim.
                    subprocess.run(
                        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                        capture_output=True,
                        check=False,
                        timeout=LIVENESS_S,
                    )
                else:
                    process.kill()
            process.wait(timeout=LIVENESS_S)

        def cli(*args: str) -> str:
            result = subprocess.run(
                [sys.executable, "-m", "robomate.cli", *args],
                env=operator_env,
                cwd=tmp_path,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=LIVENESS_S,
            )
            assert result.returncode == 0, result.stderr
            return result.stdout

        def status() -> dict[str, Any]:
            parsed: dict[str, Any] = json.loads(cli("status", "--json"))
            return parsed

        http = stack.enter_context(httpx.Client(base_url=url, timeout=LIVENESS_S))

        def ready() -> bool:
            try:
                return http.get("/healthz").status_code == 200
            except httpx.TransportError:
                return False

        def start_hub(label: str) -> subprocess.Popen[str]:
            process = launch(
                label,
                [
                    sys.executable,
                    str(root / "tests/fixtures/closeout_hub.py"),
                    str(state),
                    str(port),
                    frozen_clock().isoformat(),
                ],
                is_hub=True,
            )

            def serving() -> bool:
                assert process.poll() is None, (tmp_path / f"{label}.log").read_text(
                    encoding="utf-8"
                )
                return ready()

            wait_until_sync(serving, f"{label} serves healthz")
            return process

        def worker(name: str) -> subprocess.Popen[str]:
            return launch(
                name,
                [
                    sys.executable,
                    str(root / "dev/fakes/mock-worker.py"),
                    "--hub-url",
                    url,
                    "--token",
                    TOKEN,
                    "--agent",
                    name,
                    "--runtime",
                    "codex",
                    "--timeout",
                    str(LIVENESS_S),
                ],
            )

        try:
            hub = start_hub("hub")
            alice = launch(
                "alice",
                [
                    sys.executable,
                    str(root / "dev/fakes/mock-alice.py"),
                    "--mcp",
                    "--closeout",
                    "--timeout",
                    str(LIVENESS_S),
                    "--agent",
                    "bob",
                    "--harness",
                    "codex",
                ],
            )
            started = wait_until_sync(lambda: status()["workflow"], "Alice starts workflow")
            run_id = started["run_id"]
            charlie = worker("charlie")
            wait_until_sync(
                lambda: any(a["name"] == "charlie" for a in status()["agents"]),
                "second worker joined the run",
            )
            if ending != "all-three":
                stop(charlie)
            bob = worker("bob")
            directory = state / "runs" / run_id
            missing = {}
            if ending != "all-three":
                before = wait_until_sync(
                    lambda: s if (s := status())["closeout"]["submitted_count"] == 1 else None,
                    "Bob's report arrives while Charlie is silent",
                )
                assert before is not None
                assert before["closeout"]["state"] == "collecting"
                assert before["closeout"]["expected_count"] == 3
                assert "awaiting_report" in cli("report", run_id)
                assert not (directory / "report.md").exists()
                if ending == "abandoned":
                    assert run_id in cli("abandon", "--reason", "Stop the scripted run")
                    missing = {"charlie": "run_finalized", "alice": "run_finalized"}
                else:
                    # Record the loss without expiring the 100-second collection window.
                    frozen_clock.advance(61)
                    assert http.post("/test/advance", json={"seconds": 61}).is_success
                    missing = {"charlie": "worker_lost"}
            for name, process in (("alice", alice), ("bob", bob), ("charlie", charlie)):
                if name == "charlie" and name in missing:
                    continue
                process.wait(timeout=LIVENESS_S)
                log = (tmp_path / f"{name}.log").read_text(encoding="utf-8")
                assert process.returncode == 0, log
                if name != "alice":
                    assert "received release" in log
            if ending != "abandoned":
                assert http.post("/test/finish").json() == {"finished": True}
            after = status()
            count = 3 - len(missing)
            assert after["workflow"]["status"] == ("abandoned" if ending == "abandoned" else "done")
            assert after["run"]["retrospective_submitted_count"] == count
            assert after["run"]["retrospective_expected_count"] == 3
            assert f"{count}/3 submitted" in cli("status", "--brief")
            closeout = after["closeout"]
            assert closeout["state"] == "finalized"
            assert closeout["submitted_count"] == count
            assert closeout["expected_count"] == 3
            assert {m["author"]: m["reason"] for m in closeout["missing"]} == missing

            online = cli("report", run_id)
            assert f"Reports collected · {count}" in online
            assert "Reports expected · 3" in online
            stop(hub)
            assert (directory / "report.md").read_text(encoding="utf-8") == online
            export = directory / "closeout"
            entries = json.loads((export / "index.json").read_text(encoding="utf-8"))["authors"]
            assert {e["author"] for e in entries} == {"bob", "charlie", "alice"}
            for entry in entries:
                author = entry["author"]
                assert fenced(author) in online
                if author in missing:
                    assert entry["status"] == "missing"
                    assert entry["reason"] == missing[author]
                    assert fenced(entry["reason"]) in online
                else:
                    assert entry["status"] == "submitted"
                    content = (export / entry["filename"]).read_text(encoding="utf-8")
                    assert re.sub(r"^## ", "#### ", content.rstrip(), flags=re.MULTILINE) in online
                    assert fenced(entry["timing"]) in content
            start_hub("restarted")
            assert status()["closeout"] == closeout
            assert cli("report", run_id) == online
        finally:
            for process in reversed(processes):
                stop(process)


def test_atomic_replacement_failure_preserves_existing_export(
    store: HubStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = prepare(store)
    submit(store, run_id, "bob", report())
    done(store)
    directory = export_dir(store, run_id)
    original = {p.name: p.read_bytes() for p in directory.iterdir()}
    # Simulate a crash after writing the index but before recording completion.
    with database(store.path) as connection:
        connection.execute("UPDATE workflow SET exported_at = NULL WHERE run_id = ?", (run_id,))

    def fail_replace(*args: Any) -> None:
        raise PermissionError("test replacement failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        store.retry_closeout_exports()
    assert store.status_summary()["closeout"]["export_error"] == "PermissionError"
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == original
    store.retry_closeout_exports()
    assert store.status_summary()["closeout"]["export_error"] is None
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == original


async def test_failed_export_stays_visible_after_queued_run_activation(
    app: FastAPI,
    hub_store: HubStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_hub import closeout_export

    async with app.router.lifespan_context(app):
        failed_run = prepare(hub_store)
        submit(hub_store, failed_run, "bob", report())
        hub_store.start_workflow("Queued run")
        with monkeypatch.context() as patch:

            def fail(*args: Any) -> None:
                raise PermissionError("test export failure")

            patch.setattr(closeout_export, "atomic_write", fail)
            done(hub_store)
        status = hub_store.status_summary()
        assert status["run_id"] != failed_run
        assert status["workflow"]["status"] == "active"
        assert status["closeout"]["export_error"] is None
        assert status["closeout_export_errors"] == [
            {"run_id": failed_run, "error": "PermissionError"}
        ]
        with database(hub_store.path) as connection:
            before = list(connection.iterdump())
        assert (
            hub_store.status_summary()["closeout_export_errors"] == status["closeout_export_errors"]
        )
        with database(hub_store.path) as connection:
            assert list(connection.iterdump()) == before
        hub_store.retry_closeout_exports()
        assert hub_store.status_summary()["closeout_export_errors"] == []
        assert (export_dir(hub_store, failed_run) / "index.json").is_file()


@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("read_before_done", [False, True])
def test_predeadline_loss_status_read_and_early_done_export(
    store: HubStore, frozen_clock: FrozenClock, paused: bool, read_before_done: bool
) -> None:
    """Known loss ends waiting even while expiry is paused; status never writes."""
    run_id = prepare(store)
    submit(store, run_id, "bob", report())
    submit(store, run_id, "alice", report())
    if paused:
        store.set_workflow_status(WorkflowStatus.PAUSED, "Pause", actor="alice", session=None)
    frozen_clock.advance(2)
    store.heartbeat("bob", "bob-instance", None)
    store.sweep(1)
    expected = [{"author": "charlie", "reason": "worker_lost"}]
    with database(store.path) as connection:
        assert (
            connection.execute(
                "SELECT missing_reason FROM closeout_expected WHERE author = 'charlie'"
            ).fetchone()[0]
            == "worker_lost"
        )
        # A persisted collection from before #424 may not have stored the loss.
        # Both the pure projection and read/finalize must still agree.
        connection.execute(
            "UPDATE closeout_expected SET missing_reason = NULL WHERE author = 'charlie'"
        )
        before = list(connection.iterdump())
    assert store.status_summary()["closeout"]["missing"] == expected
    with database(store.path) as connection:
        assert list(connection.iterdump()) == before
    if read_before_done:
        assert store.get_closeout_reports(run_id)["missing"] == expected
    done(store)
    assert store.get_closeout_reports(run_id)["missing"] == expected
    assert store.status_summary()["closeout"]["missing"] == expected
    entries = json.loads((export_dir(store, run_id) / "index.json").read_text())["authors"]
    assert next(e for e in entries if e["author"] == "charlie")["reason"] == "worker_lost"
    store.register_worker("charlie", worker_instance_id="charlie-returned")
    assert store.get_closeout_reports(run_id)["missing"] == expected


@pytest.mark.parametrize("remove_directory", [False, True])
async def test_completed_export_deletion_is_final(
    app: FastAPI, hub_store: HubStore, settings: HubSettings, remove_directory: bool
) -> None:
    import shutil

    async with app.router.lifespan_context(app):
        run_id = prepare(hub_store)
        submit(hub_store, run_id, "bob", report())
        done(hub_store)
        directory = export_dir(hub_store, run_id)
        if remove_directory:
            shutil.rmtree(directory.parent)
        else:
            for path in directory.iterdir():
                path.unlink()
    restarted = create_app(settings)
    async with restarted.router.lifespan_context(restarted):
        assert restarted.state.store.get_closeout_reports(run_id)["reports"]
    assert not directory.exists() if remove_directory else not list(directory.iterdir())


async def test_failure_still_reported_after_restart(
    app: FastAPI, hub_store: HubStore, settings: HubSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_hub import closeout_export

    def fail(*args: Any) -> None:
        raise PermissionError("test failure")

    with monkeypatch.context() as patch:
        patch.setattr(closeout_export, "atomic_write", fail)
        async with app.router.lifespan_context(app):
            run_id = prepare(hub_store)
            submit(hub_store, run_id, "bob", report())
            done(hub_store)
            assert hub_store.status_summary()["closeout"]["export_error"] == "PermissionError"
        restarted = create_app(settings)
        async with restarted.router.lifespan_context(restarted):
            assert (
                restarted.state.store.status_summary()["closeout"]["export_error"]
                == "PermissionError"
            )
            assert restarted.state.store.status_summary()["closeout_export_errors"] == [
                {"run_id": run_id, "error": "PermissionError"}
            ]
    restarted = create_app(settings)
    async with restarted.router.lifespan_context(restarted):
        assert restarted.state.store.status_summary()["closeout_export_errors"] == []
    assert (export_dir(hub_store, run_id) / "index.json").is_file()


def test_done_without_collection_marks_completion(store: HubStore) -> None:
    run_id = str(store.get_state()["workflow"]["run_id"])
    done(store)
    with database(store.path) as connection:
        assert (
            connection.execute(
                "SELECT exported_at FROM workflow WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            is not None
        )
    assert not export_dir(store, run_id).exists()


def test_closeout_export_uses_agent_dir_mode_and_preserves_windows_acls(
    store: HubStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1064: exported run and closeout directories use agent_dir_mode()."""

    import sys

    from agent_hub import closeout_export
    from windows_acl import assert_windows_dacl_inherits

    calls: list[tuple[Path, int]] = []
    original_mkdir = Path.mkdir

    def record_mkdir(
        path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False
    ) -> None:
        calls.append((path, mode))
        original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    probe_dir = tmp_path / "probe-closeout"
    with monkeypatch.context() as patch:
        patch.setattr(closeout_export, "agent_dir_mode", lambda: 0o755)
        patch.setattr(Path, "mkdir", record_mkdir)
        closeout_export._private_directory(probe_dir)
    assert calls == [(probe_dir, 0o755)]

    run_id = prepare(store)
    submit(store, run_id, "bob", report())
    done(store)
    run_dir = store._state_dir() / "runs" / run_id
    closeout_dir = run_dir / "closeout"
    report_files = list(closeout_dir.glob("report-*.md"))
    assert len(report_files) == 1
    if sys.platform == "win32":
        for path in (
            run_dir,
            run_dir / "manifest.json",
            run_dir / "report.md",
            closeout_dir,
            closeout_dir / "index.json",
            *report_files,
        ):
            assert_windows_dacl_inherits(path)
    else:
        assert run_dir.stat().st_mode & 0o777 == 0o700
        assert closeout_dir.stat().st_mode & 0o777 == 0o700
        assert (run_dir / "report.md").stat().st_mode & 0o777 == 0o600
        assert (closeout_dir / "index.json").stat().st_mode & 0o777 == 0o600
        assert all(p.stat().st_mode & 0o777 == 0o600 for p in report_files)
