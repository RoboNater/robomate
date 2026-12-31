#!/usr/bin/env python3
"""Deterministic GitHub inventory and integrity checks for issue triage.

Supports docs/development/issue-triage.md by replacing ad-hoc shell pipelines
with repeatable, cross-platform commands for both implementers and reviewers:

    uv run --locked python dev/issue-triage.py inventory --since 2026-12-19
    uv run --locked python dev/issue-triage.py check-labels
    uv run --locked python dev/issue-triage.py check-roadmap
    uv run --locked python dev/issue-triage.py check-roadmap --body-file candidate.md

Live GitHub calls run ``gh`` through its ``shutil.which``-resolved path with
``stdin=subprocess.DEVNULL`` so Linux and Windows ``gh.cmd`` shims both work.
All subcommands also accept local JSON fixtures so unit tests run offline.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_REPO = "RoboNater/robomate"
DEFAULT_ROADMAP_NUMBER = 2
DEFAULT_LIMIT = 300
DEFAULT_ROADMAP_OPEN_LIMIT = 500
MD_UNFILTERED_RECENT_LIMIT = 20

TRACKING_ISSUES: frozenset[int] = frozenset({2, 3, 4, 69, 409, 800})
TRACK_LABELS: tuple[str, ...] = (
    "track-1-runs",
    "track-2-mvp",
    "track-3-operator",
    "track-4-dev-speed",
    "track-5-other",
    "track-6-rbm-bench",
)
TRACK_LABEL_SET: frozenset[str] = frozenset(TRACK_LABELS)
NEED_TO_TRIAGE = "need-to-triage"

REPO_RE = re.compile(r"^[^/\s]+/[^/\s]+$")
DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ISSUE_NUM_RE = re.compile(r"#(\d+)\b")
PARENS_RE = re.compile(r"\([^()]*\)")

# Active lane markers on roadmap #2's "- **Lanes**" line, in order.
# Lane 4 commonly reads "On 4, the items that hold other work first:".
LANE_MARKERS: tuple[tuple[int, re.Pattern[str]], ...] = (
    (1, re.compile(r"\bOrder on 1(?:,[^:.]+)?:\s*")),
    (2, re.compile(r"\bOn 2(?:,[^:.]+)?:\s*")),
    (3, re.compile(r"\bOn 3(?:,[^:.]+)?:\s*")),
    (4, re.compile(r"\bOn 4(?:,[^:.]+)?:\s*")),
)
OUT_OF_LANES_RE = re.compile(r"\bOut of the lanes\s*:")


class TriageError(Exception):
    """A CLI input, fixture, parsing, or ``gh`` execution error."""


def keep_console_printable() -> None:
    """Escape text a redirected console stream's encoding cannot represent."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")


def validate_repo(repo: str) -> str:
    if not REPO_RE.match(repo):
        raise TriageError("--repo must look like OWNER/REPO")
    return repo


