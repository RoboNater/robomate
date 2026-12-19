#!/usr/bin/env python3
"""Collect completed start-run.py evidence into private directories."""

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
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Any

TERMINAL = {"done", "abandoned"}
FILE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
RUN_AGENTS = ("alice", "bob", "charlie")
WORKTREE_ROOT_RECORD = "robomate-root.json"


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


def copy_tree(source: Path, target: Path, root: Path) -> None:
    if not plain(source, root) or not source.is_dir():
        return
    for folder, dirs, files in source.walk(on_error=fail_walk):
        dirs[:] = [name for name in dirs if plain(folder / name, root)]
        for name in files:
            path = folder / name
            copy_file(path, target / path.relative_to(source), root)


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
        files = (profile / "projects").glob(f"*/{session_id}.jsonl")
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


def launcher_conversations(
    sessions: Path, run_ids: set[str], notes: list[str]
) -> dict[tuple[str, str], set[str]]:
    refs: dict[tuple[str, str], set[str]] = defaultdict(set)
    for agent in RUN_AGENTS:
        log = sessions / f"{agent}.jsonl"
        recorded = set()
        if log.is_file():
            for number, line in enumerate(log.read_text(encoding="utf-8").splitlines(), 1):
                try:
                    row = json.loads(line)
                except ValueError:
                    notes.append(f"Malformed launcher row in {log.name}:{number}")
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
            notes.append(f"No conversation ID recorded for {run_id}/{agent}")
    return refs


def collect_transcripts(
    archive: Path,
    refs: dict[tuple[str, str], set[str]],
    profiles: dict[str, Path],
) -> list[dict[str, Any]]:
    result = []
    for (harness, identifier), sources in sorted(refs.items()):
        relative = Path("transcripts") / harness / identifier
        target = archive / relative
        entry: dict[str, Any] = {
            "harness": harness,
            "conversation_id": identifier,
            "recorded_for": sorted(sources),
        }
        try:
            found = native_transcript(harness, identifier, target, profiles)
        except (OSError, ValueError, sqlite3.Error) as error:
            if target.is_dir():
                shutil.rmtree(target)
            entry.update(status="missing", reason=str(error))
        else:
            if found:
                entry.update(status="collected", path=relative.as_posix())
            else:
                entry.update(status="missing", reason="No matching transcript in the local store")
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
    snapshot = archive / "hub" / "hub.db"
    backup_database(db, snapshot)
    notes: list[str] = []
    runs: list[dict[str, Any]] = []
    with closing(sqlite3.connect(snapshot)) as reader:
        rows = reader.execute(
            "SELECT run_id, status, statement_sha256 FROM workflow ORDER BY created, run_id"
        ).fetchall()
        if not rows or any(status not in TERMINAL for _, status, _ in rows):
            raise ValueError("Hub must contain only completed or abandoned workflows")
        for run_id, status, digest in rows:
            if not FILE_ID.fullmatch(run_id):
                raise ValueError(f"Invalid run ID in hub database: {run_id!r}")
            original = state / "runs" / run_id
            copied = archive / "runs" / run_id
            metadata: dict[str, Any] = {"run_id": run_id, "status": status}
            runs.append(metadata)
            manifest = original / "manifest.json"
            if copy_file(manifest, copied / "manifest.json", source):
                data = json_object(copied / "manifest.json")
                for key in ("pr_url", "approved_sha", "merged_sha", "git_revision"):
                    metadata[key] = data.get(key)
                hub = data.get("hub")
                if isinstance(hub, dict):
                    metadata.update(origin=hub.get("origin"), forge=hub.get("forge"))
            else:
                notes.append(f"Missing manifest for {run_id}")
            if not copy_file(original / "report.md", copied / "report.md", source):
                notes.append(f"Missing final report for {run_id}")
            copy_tree(original / "closeout", copied / "closeout", source)
            for filename in ("report.md", "prompt.md", "record.json"):
                copy_file(original / "post-run" / filename, copied / "post-run" / filename, source)
            copy_file(original / "denise/settings.json", copied / "denise/settings.json", source)
            for name in ("reports", "consultations"):
                copy_tree(original / "denise" / name, copied / "denise" / name, source)
            statement = reader.execute("SELECT bytes FROM statement WHERE sha256 = ?", (digest,))
            if row := statement.fetchone():
                if sha256(row[0]).hexdigest() != digest:
                    raise ValueError(f"Stored statement hash disagrees for {run_id}")
                copied.mkdir(parents=True, exist_ok=True)
                (copied / "statement.md").write_bytes(row[0])
            else:
                notes.append(f"No stored statement for {run_id}")

    for hub_file in ("hub.json", "config.toml"):
        copy_file(state / hub_file, archive / "hub" / hub_file, source)
    copy_file(root_record, archive / "hub" / root_record.name, source)
    for folder, pattern, destination in (
        (source / "logs", "*.log*", archive / "logs" / "launcher"),
        (state / "logs", "*.log*", archive / "logs" / "hub"),
        (state / "sessions", "*.jsonl", archive / "sessions"),
        (state / "sessions", "*-resume.md", archive / "sessions"),
    ):
        for file in folder.glob(pattern):
            if not file.name.endswith(".lock"):
                copy_file(file, destination / file.name, source)

    for name in ("alice.log", "bob.log", "charlie.log", "hub.log"):
        if not (archive / "logs" / "launcher" / name).is_file():
            notes.append(f"Missing launcher log {name}")
    if not (archive / "logs" / "hub" / "hub.log").is_file():
        notes.append("Missing hub service log")

    return {"source": str(source), "runs": runs, "notes": notes}


