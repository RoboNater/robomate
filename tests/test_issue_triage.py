"""Unit and subprocess tests for dev/issue-triage.py using offline fixtures and a fake ``gh``."""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from timing import LIVENESS_S

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "dev/issue-triage.py"
SPEC = importlib.util.spec_from_file_location("dev_issue_triage", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
TRIAGE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(TRIAGE)

# Serves ``gh issue list``, ``gh pr list``, and ``gh api repos/<repo>/issues/<N>``
# from local JSON state so subprocess tests exercise the real CLI path offline.
FAKE_GH = r"""
import json
import os
import sys
from pathlib import Path

state_dir = Path(os.environ["FAKE_GH_STATE"])
state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
args = sys.argv[1:]
with (state_dir / "calls.jsonl").open("a", encoding="utf-8") as log:
    log.write(json.dumps({"argv": args}) + "\n")


def fail(message: str, code: int = 2) -> None:
    sys.stderr.write(f"fake gh: {message}\n")
    raise SystemExit(code)


def write_json(payload: object) -> None:
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


if not args:
    fail("missing command")

if args[0] == "issue" and len(args) >= 2 and args[1] == "list":
    query_state = "open"
    for index, word in enumerate(args):
        if word == "--state" and index + 1 < len(args):
            query_state = args[index + 1]
    key = "open_issues" if query_state == "open" else "closed_issues"
    write_json(state.get(key, []))
elif args[0] == "pr" and len(args) >= 2 and args[1] == "list":
    query_state = "open"
    for index, word in enumerate(args):
        if word == "--state" and index + 1 < len(args):
            query_state = args[index + 1]
    key = "open_prs" if query_state == "open" else "merged_prs"
    write_json(state.get(key, []))
elif args[0] == "api" and len(args) >= 2:
    endpoint = args[1]
    responses = state.get("api", {})
    if endpoint not in responses:
        fail(f"HTTP 404 for {endpoint}", code=1)
    write_json(responses[endpoint])
else:
    fail(f"unsupported command {args!r}")
"""


class FakeGh:
    """A fake ``gh`` placed first on ``PATH`` (``.cmd`` shim on Windows)."""

    def __init__(self, root: Path, state: dict[str, Any]) -> None:
        self.root = root
        self.bin = root / "bin"
        self.state_dir = root / "gh-state"
        self.bin.mkdir()
        self.state_dir.mkdir()
        (self.state_dir / "state.json").write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8"
        )
        script = self.bin / "fake_gh.py"
        script.write_text(FAKE_GH, encoding="utf-8")
        if os.name == "nt":
            shim = self.bin / "gh.cmd"
            shim.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        else:
            shim = self.bin / "gh"
            shim.write_text(
                "#!/bin/sh\nexec " + shlex.join([sys.executable, str(script)]) + ' "$@"\n',
                encoding="utf-8",
            )
            shim.chmod(0o755)

    def environment(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env["PATH"] = str(self.bin) + os.pathsep + env.get("PATH", "")
        env["FAKE_GH_STATE"] = str(self.state_dir)
        env["PYTHONIOENCODING"] = "utf-8"
        if extra:
            env.update(extra)
        return env

    def calls(self) -> list[dict[str, Any]]:
        path = self.state_dir / "calls.jsonl"
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def run(
        self, *args: str, extra_env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=ROOT,
            env=self.environment(extra_env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=LIVENESS_S,
            check=False,
        )


def make_issue(
    number: int,
    title: str,
    labels: list[str],
    *,
    state: str = "OPEN",
    updated_at: str = "2026-12-20T12:00:00Z",
    closed_at: str | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "number": number,
        "title": title,
        "labels": [{"name": name} for name in labels],
        "state": state,
        "createdAt": "2026-12-01T00:00:00Z",
        "updatedAt": updated_at,
    }
    if closed_at is not None:
        record["closedAt"] = closed_at
    return record


def write_json_file(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


SAMPLE_ROADMAP = """\
Plan: docs/mvp-spec.md.

## Tracks and lanes
- **Track 1**: Lane 1: #101.
- **Lanes** (since 2026-11-13): Waits across lanes: #401 (4) after #201 (2). \
Order on 1: #101; #102. On 2: #201; #202. On 3: #301. \
On 4, the items that hold other work first: \
#401 (holds #402, #999; takes #403); #403 (feeds #401); #402. \
Out of the lanes: #999, #888.

## M3
- [ ] #401 Acceptance run (historically followed #50)
"""


def test_cli_help_exits_zero() -> None:
    for argv in (
        ("--help",),
        ("inventory", "--help"),
        ("check-labels", "--help"),
        ("check-roadmap", "--help"),
    ):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *argv],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=LIVENESS_S,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert "usage:" in result.stdout.lower()


def test_missing_gh_returns_nonzero_with_clear_error(tmp_path: Path) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    env = dict(os.environ)
    env["PATH"] = str(empty_bin)
    env["PYTHONIOENCODING"] = "utf-8"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "check-labels"],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=LIVENESS_S,
        check=False,
    )

    assert result.returncode == 1
    assert "gh was not found on PATH" in result.stderr