def parse_timestamp(value: str, *, label: str) -> datetime:
    """Parse ``YYYY-MM-DD`` or an ISO-8601 timestamp into a UTC ``datetime``."""
    raw = value.strip()
    if DATE_ONLY_RE.match(raw):
        normalized = f"{raw}T00:00:00+00:00"
    elif raw.endswith("Z"):
        normalized = raw[:-1] + "+00:00"
    else:
        normalized = raw
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise TriageError(
            f"invalid {label} timestamp {value!r}: expected YYYY-MM-DD or ISO-8601"
        ) from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def run_gh(arguments: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    """Run ``gh`` by its resolved path with ``stdin=DEVNULL``."""
    executable = shutil.which("gh")
    if executable is None:
        raise TriageError("gh was not found on PATH")
    try:
        return subprocess.run(
            [executable, *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise TriageError(f"could not run gh: {exc}") from exc


def gh_json(arguments: Sequence[str], *, label: str) -> Any:
    """Run ``gh`` and parse its UTF-8 JSON output."""
    result = run_gh(arguments)
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise TriageError(f"{label} exited {result.returncode}: {detail}")
    try:
        return json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TriageError(f"{label} returned unreadable JSON: {exc}") from exc


def load_json_list(path: Path, *, label: str) -> list[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TriageError(f"cannot read {label} fixture {path}: {exc}") from exc
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        raise TriageError(f"{label} fixture {path} must be a JSON array of objects")
    return payload


def extract_label_names(issue: dict[str, Any]) -> list[str]:
    raw_labels = issue.get("labels", [])
    if not isinstance(raw_labels, list):
        return []
    names: list[str] = []
    for entry in raw_labels:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            names.append(entry["name"])
        elif isinstance(entry, str):
            names.append(entry)
    return sorted(set(names))


def is_open_state(issue: dict[str, Any]) -> bool:
    state = issue.get("state")
    if state is None:
        return True
    return isinstance(state, str) and state.upper() == "OPEN"


def issue_summary(issue: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "number": int(issue["number"]),
        "title": str(issue.get("title", "")),
        "labels": extract_label_names(issue),
    }
    for field in ("state", "createdAt", "updatedAt", "closedAt"):
        if field in issue and issue[field] is not None:
            summary[field] = issue[field]
    return summary


def pr_summary(pr: dict[str, Any]) -> dict[str, Any]:
    author = pr.get("author")
    login = author.get("login") if isinstance(author, dict) else author
    summary: dict[str, Any] = {
        "number": int(pr["number"]),
        "title": str(pr.get("title", "")),
    }
    if "isDraft" in pr:
        summary["isDraft"] = bool(pr["isDraft"])
    if isinstance(login, str) and login:
        summary["author"] = login
    for field in ("state", "headRefName", "updatedAt", "mergedAt"):
        if field in pr and pr[field] is not None:
            summary[field] = pr[field]
    return summary


def fetch_open_issues(repo: str, limit: int, fixture: Path | None) -> list[dict[str, Any]]:
    if fixture is not None:
        items = load_json_list(fixture, label="open issues")
        return [item for item in items if is_open_state(item)]
    data = gh_json(
        [
            "issue",
            "list",
            "-R",
            repo,
            "--state",
            "open",
            "--limit",
            str(limit),
            "--json",
            "number,title,labels,createdAt,updatedAt,state",
        ],
        label="gh issue list (open)",
    )
    if not isinstance(data, list):
        raise TriageError("gh issue list (open) did not return a JSON array")
    if len(data) >= limit:
        raise TriageError(
            f"gh issue list (open) returned {len(data)} items (reached --limit {limit}); "
            "results may be truncated — re-run with a higher --limit"
        )
    return [item for item in data if isinstance(item, dict) and is_open_state(item)]


def fetch_closed_issues(
    repo: str,
    limit: int,
    fixture: Path | None,
    *,
    since: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    if fixture is not None:
        items = load_json_list(fixture, label="closed issues")
        return [
            item for item in items if str(item.get("state", "CLOSED")).upper() == "CLOSED"
        ], False
    args = [
        "issue",
        "list",
        "-R",
        repo,
        "--state",
        "closed",
        "--limit",
        str(limit),
    ]
    if since is not None:
        since_date = parse_timestamp(since, label="--since").strftime("%Y-%m-%d")
        # Use GitHub's inclusive range syntax (``DATE..*``) rather than ``>=DATE``
        # so Windows ``.cmd`` shims do not treat an unquoted ``>`` as redirection.
        args.extend(["--search", f"closed:{since_date}..*"])
    args.extend(["--json", "number,title,labels,createdAt,updatedAt,closedAt,state"])
    data = gh_json(args, label="gh issue list (closed)")
    if not isinstance(data, list):
        raise TriageError("gh issue list (closed) did not return a JSON array")
    truncated = len(data) >= limit
    if truncated and since is not None:
        raise TriageError(
            f"gh issue list (closed) returned {len(data)} items (reached --limit {limit}); "
            "results may be truncated — re-run with a higher --limit"
        )
    if truncated:
        print(
            f"warning: gh issue list (closed) reached --limit {limit}; "
            "pass --since YYYY-MM-DD or a higher --limit for complete results",
            file=sys.stderr,
        )
    return [item for item in data if isinstance(item, dict)], truncated


def fetch_prs(
    repo: str,
    state: str,
    limit: int,
    fixture: Path | None,
    *,
    since: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    if fixture is not None:
        return load_json_list(fixture, label=f"{state} PRs"), False
    fields = (
        "number,title,isDraft,updatedAt,headRefName,author,state"
        if state == "open"
        else "number,title,mergedAt,headRefName,author,state"
    )
    args = [
        "pr",
        "list",
        "-R",
        repo,
        "--state",
        state,
        "--limit",
        str(limit),
    ]
    if state == "merged" and since is not None:
        since_date = parse_timestamp(since, label="--since").strftime("%Y-%m-%d")
        args.extend(["--search", f"merged:{since_date}..*"])
    args.extend(["--json", fields])
    data = gh_json(args, label=f"gh pr list ({state})")
    if not isinstance(data, list):
        raise TriageError(f"gh pr list ({state}) did not return a JSON array")
    truncated = len(data) >= limit
    if truncated and (state == "open" or since is not None):
        raise TriageError(
            f"gh pr list ({state}) returned {len(data)} items (reached --limit {limit}); "
            "results may be truncated — re-run with a higher --limit"
        )
    if truncated:
        print(
            f"warning: gh pr list ({state}) reached --limit {limit}; "
            "pass --since YYYY-MM-DD or a higher --limit for complete results",
            file=sys.stderr,
        )
    return [item for item in data if isinstance(item, dict)], truncated


def fetch_roadmap_body(repo: str, number: int, body_file: Path | None) -> str:
    if body_file is not None:
        try:
            return body_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise TriageError(f"cannot read roadmap body file {body_file}: {exc}") from exc
    endpoint = f"repos/{repo}/issues/{number}"
    payload = gh_json(["api", endpoint], label=f"gh api {endpoint}")
    body = payload.get("body") if isinstance(payload, dict) else None
    if not isinstance(body, str):
        raise TriageError(f"gh api {endpoint} returned no string body")
    return body


def fetch_single_issue_state(repo: str, number: int) -> tuple[str, str]:
    """Look up a single issue's state and title via ``gh api``."""
    endpoint = f"repos/{repo}/issues/{number}"
    result = run_gh(["api", endpoint])
    if result.returncode:
        return "UNKNOWN", ""
    try:
        payload = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "UNKNOWN", ""
    if not isinstance(payload, dict):
        return "UNKNOWN", ""
    state = str(payload.get("state", "UNKNOWN")).upper()
    title = str(payload.get("title", ""))
    return state, title


def classify_labels(
    open_issues: Sequence[dict[str, Any]],
    *,
    deferred: frozenset[int] = frozenset(),
) -> dict[str, Any]:
    """Evaluate track-label and ``need-to-triage`` invariants over open issues.

    Issue numbers in ``deferred`` (from a bounded triage batch) are permitted
    to remain without a ``track-*`` label or with ``need-to-triage``; multi-
    and unknown-track errors still fail for every open non-tracking issue.
    """
    sorted_issues = sorted(open_issues, key=lambda item: int(item["number"]))
    track_counts: dict[str, int] = {label: 0 for label in TRACK_LABELS}
    tracking_excluded: list[int] = []
    deferred_allowed: list[int] = []
    missing_track: list[dict[str, Any]] = []
    multi_track: list[dict[str, Any]] = []
    unknown_track: list[dict[str, Any]] = []
    need_to_triage: list[dict[str, Any]] = []

    for issue in sorted_issues:
        number = int(issue["number"])
        labels = extract_label_names(issue)
        summary = issue_summary(issue)
        is_deferred = number in deferred

        if NEED_TO_TRIAGE in labels:
            if is_deferred:
                deferred_allowed.append(number)
            else:
                need_to_triage.append(summary)

        if number in TRACKING_ISSUES:
            tracking_excluded.append(number)
            continue

        known_tracks = [label for label in labels if label in TRACK_LABEL_SET]
        bad_tracks = [
            label for label in labels if label.startswith("track-") and label not in TRACK_LABEL_SET
        ]
        for label in known_tracks:
            track_counts[label] += 1

        if bad_tracks:
            unknown_track.append({**summary, "unknown_tracks": bad_tracks})
        if len(known_tracks) == 0:
            if is_deferred:
                deferred_allowed.append(number)
            else:
                missing_track.append(summary)
        elif len(known_tracks) > 1:
            multi_track.append({**summary, "tracks": known_tracks})

    passed = not (missing_track or multi_track or unknown_track or need_to_triage)
    return {
        "passed": passed,
        "open_total": len(sorted_issues),
        "open_non_tracking": len(sorted_issues) - len(tracking_excluded),
        "tracking_excluded": tracking_excluded,
        "deferred_allowed": sorted(set(deferred_allowed)),
        "track_counts": track_counts,
        "missing_track": missing_track,
        "multi_track": multi_track,
        "unknown_track": unknown_track,
        "need_to_triage": need_to_triage,
    }


def build_inventory(
    *,
    repo: str,
    open_issues: Sequence[dict[str, Any]],
    closed_issues: Sequence[dict[str, Any]],
    open_prs: Sequence[dict[str, Any]],
    merged_prs: Sequence[dict[str, Any]],
    since: str | None,
    truncated: Sequence[str] = (),
    snapshot_utc: str | None = None,
) -> dict[str, Any]:
    """Build the deterministic inventory payload."""
    since_dt = parse_timestamp(since, label="--since") if since is not None else None
    label_report = classify_labels(open_issues)

    # Untriaged = missing a valid track label OR carrying need-to-triage.
    untriaged_by_num: dict[int, dict[str, Any]] = {}
    for item in (*label_report["missing_track"], *label_report["need_to_triage"]):
        untriaged_by_num[int(item["number"])] = item
    untriaged = [untriaged_by_num[num] for num in sorted(untriaged_by_num)]

    updated_since: list[dict[str, Any]] = []
    if since_dt is not None:
        for issue in sorted(open_issues, key=lambda item: int(item["number"])):
            raw_updated = issue.get("updatedAt")
            if (
                isinstance(raw_updated, str)
                and parse_timestamp(raw_updated, label=f"issue #{issue['number']} updatedAt")
                >= since_dt
            ):
                updated_since.append(issue_summary(issue))

    filtered_closed: list[dict[str, Any]] = []
    for issue in sorted(closed_issues, key=lambda item: int(item["number"])):
        if since_dt is not None:
            raw_closed = issue.get("closedAt") or issue.get("updatedAt")
            if not isinstance(raw_closed, str):
                continue
            if parse_timestamp(raw_closed, label=f"issue #{issue['number']} closedAt") < since_dt:
                continue
        filtered_closed.append(issue_summary(issue))

    sorted_open_prs = [
        pr_summary(pr) for pr in sorted(open_prs, key=lambda item: int(item["number"]))
    ]

    filtered_merged_prs: list[dict[str, Any]] = []
    for pr in sorted(merged_prs, key=lambda item: int(item["number"])):
        if since_dt is not None:
            raw_merged = pr.get("mergedAt")
            if not isinstance(raw_merged, str):
                continue
            if parse_timestamp(raw_merged, label=f"PR #{pr['number']} mergedAt") < since_dt:
                continue
        filtered_merged_prs.append(pr_summary(pr))

    return {
        "repo": repo,
        "snapshot_utc": snapshot_utc or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "since": since,
        "truncated": list(truncated),
        "counts": {
            "open_total": label_report["open_total"],
            "open_non_tracking": label_report["open_non_tracking"],
            "tracking_open": len(label_report["tracking_excluded"]),
            "untriaged": len(untriaged),
            "missing_track": len(label_report["missing_track"]),
            "need_to_triage": len(label_report["need_to_triage"]),
            "multi_track": len(label_report["multi_track"]),
            "unknown_track": len(label_report["unknown_track"]),
            "updated_since": len(updated_since),
            "closed_since": len(filtered_closed),
            "open_prs": len(sorted_open_prs),
            "merged_prs_since": len(filtered_merged_prs),
        },
        "tracking_open": label_report["tracking_excluded"],
        "track_counts": label_report["track_counts"],
        "untriaged": untriaged,
        "missing_track": label_report["missing_track"],
        "need_to_triage": label_report["need_to_triage"],
        "multi_track": label_report["multi_track"],
        "unknown_track": label_report["unknown_track"],
        "updated_since": updated_since,
        "closed_since": filtered_closed,
        "open_prs": sorted_open_prs,
        "merged_prs_since": filtered_merged_prs,
    }


def strip_parentheticals(text: str) -> str:
    """Remove parenthetical annotations such as ``(holds #454, #465)``."""
    previous = None
    current = text
    while current != previous:
        previous = current
        current = PARENS_RE.sub("", current)
    return current


def parse_roadmap_lanes(body: str) -> dict[int, list[int]]:
    """Extract ordered primary issue numbers from roadmap #2's active lane lists.

    Locates the ``- **Lanes**`` line and parses ``Order on 1:``, ``On 2:``,
    ``On 3:``, and ``On 4:`` (including descriptive suffixes such as ``On 4, the
    items that hold other work first:``), stopping before ``Out of the lanes:``.
    Parenthetical dependency notes inside an item (e.g. ``(holds #454)``) are
    stripped so only the scheduled items themselves are returned.
    """
    lanes_line: str | None = None
    for raw_line in body.splitlines():
        if raw_line.lstrip().startswith("- **Lanes**"):
            lanes_line = raw_line
            break
    if lanes_line is None:
        raise TriageError("roadmap body has no '- **Lanes**' line")

    matches: list[tuple[int, re.Match[str]]] = []
    search_pos = 0
    for lane_num, pattern in LANE_MARKERS:
        match = pattern.search(lanes_line, pos=search_pos)
        if match is None:
            raise TriageError(
                f"roadmap '- **Lanes**' line is missing active marker for lane {lane_num}"
            )
        matches.append((lane_num, match))
        search_pos = match.end()

    out_match = OUT_OF_LANES_RE.search(lanes_line, pos=matches[-1][1].end())
    end_of_lanes = out_match.start() if out_match is not None else len(lanes_line)

    lanes: dict[int, list[int]] = {}
    for index, (lane_num, match) in enumerate(matches):
        seg_start = match.end()
        seg_end = matches[index + 1][1].start() if index + 1 < len(matches) else end_of_lanes
        segment = strip_parentheticals(lanes_line[seg_start:seg_end])
        lanes[lane_num] = [int(num) for num in ISSUE_NUM_RE.findall(segment)]
    return lanes


def evaluate_roadmap(
    *,
    body: str,
    repo: str,
    issues_fixture: Path | None,
    open_limit: int,
) -> dict[str, Any]:
    """Check that active lane orders contain only open issues and no duplicates."""
    lanes = parse_roadmap_lanes(body)

    # Detect duplicates within a lane or across lanes.
    occurrences: dict[int, list[int]] = {}
    for lane_num in (1, 2, 3, 4):
        for issue_num in lanes[lane_num]:
            occurrences.setdefault(issue_num, []).append(lane_num)
    duplicates = [
        {"number": num, "lanes": lane_list}
        for num, lane_list in sorted(occurrences.items())
        if len(lane_list) > 1
    ]

    closed_or_missing: list[dict[str, Any]] = []
    if issues_fixture is not None:
        all_fixture = load_json_list(issues_fixture, label="issues")
        by_number: dict[int, tuple[str, str]] = {
            int(item["number"]): (
                str(item.get("state", "OPEN")).upper(),
                str(item.get("title", "")),
            )
            for item in all_fixture
        }
        for lane_num in (1, 2, 3, 4):
            for issue_num in lanes[lane_num]:
                state, title = by_number.get(issue_num, ("UNKNOWN", ""))
                if state != "OPEN":
                    closed_or_missing.append(
                        {
                            "lane": lane_num,
                            "number": issue_num,
                            "state": state,
                            "title": title,
                        }
                    )
    else:
        open_issues = fetch_open_issues(repo, open_limit, None)
        open_numbers = {int(item["number"]) for item in open_issues}
        state_cache: dict[int, tuple[str, str]] = {}
        for lane_num in (1, 2, 3, 4):
            for issue_num in lanes[lane_num]:
                if issue_num in open_numbers:
                    continue
                if issue_num not in state_cache:
                    state_cache[issue_num] = fetch_single_issue_state(repo, issue_num)
                state, title = state_cache[issue_num]
                if state != "OPEN":
                    closed_or_missing.append(
                        {
                            "lane": lane_num,
                            "number": issue_num,
                            "state": state,
                            "title": title,
                        }
                    )

    passed = not (closed_or_missing or duplicates)
    return {
        "passed": passed,
        "lanes": {str(lane_num): lanes[lane_num] for lane_num in (1, 2, 3, 4)},
        "lane_counts": {str(lane_num): len(lanes[lane_num]) for lane_num in (1, 2, 3, 4)},
        "closed_or_missing": closed_or_missing,
        "duplicates": duplicates,
    }


def format_inventory_md(report: dict[str, Any]) -> str:
    counts = report["counts"]
    lines: list[str] = [
        f"# Issue Triage Inventory — {report['repo']}",
        "",
        f"- **Snapshot (UTC):** `{report['snapshot_utc']}`",
        f"- **Since:** `{report['since'] or '(unfiltered)'}`",
        (
            f"- **Open issues:** {counts['open_total']} total "
            f"({counts['open_non_tracking']} non-tracking, {counts['tracking_open']} tracking)"
        ),
        (
            f"- **Untriaged:** {counts['untriaged']} "
            f"({counts['missing_track']} missing track, "
            f"{counts['need_to_triage']} `need-to-triage`, "
            f"{counts['multi_track']} multi-track)"
        ),
        f"- **Open PRs:** {counts['open_prs']}",
    ]
    if report.get("truncated"):
        joined = ", ".join(report["truncated"])
        lines.append(
            f"- **Truncated queries (reached `--limit`):** `{joined}` "
            "(pass `--since YYYY-MM-DD` or a higher `--limit`)"
        )
    lines.extend(["", "## Track counts (open non-tracking)", ""])
    for label in TRACK_LABELS:
        lines.append(f"- `{label}`: {report['track_counts'][label]}")

    def append_issue_section(
        heading: str, items: list[dict[str, Any]], *, cap: int | None = None
    ) -> None:
        lines.extend(["", f"## {heading} ({len(items)})", ""])
        if not items:
            lines.append("- None")
            return
        shown = items[-cap:] if cap is not None and len(items) > cap else items
        if cap is not None and len(items) > cap:
            lines.append(f"_Showing {cap} of {len(items)}; pass `--since YYYY-MM-DD` to filter._")
            lines.append("")
        for item in shown:
            labels = ", ".join(item["labels"]) if item["labels"] else "none"
            lines.append(f"- #{item['number']} — {item['title']} (`{labels}`)")

    append_issue_section("Untriaged open issues", report["untriaged"])
    if report["multi_track"]:
        append_issue_section("Multi-track open issues", report["multi_track"])
    if report["unknown_track"]:
        append_issue_section("Unknown track-label open issues", report["unknown_track"])
    if report["since"] is not None:
        append_issue_section(
            f"Open issues updated since {report['since']}", report["updated_since"]
        )
        append_issue_section(f"Closed issues since {report['since']}", report["closed_since"])
    else:
        append_issue_section(
            "Recently closed issues", report["closed_since"], cap=MD_UNFILTERED_RECENT_LIMIT
        )

    lines.extend(["", f"## Open PRs ({len(report['open_prs'])})", ""])
    if not report["open_prs"]:
        lines.append("- None")
    else:
        for pr in report["open_prs"]:
            draft = " [draft]" if pr.get("isDraft") else ""
            author = f" (@{pr['author']})" if pr.get("author") else ""
            lines.append(f"- PR #{pr['number']}{draft} — {pr['title']}{author}")

    merged_heading = (
        f"Merged PRs since {report['since']}"
        if report["since"] is not None
        else "Recently merged PRs"
    )
    merged = report["merged_prs_since"]
    lines.extend(["", f"## {merged_heading} ({len(merged)})", ""])
    if not merged:
        lines.append("- None")
    else:
        cap = None if report["since"] is not None else MD_UNFILTERED_RECENT_LIMIT
        shown_prs = merged[-cap:] if cap is not None and len(merged) > cap else merged
        if cap is not None and len(merged) > cap:
            lines.append(f"_Showing {cap} of {len(merged)}; pass `--since YYYY-MM-DD` to filter._")
            lines.append("")
        for pr in shown_prs:
            merged_at = f" ({pr['mergedAt']})" if pr.get("mergedAt") else ""
            lines.append(f"- PR #{pr['number']} — {pr['title']}{merged_at}")

    return "\n".join(lines) + "\n"


def format_check_labels_text(report: dict[str, Any]) -> str:
    status = "PASS" if report["passed"] else "FAIL"
    lines = [
        f"check-labels: {status}",
        (
            f"Open issues: {report['open_total']} total, "
            f"{report['open_non_tracking']} non-tracking, "
            f"tracking excluded: {report['tracking_excluded']}"
        ),
        "Track counts: "
        + ", ".join(f"{label}={report['track_counts'][label]}" for label in TRACK_LABELS),
    ]
    if report.get("deferred_allowed"):
        lines.append(f"Deferred untriaged allowed: {report['deferred_allowed']}")
    for title, key in (
        ("Missing track-* label", "missing_track"),
        ("Multiple track-* labels", "multi_track"),
        ("Unknown track-* label", "unknown_track"),
        ("Lingering need-to-triage label", "need_to_triage"),
    ):
        offenders = report[key]
        if offenders:
            lines.append(f"{title} ({len(offenders)}):")
            for item in offenders:
                labels = ", ".join(item["labels"]) if item["labels"] else "none"
                lines.append(f"  - #{item['number']} {item['title']} [{labels}]")
    return "\n".join(lines) + "\n"


def format_check_roadmap_text(report: dict[str, Any]) -> str:
    status = "PASS" if report["passed"] else "FAIL"
    counts = ", ".join(f"lane {n}={report['lane_counts'][str(n)]}" for n in (1, 2, 3, 4))
    lines = [
        f"check-roadmap: {status}",
        f"Active lane items: {counts}",
    ]
    if report["closed_or_missing"]:
        lines.append(
            f"Closed or non-open issues in active lanes ({len(report['closed_or_missing'])}):"
        )
        for entry in report["closed_or_missing"]:
            title = f" {entry['title']}" if entry["title"] else ""
            lines.append(f"  - Lane {entry['lane']}: #{entry['number']} [{entry['state']}]{title}")
    if report["duplicates"]:
        lines.append(f"Duplicate issues in active lanes ({len(report['duplicates'])}):")
        for entry in report["duplicates"]:
            lane_counts = Counter(entry["lanes"])
            where = ", ".join(
                f"lane {lane} x{count}" if count > 1 else f"lane {lane}"
                for lane, count in sorted(lane_counts.items())
            )
            lines.append(f"  - #{entry['number']} ({where})")
    return "\n".join(lines) + "\n"


def parse_deferred_numbers(raw_values: Sequence[str] | None) -> frozenset[int]:
    """Parse ``--defer`` values (repeatable or comma-separated issue numbers)."""
    numbers: set[int] = set()
    for raw in raw_values or ():
        for part in raw.split(","):
            token = part.strip().lstrip("#")
            if not token:
                continue
            try:
                num = int(token)
            except ValueError as exc:
                raise TriageError(f"invalid --defer issue number {part!r}") from exc
            if num < 1:
                raise TriageError(f"invalid --defer issue number {part!r}: must be >= 1")
            numbers.add(num)
    return frozenset(numbers)


def inventory_command(args: argparse.Namespace) -> int:
    repo = validate_repo(args.repo)
    open_issues = fetch_open_issues(repo, args.limit, args.open_issues_json)
    closed_issues, closed_trunc = fetch_closed_issues(
        repo, args.limit, args.closed_issues_json, since=args.since
    )
    open_prs, _ = fetch_prs(repo, "open", args.limit, args.open_prs_json)
    merged_prs, merged_trunc = fetch_prs(
        repo, "merged", args.limit, args.merged_prs_json, since=args.since
    )
    truncated: list[str] = []
    if closed_trunc:
        truncated.append("closed_issues")
    if merged_trunc:
        truncated.append("merged_prs")
    report = build_inventory(
        repo=repo,
        open_issues=open_issues,
        closed_issues=closed_issues,
        open_prs=open_prs,
        merged_prs=merged_prs,
        since=args.since,
        truncated=truncated,
    )
    if args.format == "json":
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=True) + "\n")
    else:
        sys.stdout.write(format_inventory_md(report))
    return 0


def check_labels_command(args: argparse.Namespace) -> int:
    repo = validate_repo(args.repo)
    deferred = parse_deferred_numbers(args.defer)
    open_issues = fetch_open_issues(repo, args.limit, args.issues_json)
    report = classify_labels(open_issues, deferred=deferred)
    if args.format == "json":
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=True) + "\n")
    else:
        sys.stdout.write(format_check_labels_text(report))
    return 0 if report["passed"] else 1


def check_roadmap_command(args: argparse.Namespace) -> int:
    repo = validate_repo(args.repo)
    body = fetch_roadmap_body(repo, args.roadmap_number, args.body_file)
    report = evaluate_roadmap(
        body=body,
        repo=repo,
        issues_fixture=args.issues_json,
        open_limit=args.limit,
    )
    if args.format == "json":
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=True) + "\n")
    else:
        sys.stdout.write(format_check_roadmap_text(report))
    return 0 if report["passed"] else 1


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deterministic inventory and label/roadmap checks for issue triage.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    inv = subparsers.add_parser(
        "inventory",
        help="emit open/closed issue and PR inventory for a triage run",
    )
    inv.add_argument("--repo", default=DEFAULT_REPO, help="OWNER/REPO (default: %(default)s)")
    inv.add_argument(
        "--since",
        help="filter updated open issues, closed issues, and merged PRs since YYYY-MM-DD",
    )
    inv.add_argument(
        "--limit",
        type=positive_int,
        default=DEFAULT_LIMIT,
        help="maximum items per gh list query (default: %(default)s)",
    )
    inv.add_argument(
        "--format",
        choices=("md", "json"),
        default="md",
        help="output format (default: %(default)s)",
    )
    inv.add_argument("--open-issues-json", type=Path, help="fixture JSON for open issues")
    inv.add_argument("--closed-issues-json", type=Path, help="fixture JSON for closed issues")
    inv.add_argument("--open-prs-json", type=Path, help="fixture JSON for open PRs")
    inv.add_argument("--merged-prs-json", type=Path, help="fixture JSON for merged PRs")
    inv.set_defaults(func=inventory_command)

    labels = subparsers.add_parser(
        "check-labels",
        help="verify open non-tracking issues have one track-* label and zero need-to-triage",
    )
    labels.add_argument("--repo", default=DEFAULT_REPO, help="OWNER/REPO (default: %(default)s)")
    labels.add_argument(
        "--limit",
        type=positive_int,
        default=DEFAULT_LIMIT,
        help="maximum open issues to fetch (default: %(default)s)",
    )
    labels.add_argument("--issues-json", type=Path, help="fixture JSON for issues")
    labels.add_argument(
        "--defer",
        action="append",
        metavar="NUMS",
        help="issue number(s) deferred by a bounded batch (repeatable or comma-separated)",
    )
    labels.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="output format (default: %(default)s)",
    )
    labels.set_defaults(func=check_labels_command)

    roadmap = subparsers.add_parser(
        "check-roadmap",
        help="verify roadmap #2 active lane lists contain only open, unique issues",
    )
    roadmap.add_argument("--repo", default=DEFAULT_REPO, help="OWNER/REPO (default: %(default)s)")
    roadmap.add_argument(
        "--roadmap-number",
        type=positive_int,
        default=DEFAULT_ROADMAP_NUMBER,
        help="roadmap issue number (default: %(default)s)",
    )
    roadmap.add_argument(
        "--body-file",
        type=Path,
        help="check a candidate roadmap body file instead of fetching live #2",
    )
    roadmap.add_argument("--issues-json", type=Path, help="fixture JSON of issues with states")
    roadmap.add_argument(
        "--limit",
        type=positive_int,
        default=DEFAULT_ROADMAP_OPEN_LIMIT,
        help="maximum open issues to fetch when checking live state (default: %(default)s)",
    )
    roadmap.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="output format (default: %(default)s)",
    )
    roadmap.set_defaults(func=check_roadmap_command)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    keep_console_printable()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except TriageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