def collect_central_reports(reports: Path, run_name: str, archive: Path) -> None:
    local_hashes = {
        sha256(file.read_bytes()).digest() for file in archive.glob("runs/*/post-run/report.md")
    }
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
        copy_file(report, target / report.name, reports)
        record = f"prr-record.{label}.json"
        copy_file(report.with_name(record), target / record, reports)


def archive_run(source: Path, output: Path, args: argparse.Namespace) -> tuple[Path, int]:
    destination = output / source.name
    if output.is_relative_to(source):
        raise ValueError("Output directory must be outside the source run")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Archive already exists: {destination}")
    with tempfile.TemporaryDirectory(prefix=".archive-", dir=output) as staging:
        archive = Path(staging) / source.name
        archive.mkdir(mode=0o700)
        index = collect_run_files(source, archive)
        run_ids = {run["run_id"] for run in index["runs"]}
        notes = index["notes"]
        refs = launcher_conversations(archive / "sessions", run_ids, notes)
        for record in sorted(archive.glob("runs/*/post-run/record.json")):
            run_id = record.parents[1].name
            try:
                ref = conversation_ref(json_object(record))
            except ValueError as error:
                notes.append(f"Unreadable post-run record for {run_id}: {error}")
                continue
            if ref:
                refs[ref].add(f"{run_id}/post-run")
            else:
                notes.append(f"No conversation ID recorded for {run_id}/post-run")

        reports = args.post_run_reports or source.parent / "post-run-reports"
        collect_central_reports(reports, source.name, archive)
        if args.extras:
            copy_tree(args.extras / source.name, archive / "extras", args.extras)

        index["transcripts"] = collect_transcripts(archive, refs, args.profiles)
        index["supplemental_files"] = sorted(
            file.relative_to(archive).as_posix()
            for file in (archive / "extras").rglob("*")
            if file.is_file()
        )
        write_json(archive / "inventory.json", index)
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"Archive already exists: {destination}")
        archive.rename(destination)
    return destination, len(notes) + sum(
        item["status"] == "missing" for item in index["transcripts"]
    )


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
    except (OSError, ValueError) as error:
        parser.exit(1, f"archive-run: {error}\n")
    failed = False
    for source in sources:
        try:
            destination, gaps = archive_run(source, args.output, args)
        except (OSError, ValueError, sqlite3.Error) as error:
            print(f"archive-run: {source.name}: {error}", file=sys.stderr)
            failed = True
        else:
            print(f"{destination} ({gaps} inventory notes or missing transcripts)")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