def test_run_gh_resolves_executable_via_shutil_which_and_passes_devnull(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolved = r"C:\Tools\gh.cmd" if os.name == "nt" else "/custom/bin/gh"
    captured: dict[str, Any] = {}

    def fake_which(name: str) -> str | None:
        assert name == "gh"
        return resolved

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, b"[]", b"")

    monkeypatch.setattr(TRIAGE.shutil, "which", fake_which)
    monkeypatch.setattr(TRIAGE.subprocess, "run", fake_run)

    result = TRIAGE.run_gh(["issue", "list"])

    assert result.returncode == 0
    assert captured["cmd"] == [resolved, "issue", "list"]
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL
    assert captured["kwargs"]["capture_output"] is True


def test_inventory_fixture_classification_and_since_filtering(tmp_path: Path) -> None:
    open_issues = [
        # All six tracking issues without track-* labels are excluded from missing_track.
        make_issue(2, "Roadmap", [], updated_at="2026-12-20T01:00:00Z"),
        make_issue(3, "Lessons", [], updated_at="2026-12-10T01:00:00Z"),
        make_issue(4, "Nits", [], updated_at="2026-12-10T01:00:00Z"),
        make_issue(69, "GitLab box", [], updated_at="2026-12-10T01:00:00Z"),
        make_issue(409, "Reservations", [], updated_at="2026-12-10T01:00:00Z"),
        make_issue(800, "Validation pilot", [], updated_at="2026-12-10T01:00:00Z"),
        # Regular triaged issue (old update).
        make_issue(101, "Triaged item", ["track-1-runs"], updated_at="2026-12-10T00:00:00Z"),
        # Untriaged: missing track label.
        make_issue(102, "Untriaged missing track", [], updated_at="2026-12-19T00:00:00Z"),
        # Untriaged: has track label AND need-to-triage.
        make_issue(
            103,
            "Needs re-triage",
            ["track-2-mvp", "need-to-triage"],
            updated_at="2026-12-21T08:00:00Z",
        ),
        # Multi-track issue.
        make_issue(
            104,
            "Two tracks",
            ["track-3-operator", "track-4-dev-speed"],
            updated_at="2026-12-18T23:59:59Z",
        ),
    ]
    closed_issues = [
        make_issue(
            90,
            "Closed earlier",
            ["track-1-runs"],
            state="CLOSED",
            closed_at="2026-12-18T12:00:00Z",
        ),
        make_issue(
            91,
            "Closed on window",
            ["track-2-mvp"],
            state="CLOSED",
            closed_at="2026-12-19T00:00:00Z",
        ),
    ]
    open_prs = [
        {
            "number": 500,
            "title": "Draft PR",
            "isDraft": True,
            "updatedAt": "2026-12-20T00:00:00Z",
            "headRefName": "feat/draft",
            "author": {"login": "octocat"},
            "state": "OPEN",
        }
    ]
    merged_prs = [
        {
            "number": 490,
            "title": "Old merge",
            "mergedAt": "2026-12-15T10:00:00Z",
            "headRefName": "fix/old",
            "author": {"login": "RoboNater"},
            "state": "MERGED",
        },
        {
            "number": 495,
            "title": "Recent merge",
            "mergedAt": "2026-12-20T15:00:00Z",
            "headRefName": "fix/recent",
            "author": {"login": "RoboNater"},
            "state": "MERGED",
        },
    ]

    open_path = write_json_file(tmp_path / "open.json", open_issues)
    closed_path = write_json_file(tmp_path / "closed.json", closed_issues)
    open_prs_path = write_json_file(tmp_path / "open-prs.json", open_prs)
    merged_prs_path = write_json_file(tmp_path / "merged-prs.json", merged_prs)

    common = (
        "inventory",
        "--since",
        "2026-12-19",
        "--open-issues-json",
        str(open_path),
        "--closed-issues-json",
        str(closed_path),
        "--open-prs-json",
        str(open_prs_path),
        "--merged-prs-json",
        str(merged_prs_path),
    )

    json_res = subprocess.run(
        [sys.executable, str(SCRIPT), *common, "--format", "json"],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=LIVENESS_S,
        check=False,
    )
    assert json_res.returncode == 0, json_res.stderr
    payload = json.loads(json_res.stdout)

    assert payload["tracking_open"] == [2, 3, 4, 69, 409, 800]
    assert [i["number"] for i in payload["missing_track"]] == [102]
    assert [i["number"] for i in payload["need_to_triage"]] == [103]
    assert [i["number"] for i in payload["untriaged"]] == [102, 103]
    assert [i["number"] for i in payload["multi_track"]] == [104]
    assert [i["number"] for i in payload["updated_since"]] == [2, 102, 103]
    assert [i["number"] for i in payload["closed_since"]] == [91]
    assert [p["number"] for p in payload["open_prs"]] == [500]
    assert [p["number"] for p in payload["merged_prs_since"]] == [495]
    assert payload["track_counts"] == {
        "track-1-runs": 1,
        "track-2-mvp": 1,
        "track-3-operator": 1,
        "track-4-dev-speed": 1,
        "track-5-other": 0,
        "track-6-rbm-bench": 0,
    }

    md_res = subprocess.run(
        [sys.executable, str(SCRIPT), *common, "--format", "md"],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=LIVENESS_S,
        check=False,
    )
    assert md_res.returncode == 0, md_res.stderr
    assert "# Issue Triage Inventory — RoboNater/robomate" in md_res.stdout
    assert "## Untriaged open issues (2)" in md_res.stdout
    assert "#102 — Untriaged missing track" in md_res.stdout
    assert "#103 — Needs re-triage" in md_res.stdout
    assert "## Multi-track open issues (1)" in md_res.stdout
    assert "PR #500 [draft] — Draft PR (@octocat)" in md_res.stdout
    assert "PR #495 — Recent merge" in md_res.stdout
    assert "PR #490" not in md_res.stdout


