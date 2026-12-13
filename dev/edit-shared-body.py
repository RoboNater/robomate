#!/usr/bin/env python3
"""Apply one anchored edit to a shared issue or PR body without a shell round trip.

Implements docs/development/editing-shared-bodies.md. ``plan`` fetches the body
into a new temporary directory, builds the candidate, applies every check and
prints the diff; it writes no body. Review the diff, then ``apply`` re-fetches
the body, refuses a stale snapshot, writes the candidate, re-reads it and prints
the verification diff.

    uv run --locked python dev/edit-shared-body.py plan \
        --repo RoboNater/robomate --number 409 \
        --old-file old.md --new-file new.md --max-changed-lines 2
    uv run --locked python dev/edit-shared-body.py apply --plan-dir <printed directory>

The old text must occur exactly once in the body. Bodies are fetched and sent
as UTF-8 JSON through ``gh api``; U+FEFF, non-ASCII changes outside the
replacement, and more changed lines than allowed are refused before the write.
"""

from __future__ import annotations

import argparse
import difflib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

KINDS = ("issue", "pr")
BOM = b"\xef\xbb\xbf"
REPO = re.compile(r"^[^/\s]+/[^/\s]+$")


class EditError(Exception):
    """A refusal or failure that must leave the body unwritten."""


def keep_console_printable() -> None:
    """Escape text a redirected console stream's encoding cannot represent."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")


def endpoints(repo: str, number: int, kind: str) -> tuple[str, str]:
    """Return the read and write endpoints; a PR body is written through pulls."""
    read_endpoint = f"repos/{repo}/issues/{number}"
    write_endpoint = f"repos/{repo}/pulls/{number}" if kind == "pr" else read_endpoint
    return read_endpoint, write_endpoint


def run_gh(arguments: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    """Run ``gh`` by its resolved path, so a Windows ``gh.cmd`` shim works.

    A bare ``gh`` in a subprocess argument list is searched for as ``gh.exe``
    only on Windows; ``shutil.which`` honours PATHEXT, as the installer's
    ``find_uv`` does.
    """
    executable = shutil.which("gh")
    if executable is None:
        raise EditError("gh was not found on PATH")
    try:
        return subprocess.run([executable, *arguments], capture_output=True, check=False)
    except OSError as exc:
        raise EditError(f"could not run gh: {exc}") from exc


def fetch_body(endpoint: str) -> bytes:
    """Fetch the body as exact UTF-8 bytes, never through ``-q .body``."""
    result = run_gh(["api", endpoint])
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise EditError(f"gh api {endpoint} exited {result.returncode}: {detail}")
    try:
        payload = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EditError(f"gh api {endpoint} returned unreadable JSON: {exc}") from exc
    if not isinstance(payload, dict) or "body" not in payload:
        raise EditError(f"gh api {endpoint} returned no body field")
    body = payload["body"]
    if body is None:
        return b""
    if not isinstance(body, str):
        raise EditError(f"gh api {endpoint} returned a non-string body")
    return body.encode("utf-8")


def patch_body(endpoint: str, payload_path: Path) -> None:
    """PATCH the prepared JSON payload, whose body string adds no newline."""
    result = run_gh(["api", "--method", "PATCH", endpoint, "--input", str(payload_path)])
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise EditError(f"gh api PATCH {endpoint} exited {result.returncode}: {detail}")


def prepare_payload(body: bytes, directory: Path) -> Path:
    """Write the PATCH payload before the final fetch, so only local work follows it."""
    payload_path = directory / "payload.json"
    payload = json.dumps({"body": decode_utf8(body, "candidate")}, ensure_ascii=False)
    payload_path.write_bytes(payload.encode("utf-8"))
    return payload_path


def read_utf8(path: Path, label: str) -> bytes:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise EditError(f"cannot read {label} {path}: {exc}") from exc
    decode_utf8(data, f"{label} {path}")
    return data


def read_plan_file(directory: Path, name: str) -> bytes:
    path = directory / name
    try:
        return path.read_bytes()
    except OSError as exc:
        raise EditError(f"cannot read {path}: {exc}") from exc


def decode_utf8(data: bytes, label: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EditError(f"{label} is not valid UTF-8: {exc}") from exc


def overlapping_occurrences(body: bytes, old: bytes) -> int:
    """Count every match, including overlapping ones such as ana in banana."""
    count = 0
    start = 0
    while True:
        index = body.find(old, start)
        if index < 0:
            return count
        count += 1
        start = index + 1


def build(snapshot: bytes, old: bytes, new: bytes) -> bytes:
    """Replace the body's one exact occurrence of ``old`` with ``new``."""
    if not old:
        raise EditError("the old text is empty; the anchor must occur exactly once")
    count = overlapping_occurrences(snapshot, old)
    if count != 1:
        raise EditError(f"the anchor occurs {count} times in the body; it must occur exactly once")
    return snapshot.replace(old, new, 1)


