#!/usr/bin/env python3
"""Collect completed start-run.py evidence into private archive directories (#1066)."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Any

INVENTORY_SCHEMA_VERSION = 1
MIN_WINDOWS_PYTHON = (3, 12, 4)
TERMINAL = frozenset({"done", "abandoned"})
FILE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
RUN_AGENTS = ("alice", "bob", "charlie")
WORKTREE_ROOT_RECORD = "robomate-root.json"


def check_platform_requirements() -> None:
    """Require Python 3.12.4+ on native Windows so mkdir(mode=0o700) sets a private DACL."""
    if sys.platform == "win32" and sys.version_info < MIN_WINDOWS_PYTHON:
        version = ".".join(str(part) for part in sys.version_info[:3])
        raise RuntimeError(
            "archive-run.py requires Python 3.12.4 or newer on Windows so "
            f"mkdir(mode=0o700) sets a private directory ACL (running Python {version})"
        )


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def json_object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return value


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=True, indent=2, default=encode_bytes)
        stream.write("\n")


def encode_bytes(value: bytes) -> dict[str, str]:
    return {"base64": base64.b64encode(value).decode("ascii")}


def plain(path: Path, root: Path) -> bool:
    """Reject symlinks and junctions anywhere below a selected root."""
    return all(
        not part.is_symlink() and not part.is_junction()
        for part in (path, *path.parents)
        if part == root or part.is_relative_to(root)
    )


def copy_file(source: Path, target: Path, root: Path) -> bool:
    if not plain(source, root) or not source.is_file():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    return True


def copy_tree(source: Path, target: Path, root: Path) -> list[Path]:
    if not plain(source, root) or not source.is_dir():
        return []
    copied: list[Path] = []
    for folder, dirs, files in source.walk(on_error=fail_walk):
        dirs[:] = sorted(name for name in dirs if plain(folder / name, root))
        for name in sorted(files):
            path = folder / name
            dest = target / path.relative_to(source)
            if copy_file(path, dest, root):
                copied.append(dest)
    return copied


def fail_walk(error: OSError) -> None:
    raise error


def database_signature(path: Path) -> tuple[tuple[int, int, int] | None, ...]:
    result: list[tuple[int, int, int] | None] = []
    for file in (path, Path(f"{path}-wal"), Path(f"{path}-journal")):
        try:
            info = file.stat()
        except FileNotFoundError:
            result.append(None)
        else:
            result.append((info.st_ino, info.st_size, info.st_mtime_ns))
    return tuple(result)


@contextmanager
def read_database(path: Path) -> Iterator[sqlite3.Connection]:
    """Read a SQLite snapshot, even on a read-only mount without WAL sidecars."""
    if not path.is_file():
        raise FileNotFoundError(path)
    if any(
        not plain(Path(f"{path}{suffix}"), path.parent) for suffix in ("-wal", "-shm", "-journal")
    ):
        raise ValueError(f"Linked SQLite sidecar beside {path}")
    uri = path.as_uri() + "?mode=ro"
    signature = None
    try:
        db = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            db.execute("PRAGMA schema_version").fetchone()
        except sqlite3.Error:
            db.close()
            raise
    except sqlite3.OperationalError:
        # SQLite can need to create sidecars even for a read-only connection.
        # Immutable mode ignores WAL, so use it only without journal data and
        # reject the output if the files changed while we were reading them.
        signature = database_signature(path)
        if any(entry and entry[1] for entry in signature[1:]):
            raise
        db = sqlite3.connect(uri + "&immutable=1", uri=True, timeout=5)
    with closing(db):
        yield db
        if signature is not None and database_signature(path) != signature:
            raise ValueError(f"Database changed during read on a read-only mount: {path}")


def backup_database(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = monotonic() + 30

    def check_time(status: int, remaining: int, total: int) -> None:
        if remaining and monotonic() >= deadline:
            raise TimeoutError(f"Timed out backing up {source}")

    with read_database(source) as reader, closing(sqlite3.connect(target)) as writer:
        reader.backup(writer, pages=256, progress=check_time)
        if writer.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError(f"SQLite quick_check failed for {source}")
        # Make the backup a standalone file so opening it needs no source WAL.
        writer.execute("PRAGMA journal_mode=DELETE").fetchone()


def open_code_session(source: Path, session_id: str) -> dict[str, Any] | None:
    """Read just the chosen conversation, including any referenced attachments."""
    with read_database(source) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        for schema in ("v2", "v1"):
            table, messages, parts, message_order, part_order = {
                "v2": ("session_v2", "session_message", "session_part", "seq, id", "ordinal"),
                "v1": ("session", "message", "part", "time_created, id", "time_created, id"),
            }[schema]
            if {table, messages, parts} - tables:
                continue
            session = db.execute(f"SELECT * FROM {table} WHERE id = ?", (session_id,)).fetchone()
            if session is None:
                continue
            result: dict[str, Any] = {"schema": schema, "session": dict(session)}
            result["session"].pop("share_url", None)
            result["messages"] = [
                dict(row)
                for row in db.execute(
                    f"SELECT * FROM {messages} WHERE session_id = ? ORDER BY {message_order}",
                    (session_id,),
                )
            ]
            result["parts"] = [
                dict(row)
                for row in db.execute(
                    f"SELECT * FROM {parts} WHERE session_id = ? ORDER BY message_id, {part_order}",
                    (session_id,),
                )
            ]
            if schema == "v2" and {"blob", "blob_ref"} <= tables:
                result["attachments"] = [
                    dict(row)
                    for row in db.execute(
                        "SELECT r.message_id, r.seq, b.* FROM blob_ref r "
                        "JOIN blob b ON b.hash = r.hash WHERE r.session_id = ? ORDER BY r.seq",
                        (session_id,),
                    )
                ]
            return result
    return None


def native_transcript(
    harness: str, session_id: str, target: Path, profiles: dict[str, Path]
) -> bool:
    profile = profiles.get(harness)
    if profile is None:
        return False
    if harness == "opencode":
        if not profile.is_file():
            return False
        result = open_code_session(profile, session_id)
        if result is None:
            return False
        write_json(target / "session.json", result)
        return True
    if harness == "antigravity":
        db = profile / "conversations" / f"{session_id}.db"
        if not plain(db, profile) or not db.is_file():
            return False
        backup_database(db, target / "conversation.db")
        copy_tree(profile / "brain" / session_id, target / "brain", profile)
        return True
    found = False
    if harness == "claude-code":
        files: Iterator[Path] = (profile / "projects").glob(f"*/{session_id}.jsonl")
    else:
        pattern = f"rollout-*-{session_id}.jsonl"
        files = (
            file
            for folder in ("sessions", "archived_sessions")
            for file in (profile / folder).rglob(pattern)
        )
    for file in sorted(files):
        relative = file.relative_to(profile)
        if copy_file(file, target / relative, profile):
            found = True
            if harness == "claude-code":
                copy_tree(file.with_suffix(""), (target / relative).with_suffix(""), profile)
    return found


def conversation_ref(row: dict[str, Any]) -> tuple[str, str] | None:
    harness, identifier = row.get("harness"), row.get("conversation_id")
    if (
        isinstance(harness, str)
        and FILE_ID.fullmatch(harness)
        and isinstance(identifier, str)
        and FILE_ID.fullmatch(identifier)
    ):
        return harness, identifier
    return None


def record_gap(
    gaps: list[dict[str, Any]],
    notes: list[str],
    *,
    artifact: str,
    scope: str,
    status: str,
    reason: str,
    **extra: Any,
) -> None:
    entry: dict[str, Any] = {
        "artifact": artifact,
        "scope": scope,
        "status": status,
        "reason": reason,
        **extra,
    }
    gaps.append(entry)
    notes.append(f"{scope}: {artifact} ({status}): {reason}")


def launcher_conversations(
    sessions: Path,
    run_ids: set[str],
    gaps: list[dict[str, Any]],
    notes: list[str],
) -> dict[tuple[str, str], set[str]]:
    refs: dict[tuple[str, str], set[str]] = defaultdict(set)
    for agent in RUN_AGENTS:
        log = sessions / f"{agent}.jsonl"
        recorded: set[str] = set()
        if log.is_file():
            for number, line in enumerate(log.read_text(encoding="utf-8").splitlines(), 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError as error:
                    record_gap(
                        gaps,
                        notes,
                        artifact="session_record",
                        scope="hub",
                        status="failed",
                        reason=f"Malformed launcher row in {log.name}:{number}: {error}",
                        name=f"{log.name}:{number}",
                    )
                    continue
                if not isinstance(row, dict) or row.get("agent") != agent:
                    continue
                run_id = row.get("run_id")
                if run_id is None and len(run_ids) == 1:
                    (run_id,) = run_ids
                if not isinstance(run_id, str) or run_id not in run_ids:
                    continue
                if ref := conversation_ref(row):
                    refs[ref].add(f"{run_id}/{agent}")
                    recorded.add(run_id)
        for run_id in sorted(run_ids - recorded):
            record_gap(
                gaps,
                notes,
                artifact="conversation_id",
                scope=f"{run_id}/{agent}",
                status="missing",
                reason=f"No conversation ID recorded for {run_id}/{agent}",
            )
    return refs


def collect_transcripts(
    archive: Path,
    refs: dict[tuple[str, str], set[str]],
    profiles: dict[str, Path],
    gaps: list[dict[str, Any]],
    notes: list[str],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for (harness, identifier), sources in sorted(refs.items()):
        relative = Path("transcripts") / harness / identifier
        target = archive / relative
        recorded_for = sorted(sources)
        entry: dict[str, Any] = {
            "harness": harness,
            "conversation_id": identifier,
            "recorded_for": recorded_for,
        }
        if harness not in profiles:
            reason = f"Unsupported harness for local transcript collection: {harness}"
            entry.update(status="missing", reason=reason)
            record_gap(
                gaps,
                notes,
                artifact="transcript",
                scope=", ".join(recorded_for),
                status="missing",
                reason=reason,
                harness=harness,
                conversation_id=identifier,
            )
            result.append(entry)
            continue
        try:
            found = native_transcript(harness, identifier, target, profiles)
        except (OSError, ValueError, sqlite3.Error) as error:
            if target.is_dir():
                shutil.rmtree(target)
            reason = str(error)
            entry.update(status="failed", reason=reason)
            record_gap(
                gaps,
                notes,
                artifact="transcript",
                scope=", ".join(recorded_for),
                status="failed",
                reason=reason,
                harness=harness,
                conversation_id=identifier,
            )
        else:
            if found:
                entry.update(status="collected", path=relative.as_posix())
            else:
                reason = "No matching transcript in the local store"
                entry.update(status="missing", reason=reason)
                record_gap(
                    gaps,
                    notes,
                    artifact="transcript",
                    scope=", ".join(recorded_for),
                    status="missing",
                    reason=reason,
                    harness=harness,
                    conversation_id=identifier,
                )
        result.append(entry)
    return result


def collect_run_files(source: Path, archive: Path) -> dict[str, Any]:
    hubs: list[tuple[Path, Path]] = []
    for marker in source.glob(f"*/{WORKTREE_ROOT_RECORD}"):
        if not plain(marker, source) or not marker.is_file():
            continue
        hubs.extend(
            (state, marker)
            for state in marker.parent.glob("*/state")
            if plain(state, source) and state.is_dir()
        )
    if len(hubs) != 1:
        raise ValueError(
            f"Expected one hub state directory in a marked worktree root, found {len(hubs)}"
        )
    ((state, root_record),) = hubs
    db = state / "hub.db"
    if not plain(db, source):
        raise ValueError("Hub database path contains a symlink or junction")

    archive_state = archive / "state"
    snapshot = archive_state / "hub.db"
    backup_database(db, snapshot)

    gaps: list[dict[str, Any]] = []
    notes: list[str] = []
    runs: list[dict[str, Any]] = []

    with closing(sqlite3.connect(snapshot)) as reader:
        tables = {
            row[0] for row in reader.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        rows = reader.execute(
            "SELECT run_id, status, statement_sha256 FROM workflow ORDER BY created, run_id"
        ).fetchall()
        if not rows or any(status not in TERMINAL for _, status, _ in rows):
            raise ValueError("Hub must contain only completed or abandoned workflows")
        for run_id, status, digest in rows:
            if not FILE_ID.fullmatch(run_id):
                raise ValueError(f"Invalid run ID in hub database: {run_id!r}")
            original = state / "runs" / run_id
            copied = archive_state / "runs" / run_id
            artifacts: dict[str, Any] = {}
            metadata: dict[str, Any] = {
                "run_id": run_id,
                "status": status,
                "artifacts": artifacts,
            }
            runs.append(metadata)

            # Statement from hub.db
            statement_row = (
                reader.execute("SELECT bytes FROM statement WHERE sha256 = ?", (digest,)).fetchone()
                if digest is not None and "statement" in tables
                else None
            )
            if statement_row is not None:
                if sha256(statement_row[0]).hexdigest() != digest:
                    raise ValueError(f"Stored statement hash disagrees for {run_id}")
                copied.mkdir(parents=True, exist_ok=True)
                stmt_path = copied / "statement.md"
                stmt_path.write_bytes(statement_row[0])
                artifacts["statement"] = {
                    "status": "collected",
                    "path": stmt_path.relative_to(archive).as_posix(),
                }
            else:
                reason = f"No stored statement for {run_id}"
                artifacts["statement"] = {"status": "missing", "reason": reason}
                record_gap(
                    gaps, notes, artifact="statement", scope=run_id, status="missing", reason=reason
                )

            # Manifest
            manifest_src = original / "manifest.json"
            manifest_dst = copied / "manifest.json"
            if copy_file(manifest_src, manifest_dst, source):
                try:
                    data = json_object(manifest_dst)
                except (OSError, ValueError) as error:
                    reason = f"Unreadable manifest for {run_id}: {error}"
                    artifacts["manifest"] = {
                        "status": "failed",
                        "path": manifest_dst.relative_to(archive).as_posix(),
                        "reason": reason,
                    }
                    record_gap(
                        gaps,
                        notes,
                        artifact="manifest",
                        scope=run_id,
                        status="failed",
                        reason=reason,
                    )
                else:
                    for key in ("pr_url", "approved_sha", "merged_sha", "git_revision"):
                        metadata[key] = data.get(key)
                    hub = data.get("hub")
                    if isinstance(hub, dict):
                        metadata.update(origin=hub.get("origin"), forge=hub.get("forge"))
                    artifacts["manifest"] = {
                        "status": "collected",
                        "path": manifest_dst.relative_to(archive).as_posix(),
                    }
            else:
                reason = f"Missing manifest for {run_id}"
                artifacts["manifest"] = {"status": "missing", "reason": reason}
                record_gap(
                    gaps, notes, artifact="manifest", scope=run_id, status="missing", reason=reason
                )

            # Final report
            report_dst = copied / "report.md"
            if copy_file(original / "report.md", report_dst, source):
                artifacts["final_report"] = {
                    "status": "collected",
                    "path": report_dst.relative_to(archive).as_posix(),
                }
            else:
                reason = f"Missing final report for {run_id}"
                artifacts["final_report"] = {"status": "missing", "reason": reason}
                record_gap(
                    gaps,
                    notes,
                    artifact="final_report",
                    scope=run_id,
                    status="missing",
                    reason=reason,
                )

            # Closeout directory
            closeout_files = copy_tree(original / "closeout", copied / "closeout", source)
            if closeout_files:
                artifacts["closeout"] = {
                    "status": "collected",
                    "path": (copied / "closeout").relative_to(archive).as_posix(),
                    "files": sorted(f.relative_to(archive).as_posix() for f in closeout_files),
                }
            else:
                reason = f"Missing closeout directory or files for {run_id}"
                artifacts["closeout"] = {"status": "missing", "reason": reason}
                record_gap(
                    gaps, notes, artifact="closeout", scope=run_id, status="missing", reason=reason
                )

            # Per-run post-run review artifacts
            pr_report_dst = copied / "post-run" / "report.md"
            if copy_file(original / "post-run" / "report.md", pr_report_dst, source):
                artifacts["post_run_report"] = {
                    "status": "collected",
                    "path": pr_report_dst.relative_to(archive).as_posix(),
                }
            else:
                reason = f"Missing per-run post-run report for {run_id}"
                artifacts["post_run_report"] = {"status": "missing", "reason": reason}
                record_gap(
                    gaps,
                    notes,
                    artifact="post_run_report",
                    scope=run_id,
                    status="missing",
                    reason=reason,
                )

            pr_record_dst = copied / "post-run" / "record.json"
            if copy_file(original / "post-run" / "record.json", pr_record_dst, source):
                artifacts["post_run_record"] = {
                    "status": "collected",
                    "path": pr_record_dst.relative_to(archive).as_posix(),
                }
            else:
                reason = f"Missing per-run post-run record for {run_id}"
                artifacts["post_run_record"] = {"status": "missing", "reason": reason}
                record_gap(
                    gaps,
                    notes,
                    artifact="post_run_record",
                    scope=run_id,
                    status="missing",
                    reason=reason,
                )

            pr_prompt_dst = copied / "post-run" / "prompt.md"
            if copy_file(original / "post-run" / "prompt.md", pr_prompt_dst, source):
                artifacts["post_run_prompt"] = {
                    "status": "collected",
                    "path": pr_prompt_dst.relative_to(archive).as_posix(),
                    "optional": True,
                }
            else:
                artifacts["post_run_prompt"] = {"status": "absent", "optional": True}

            # Optional Denise records (explicitly excludes denise/configs/ and denise/tmp/)
            denise_files: list[Path] = []
            denise_settings = copied / "denise" / "settings.json"
            if copy_file(original / "denise" / "settings.json", denise_settings, source):
                denise_files.append(denise_settings)
            for subdir in ("reports", "consultations"):
                denise_files.extend(
                    copy_tree(original / "denise" / subdir, copied / "denise" / subdir, source)
                )
            if denise_files:
                artifacts["denise"] = {
                    "status": "collected",
                    "path": (copied / "denise").relative_to(archive).as_posix(),
                    "files": sorted(f.relative_to(archive).as_posix() for f in denise_files),
                    "optional": True,
                }
            else:
                artifacts["denise"] = {"status": "absent", "optional": True}

    hub_files = [snapshot.relative_to(archive).as_posix()]
    for hub_file in ("hub.json", "config.toml"):
        dest = archive_state / hub_file
        if copy_file(state / hub_file, dest, source):
            hub_files.append(dest.relative_to(archive).as_posix())
    root_dest = archive / root_record.name
    if copy_file(root_record, root_dest, source):
        hub_files.append(root_dest.relative_to(archive).as_posix())

    launcher_logs: list[str] = []
    hub_logs: list[str] = []
    session_files: list[str] = []
    bridge_telemetry: list[str] = []

    for folder, pattern, destination, bucket in (
        (source / "logs", "*.log*", archive / "logs" / "launcher", launcher_logs),
        (state / "logs", "*.log*", archive_state / "logs", hub_logs),
        (state / "sessions", "*.jsonl", archive_state / "sessions", session_files),
        (state / "sessions", "*-resume.md", archive_state / "sessions", session_files),
    ):
        for file in sorted(folder.glob(pattern)):
            if file.name.endswith(".lock"):
                continue
            dest = destination / file.name
            if copy_file(file, dest, source):
                rel = dest.relative_to(archive).as_posix()
                bucket.append(rel)
                if folder == state / "sessions" and file.name.endswith("-bridge.jsonl"):
                    bridge_telemetry.append(rel)

    # Also preserve any legacy telemetry files beside state/ so hub-report.py --state-dir finds them
    for pattern in ("*-telemetry.jsonl", "*.telemetry.jsonl"):
        for file in sorted(state.parent.glob(pattern)):
            dest = archive / file.name
            if copy_file(file, dest, source):
                bridge_telemetry.append(dest.relative_to(archive).as_posix())

    for name in ("alice.log", "bob.log", "charlie.log", "hub.log"):
        if not (archive / "logs" / "launcher" / name).is_file():
            record_gap(
                gaps,
                notes,
                artifact="launcher_log",
                scope="hub",
                status="missing",
                reason=f"Missing launcher log {name}",
                name=name,
            )
    if not (archive_state / "logs" / "hub.log").is_file():
        record_gap(
            gaps,
            notes,
            artifact="hub_log",
            scope="hub",
            status="missing",
            reason="Missing hub service log",
            name="hub.log",
        )
    for agent in RUN_AGENTS:
        if not (archive_state / "sessions" / f"{agent}.jsonl").is_file():
            record_gap(
                gaps,
                notes,
                artifact="session_record",
                scope="hub",
                status="missing",
                reason=f"Missing launcher session record {agent}.jsonl",
                agent=agent,
            )
        has_bridge = (archive_state / "sessions" / f"{agent}-bridge.jsonl").is_file()
        has_legacy = (archive / f"{agent}-telemetry.jsonl").is_file() or (
            archive / f"{agent}.telemetry.jsonl"
        ).is_file()
        if not has_bridge and not has_legacy:
            record_gap(
                gaps,
                notes,
                artifact="bridge_telemetry",
                scope="hub",
                status="missing",
                reason=f"Missing bridge telemetry for {agent}",
                agent=agent,
            )

    return {
        "schema_version": INVENTORY_SCHEMA_VERSION,
        "source": str(source),
        "run_name": source.name,
        "hub_state_dir": "state",
        "collected_at": utc_now_iso(),
        "hub": {
            "database": snapshot.relative_to(archive).as_posix(),
            "files": sorted(hub_files),
            "launcher_logs": sorted(launcher_logs),
            "hub_logs": sorted(hub_logs),
            "sessions": sorted(session_files),
            "bridge_telemetry": sorted(set(bridge_telemetry)),
        },
        "runs": runs,
        "gaps": gaps,
        "notes": notes,
    }


def collect_central_reports(
    reports: Path,
    run_name: str,
    archive: Path,
    gaps: list[dict[str, Any]],
    notes: list[str],
) -> dict[str, Any]:
    local_hashes = {
        sha256(file.read_bytes()).digest()
        for file in archive.glob("state/runs/*/post-run/report.md")
    }
    collected: list[str] = []
    if reports.is_dir() and plain(reports, reports):
        for report in sorted(reports.glob("*/post-run-report.*.md")):
            if not plain(report, reports) or not report.is_file():
                continue
            label = report.name.removeprefix("post-run-report.").removesuffix(".md")
            # Some central exports prefix the run name to distinguish a second review.
            # Accept a prefixed name only with a byte-for-byte match to a local report.
            if label != run_name and (
                not label.endswith(f"-{run_name}")
                or sha256(report.read_bytes()).digest() not in local_hashes
            ):
                continue
            target = archive / "post-run-reports" / report.parent.name
            report_dst = target / report.name
            if copy_file(report, report_dst, reports):
                collected.append(report_dst.relative_to(archive).as_posix())
            record_name = f"prr-record.{label}.json"
            record_dst = target / record_name
            if copy_file(report.with_name(record_name), record_dst, reports):
                collected.append(record_dst.relative_to(archive).as_posix())
    if collected:
        return {"status": "collected", "files": sorted(collected)}
    reason = f"No matching central post-run reports found under {reports}"
    record_gap(
        gaps,
        notes,
        artifact="central_post_run_report",
        scope="post-run-reports",
        status="missing",
        reason=reason,
    )
    return {"status": "missing", "files": [], "reason": reason}


def archive_run(source: Path, output: Path, args: argparse.Namespace) -> tuple[Path, int]:
    check_platform_requirements()
    destination = output / source.name
    if output.is_relative_to(source):
        raise ValueError("Output directory must be outside the source run")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Archive already exists: {destination}")
    with tempfile.TemporaryDirectory(prefix=".archive-", dir=output) as staging:
        archive = Path(staging) / source.name
        archive.mkdir(mode=0o700)
        if sys.platform != "win32":
            archive.chmod(0o700)
        index = collect_run_files(source, archive)
        run_ids = {run["run_id"] for run in index["runs"]}
        runs_by_id = {run["run_id"]: run for run in index["runs"]}
        gaps: list[dict[str, Any]] = index["gaps"]
        notes: list[str] = index["notes"]
        refs = launcher_conversations(archive / "state" / "sessions", run_ids, gaps, notes)
        for record in sorted(archive.glob("state/runs/*/post-run/record.json")):
            run_id = record.parents[1].name
            try:
                ref = conversation_ref(json_object(record))
            except (OSError, ValueError) as error:
                reason = f"Unreadable post-run record for {run_id}: {error}"
                runs_by_id[run_id]["artifacts"]["post_run_record"] = {
                    "status": "failed",
                    "path": record.relative_to(archive).as_posix(),
                    "reason": reason,
                }
                record_gap(
                    gaps,
                    notes,
                    artifact="post_run_record",
                    scope=run_id,
                    status="failed",
                    reason=reason,
                )
                continue
            if ref:
                refs[ref].add(f"{run_id}/post-run")
            else:
                record_gap(
                    gaps,
                    notes,
                    artifact="post_run_conversation_id",
                    scope=f"{run_id}/post-run",
                    status="missing",
                    reason=f"No conversation ID recorded for {run_id}/post-run",
                )

        reports = args.post_run_reports or source.parent / "post-run-reports"
        index["post_run_reports"] = collect_central_reports(
            reports, source.name, archive, gaps, notes
        )
        if args.extras:
            copy_tree(args.extras / source.name, archive / "extras", args.extras)

        index["transcripts"] = collect_transcripts(archive, refs, args.profiles, gaps, notes)
        index["supplemental_files"] = sorted(
            file.relative_to(archive).as_posix()
            for file in (archive / "extras").rglob("*")
            if file.is_file()
        )
        index["partial"] = bool(gaps)
        write_json(archive / "inventory.json", index)
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"Archive already exists: {destination}")
        archive.rename(destination)
    return destination, len(gaps)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument("--run-dir", type=Path, help="one start-run.py directory")
    selector.add_argument("--runs-root", type=Path, help="parent of the run directories")
    parser.add_argument("--output", type=Path, required=True, help="parent for new archive folders")
    parser.add_argument(
        "--extras", type=Path, help="curated supplemental files in RUN_NAME folders"
    )
    parser.add_argument("--post-run-reports", type=Path, help="central post-run reports directory")
    home = Path.home()
    parser.add_argument(
        "--claude-home", type=Path, default=os.getenv("CLAUDE_CONFIG_DIR", home / ".claude")
    )
    parser.add_argument("--codex-home", type=Path, default=os.getenv("CODEX_HOME", home / ".codex"))
    parser.add_argument("--agy-store", type=Path, default=home / ".gemini" / "antigravity-cli")
    parser.add_argument(
        "--opencode-db",
        type=Path,
        default=Path(os.getenv("XDG_DATA_HOME", home / ".local" / "share"))
        / "opencode/opencode.db",
    )
    args = parser.parse_args(argv)
    for name, value in vars(args).items():
        if isinstance(value, Path):
            setattr(args, name, value.expanduser().resolve())
    args.profiles = {
        "claude-code": args.claude_home,
        "codex": args.codex_home,
        "opencode": args.opencode_db,
        "antigravity": args.agy_store,
    }
    try:
        check_platform_requirements()
        source_root: Path = args.run_dir or args.runs_root
        if not source_root.is_dir():
            raise NotADirectoryError(source_root)
        if args.output.is_relative_to(source_root):
            raise ValueError("Output directory must be outside the source")
        if args.extras and (not args.extras.is_dir() or args.output.is_relative_to(args.extras)):
            raise ValueError("Extras must be a directory outside the archive output layout")
        sources = (
            [source_root]
            if args.run_dir
            else sorted(
                path
                for path in source_root.iterdir()
                if path.name != "post-run-reports" and path.is_dir() and plain(path, source_root)
            )
        )
        if not sources:
            raise ValueError("No run directories found")
        args.output.mkdir(parents=True, mode=0o700, exist_ok=True)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"archive-run: {error}\n")
    failed = False
    for source in sources:
        try:
            destination, gap_count = archive_run(source, args.output, args)
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            print(f"archive-run: {source.name}: {error}", file=sys.stderr)
            failed = True
        else:
            print(f"{destination} ({gap_count} inventory gap(s))")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