def test_inventory_via_fake_gh_subprocess(tmp_path: Path) -> None:
    gh = FakeGh(
        tmp_path,
        {
            "open_issues": [
                make_issue(2, "Roadmap", []),
                make_issue(200, "Fresh issue", [], updated_at="2026-12-22T00:00:00Z"),
            ],
            "closed_issues": [],
            "open_prs": [],
            "merged_prs": [],
        },
    )

    result = gh.run("inventory", "--since", "2026-12-20", "--format", "json")

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert [i["number"] for i in payload["untriaged"]] == [200]
    assert len(gh.calls()) == 4


def test_check_labels_passes_on_clean_fixture(tmp_path: Path) -> None:
    issues = [
        make_issue(2, "Roadmap", []),
        make_issue(3, "Lessons", []),
        make_issue(4, "Nits", []),
        make_issue(69, "GitLab", []),
        make_issue(409, "Reservations", []),
        make_issue(800, "Pilot", []),
        make_issue(101, "Runs fix", ["track-1-runs"]),
        make_issue(102, "MVP step", ["track-2-mvp", "operator-run"]),
        make_issue(103, "Bench", ["track-6-rbm-bench", "post-mvp"]),
        # Closed issue without track label must be ignored by check-labels.
        make_issue(55, "Closed legacy", ["need-to-triage"], state="CLOSED"),
    ]
    fixture = write_json_file(tmp_path / "issues.json", issues)

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "check-labels",
            "--issues-json",
            str(fixture),
            "--format",
            "json",
        ],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=LIVENESS_S,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["passed"] is True
    assert payload["tracking_excluded"] == [2, 3, 4, 69, 409, 800]
    assert payload["missing_track"] == []
    assert payload["multi_track"] == []
    assert payload["need_to_triage"] == []