def diff_records(before: bytes, after: bytes, fromfile: str, tofile: str) -> list[str]:
    return list(
        difflib.unified_diff(
            decode_utf8(before, fromfile).splitlines(keepends=True),
            decode_utf8(after, tofile).splitlines(keepends=True),
            fromfile=fromfile,
            tofile=tofile,
        )
    )


def render_diff(records: Sequence[str]) -> str:
    """Join diff records for display; an unterminated body line gets its own record."""
    return "".join(record if record.endswith("\n") else record + "\n" for record in records)


def unified(before: bytes, after: bytes, fromfile: str, tofile: str) -> str:
    return render_diff(diff_records(before, after, fromfile, tofile))


def check(
    snapshot: bytes, candidate: bytes, replacement: bytes, max_changed_lines: int
) -> tuple[int, str]:
    """Refuse a damaged candidate; return its changed-line count and diff."""
    for label, data in (("snapshot", snapshot), ("candidate", candidate)):
        if BOM in data:
            raise EditError(f"{label} contains U+FEFF (a BOM); repair the body before editing")
    before = decode_utf8(snapshot, "snapshot")
    after = decode_utf8(candidate, "candidate")
    allowed = set(decode_utf8(replacement, "replacement"))
    added = Counter(after) - Counter(before)
    unexpected = sorted(char for char in added if not char.isascii() and char not in allowed)
    if unexpected:
        shown = ", ".join(f"U+{ord(char):04X}" for char in unexpected[:5])
        raise EditError(f"non-ASCII change outside the replacement: {shown}")
    records = diff_records(snapshot, candidate, "snapshot", "candidate")
    changed = sum(1 for line in records[2:] if line.startswith(("+", "-")))
    if changed > max_changed_lines:
        raise EditError(f"changed lines {changed} exceed --max-changed-lines {max_changed_lines}")
    return changed, render_diff(records)


def print_diff(diff: str) -> None:
    if not diff:
        print("(no textual difference)")
        return
    sys.stdout.write(diff)
    if not diff.endswith("\n"):
        sys.stdout.write("\n")


def make_plan_dir(requested: Path | None) -> Path:
    if requested is None:
        return Path(tempfile.mkdtemp(prefix="robomate-body-"))
    if requested.exists():
        raise EditError(f"plan directory {requested} already exists; use a new directory")
    requested.mkdir(parents=True)
    return requested


def write_plan(directory: Path, repo: str, number: int, kind: str, max_changed_lines: int) -> None:
    plan = {
        "repo": repo,
        "number": number,
        "kind": kind,
        "max_changed_lines": max_changed_lines,
    }
    (directory / "plan.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")


def load_plan(directory: Path) -> tuple[str, int, str, int]:
    path = directory / "plan.json"
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EditError(f"cannot read plan {path}: {exc}") from exc
    if not isinstance(plan, dict):
        raise EditError(f"plan {path} is not an object")
    repo, number, kind = plan.get("repo"), plan.get("number"), plan.get("kind")
    max_changed_lines = plan.get("max_changed_lines")
    if not isinstance(repo, str) or not REPO.match(repo):
        raise EditError(f"plan {path} has no valid repo")
    if not isinstance(number, int) or number < 1:
        raise EditError(f"plan {path} has no valid number")
    if kind not in KINDS:
        raise EditError(f"plan {path} has no valid kind")
    if not isinstance(max_changed_lines, int) or max_changed_lines < 0:
        raise EditError(f"plan {path} has no valid max_changed_lines")
    return repo, number, kind, max_changed_lines