@pytest.mark.parametrize(
    ("bad_issue", "expected_key", "expected_text"),
    [
        (make_issue(301, "No track", []), "missing_track", "Missing track-* label"),
        (
            make_issue(302, "Two tracks", ["track-1-runs", "track-2-mvp"]),
            "multi_track",
            "Multiple track-* labels",
        ),
        (
            make_issue(303, "Unknown track", ["track-9-future"]),
            "unknown_track",
            "Unknown track-* label",
        ),
        (
            make_issue(304, "Still untriaged", ["track-3-operator", "need-to-triage"]),
            "need_to_triage",
            "Lingering need-to-triage label",
        ),
        (
            make_issue(2, "Tracking issue with intake label", ["need-to-triage"]),
            "need_to_triage",
            "Lingering need-to-triage label",
        ),
    ],
)
def test_check_labels_fails_on_invalid_issues(
    tmp_path: Path,
    bad_issue: dict[str, Any],
    expected_key: str,
    expected_text: str,
) -> None:
    issues = [make_issue(101, "Valid", ["track-1-runs"]), bad_issue]
    fixture = write_json_file(tmp_path / "issues.json", issues)

    json_res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "check-labels",
            "--issues-json",
            str(fixture),
            "--format",
            "json",
        ],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=LIVENESS_S,
        check=False,
    )
    assert json_res.returncode == 1
    payload = json.loads(json_res.stdout)
    assert payload["passed"] is False
    assert [item["number"] for item in payload[expected_key]] == [bad_issue["number"]]

    text_res = subprocess.run(
        [sys.executable, str(SCRIPT), "check-labels", "--issues-json", str(fixture)],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=LIVENESS_S,
        check=False,
    )
    assert text_res.returncode == 1
    assert "check-labels: FAIL" in text_res.stdout
    assert expected_text in text_res.stdout
    assert f"#{bad_issue['number']}" in text_res.stdout


def test_check_labels_via_fake_gh_subprocess(tmp_path: Path) -> None:
    gh = FakeGh(
        tmp_path,
        {
            "open_issues": [
                make_issue(2, "Roadmap", []),
                make_issue(101, "Clean", ["track-4-dev-speed"]),
            ]
        },
    )

    result = gh.run("check-labels")

    assert result.returncode == 0, result.stderr
    assert "check-labels: PASS" in result.stdout
    assert len(gh.calls()) == 1


def test_check_roadmap_passes_when_all_active_lane_issues_are_open(tmp_path: Path) -> None:
    body_path = tmp_path / "roadmap.md"
    body_path.write_text(SAMPLE_ROADMAP, encoding="utf-8")
    # Note: #999 is closed in "Out of the lanes:" and parenthetical "(holds #402, #999)",
    # and #50 is closed in historical milestone prose; neither is an active lane entry.
    issues = [
        make_issue(101, "L1-a", ["track-1-runs"]),
        make_issue(102, "L1-b", ["track-1-runs"]),
        make_issue(201, "L2-a", ["track-2-mvp"]),
        make_issue(202, "L2-b", ["track-2-mvp"]),
        make_issue(301, "L3-a", ["track-3-operator"]),
        make_issue(401, "L4-a", ["track-2-mvp"]),
        make_issue(402, "L4-b", ["track-2-mvp"]),
        make_issue(403, "L4-c", ["track-2-mvp"]),
        make_issue(999, "Out of lanes closed", ["track-5-other"], state="CLOSED"),
        make_issue(50, "Historical closed", ["track-1-runs"], state="CLOSED"),
    ]
    fixture = write_json_file(tmp_path / "issues.json", issues)

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "check-roadmap",
            "--body-file",
            str(body_path),
            "--issues-json",
            str(fixture),
            "--format",
            "json",
        ],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=LIVENESS_S,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["passed"] is True
    assert payload["lanes"] == {
        "1": [101, 102],
        "2": [201, 202],
        "3": [301],
        "4": [401, 403, 402],
    }
    assert payload["closed_or_missing"] == []
    assert payload["duplicates"] == []