def plan_command(args: argparse.Namespace) -> int:
    if not REPO.match(args.repo):
        raise EditError("--repo must look like OWNER/REPO")
    read_endpoint, _ = endpoints(args.repo, args.number, args.kind)
    old = read_utf8(args.old_file, "old text file")
    new = read_utf8(args.new_file, "new text file")
    if not old:
        raise EditError("the old text file is empty; the anchor must occur exactly once")
    directory = make_plan_dir(args.plan_dir)
    print(f"plan {directory}")
    snapshot = fetch_body(read_endpoint)
    (directory / "snapshot.md").write_bytes(snapshot)
    (directory / "old.md").write_bytes(old)
    (directory / "new.md").write_bytes(new)
    candidate = build(snapshot, old, new)
    changed, diff = check(snapshot, candidate, new, args.max_changed_lines)
    (directory / "body.md").write_bytes(candidate)
    write_plan(directory, args.repo, args.number, args.kind, args.max_changed_lines)
    print(f"snapshot {len(snapshot)} bytes from {read_endpoint}")
    print_diff(diff)
    print(f"Changed lines: {changed} (maximum {args.max_changed_lines})")
    print(
        "Review the diff, then run:\n"
        f"  uv run --locked python dev/edit-shared-body.py apply --plan-dir {directory}"
    )
    return 0


def apply_command(args: argparse.Namespace) -> int:
    directory = args.plan_dir
    repo, number, kind, max_changed_lines = load_plan(directory)
    read_endpoint, write_endpoint = endpoints(repo, number, kind)
    print(f"plan {directory}")
    snapshot = read_plan_file(directory, "snapshot.md")
    old = read_plan_file(directory, "old.md")
    new = read_plan_file(directory, "new.md")
    candidate = read_plan_file(directory, "body.md")
    if candidate != build(snapshot, old, new):
        raise EditError("body.md differs from the anchored replacement; rebuild the plan")
    changed, diff = check(snapshot, candidate, new, max_changed_lines)
    payload_path = prepare_payload(candidate, directory)
    print_diff(diff)
    print(f"Changed lines: {changed} (maximum {max_changed_lines})")
    # Output and payload preparation are done: only the fresh fetch, its
    # comparison and the PATCH run from here, so another editor seen by that
    # fetch stops the write instead of being overwritten after the diff printed.
    fresh = fetch_body(read_endpoint)
    if fresh != snapshot:
        (directory / "fresh.md").write_bytes(fresh)
        raise EditError(
            f"stale snapshot: {read_endpoint} changed since plan; "
            f"inspect {directory / 'fresh.md'} and rebuild"
        )
    patch_body(write_endpoint, payload_path)
    print(f"wrote {write_endpoint}")
    live = fetch_body(read_endpoint)
    (directory / "live.md").write_bytes(live)
    print("verification diff (snapshot to live):")
    print_diff(unified(snapshot, live, "snapshot", "live"))
    if live != candidate:
        raise EditError(
            "the live body differs from the candidate after writing; "
            "investigate before another edit"
        )
    print(f"verified {read_endpoint}: {len(live)} bytes, {changed} changed lines")
    return 0


def non_negative(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return number


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be one or greater")
    return number


def main(argv: Sequence[str] | None = None) -> int:
    keep_console_printable()
    parser = argparse.ArgumentParser(
        description="Safely apply one anchored edit to a shared issue or PR body.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    plan_parser = commands.add_parser(
        "plan", help="fetch, build and check a candidate, print the diff, write no body"
    )
    plan_parser.add_argument("--repo", required=True, help="OWNER/REPO")
    plan_parser.add_argument("--number", type=positive, required=True, help="issue or PR number")
    plan_parser.add_argument("--kind", choices=KINDS, default="issue", help="body kind")
    plan_parser.add_argument("--old-file", type=Path, required=True, help="exact text to replace")
    plan_parser.add_argument("--new-file", type=Path, required=True, help="replacement text")
    plan_parser.add_argument(
        "--max-changed-lines", type=non_negative, required=True, help="reviewed scope"
    )
    plan_parser.add_argument(
        "--plan-dir", type=Path, help="new directory for the snapshot; default is a temp dir"
    )
    apply_parser = commands.add_parser(
        "apply", help="re-fetch, refuse a stale snapshot, write, re-read and verify"
    )
    apply_parser.add_argument("--plan-dir", type=Path, required=True, help="directory plan printed")
    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            return plan_command(args)
        return apply_command(args)
    except EditError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