@pytest.mark.parametrize(
    ("lane", "closed_number"),
    [(1, 102), (2, 201), (3, 301), (4, 403)],
)
def test_check_roadmap_fails_when_closed_issue_in_active_lane(
    tmp_path: Path, lane: int, closed_number: int
) -> None:
    body_path = tmp_path / "roadmap.md"
    body_path.write_text(SAMPLE_ROADMAP, encoding="utf-8")
    issues = [
        make_issue(
            num,
            f"Issue {num}",
            ["track-1-runs"],
            state="CLOSED" if num == closed_number else "OPEN",
        )
        for num in (101, 102, 201, 202, 301, 401, 402, 403)
    ]
    fixture = write_json_file(tmp_path / "issues.json", issues)

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "check-roadmap",
            "--body-file",
            str(body_path),
            "--issues-json",
            str(fixture),
        ],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=LIVENESS_S,
        check=False,
    )

    assert result.returncode == 1
    assert "check-roadmap: FAIL" in result.stdout
    assert f"Lane {lane}: #{closed_number} [CLOSED]" in result.stdout


def test_check_roadmap_fails_on_duplicate_issues(tmp_path: Path) -> None:
    dup_roadmap = (
        "- **Lanes**: Order on 1: #101; #102. On 2: #102; #201. "
        "On 3: #301; #301. On 4: #401. Out of the lanes: #999.\n"
    )
    body_path = tmp_path / "roadmap.md"
    body_path.write_text(dup_roadmap, encoding="utf-8")
    issues = [
        make_issue(num, f"Issue {num}", ["track-1-runs"]) for num in (101, 102, 201, 301, 401)
    ]
    fixture = write_json_file(tmp_path / "issues.json", issues)

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "check-roadmap",
            "--body-file",
            str(body_path),
            "--issues-json",
            str(fixture),
            "--format",
            "json",
        ],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=LIVENESS_S,
        check=False,
    )

    assert result.returncode == 1
    payload = json.loads(result.stdout)
    assert payload["passed"] is False
    assert payload["duplicates"] == [
        {"number": 102, "lanes": [1, 2]},
        {"number": 301, "lanes": [3, 3]},
    ]


@pytest.mark.parametrize(
    ("bad_body", "expected_error"),
    [
        ("## No lanes line here\n", "no '- **Lanes**' line"),
        (
            "- **Lanes**: Order on 1: #101. On 2: #201. On 4: #401.\n",
            "missing active marker for lane 3",
        ),
        (
            "- **Lanes**: On 2: #201. Order on 1: #101. On 3: #301. On 4: #401.\n",
            "missing active marker for lane 2",
        ),
    ],
)
def test_check_roadmap_fails_on_malformed_roadmap(
    tmp_path: Path, bad_body: str, expected_error: str
) -> None:
    body_path = tmp_path / "bad.md"
    body_path.write_text(bad_body, encoding="utf-8")
    fixture = write_json_file(tmp_path / "issues.json", [])

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "check-roadmap",
            "--body-file",
            str(body_path),
            "--issues-json",
            str(fixture),
        ],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=LIVENESS_S,
        check=False,
    )

    assert result.returncode == 1
    assert expected_error in result.stderr


def test_check_roadmap_live_gh_via_fake_gh(tmp_path: Path) -> None:
    open_issues = [
        make_issue(num, f"Open {num}", ["track-1-runs"])
        for num in (101, 102, 201, 202, 301, 401, 402)
    ]
    gh = FakeGh(
        tmp_path,
        {
            "open_issues": open_issues,
            "api": {
                "repos/RoboNater/robomate/issues/2": {"body": SAMPLE_ROADMAP},
                "repos/RoboNater/robomate/issues/403": {
                    "state": "closed",
                    "title": "Already finished",
                },
            },
        },
    )

    result = gh.run("check-roadmap")

    assert result.returncode == 1
    assert "Lane 4: #403 [CLOSED] Already finished" in result.stdout
    called = [call["argv"] for call in gh.calls()]
    assert ["api", "repos/RoboNater/robomate/issues/2"] in called
    assert ["api", "repos/RoboNater/robomate/issues/403"] in called


def test_cp1252_console_output_escapes_unicode(tmp_path: Path) -> None:
    issues = [
        make_issue(101, "Arrow \u2192 em-dash \u2014 macron \u0101", []),
    ]
    fixture = write_json_file(tmp_path / "issues.json", issues)
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp1252:strict"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "check-labels", "--issues-json", str(fixture)],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=LIVENESS_S,
        check=False,
    )

    assert result.returncode == 1
    decoded = result.stdout.decode("cp1252")
    assert "check-labels: FAIL" in decoded
    assert "#101" in decoded
    assert result.stderr == b""
