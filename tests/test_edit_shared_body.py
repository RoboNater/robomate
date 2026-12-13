"""End-to-end tests for dev/edit-shared-body.py against a fake ``gh`` on PATH."""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest
from timing import LIVENESS_S

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "dev/edit-shared-body.py"
SPEC = importlib.util.spec_from_file_location("dev_edit_shared_body", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
EDIT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(EDIT)

PLAN_LINE = "plan "

# Serves the body as `gh api` JSON and records PATCH payloads, so the tests
# exercise the script's real subprocess path. A queue of bodies answers
# successive GETs, which reproduces a stale snapshot.
FAKE_GH = r"""
import json
import os
import sys
from pathlib import Path

state_dir = Path(os.environ["FAKE_GH_STATE"])
state_file = state_dir / "state.json"
state = json.loads(state_file.read_text(encoding="utf-8"))
args = sys.argv[1:]
with (state_dir / "calls.jsonl").open("a", encoding="utf-8") as log:
    log.write(json.dumps({"argv": args, "cwd": os.getcwd()}) + "\n")


def fail(message):
    sys.stderr.write("fake gh: " + message + "\n")
    raise SystemExit(2)


if not args or args[0] != "api":
    fail("unsupported command " + repr(args))

method = "GET"
input_path = None
positional = []
index = 1
while index < len(args):
    word = args[index]
    if word in ("--method", "-X"):
        method = args[index + 1]
        index += 2
    elif word == "--input":
        input_path = args[index + 1]
        index += 2
    elif word.startswith("-"):
        index += 1
    else:
        positional.append(word)
        index += 1
if not positional:
    fail("missing endpoint")
endpoint = positional[-1]

if method.upper() == "GET":
    queue = state.setdefault("queue", [])
    body = queue.pop(0) if queue else state.get("body")
    state_file.write_text(json.dumps(state), encoding="utf-8")
else:
    if input_path is None:
        fail("PATCH without --input")
    payload_path = Path(input_path)
    payload = json.loads(payload_path.read_bytes().decode("utf-8"))
    writes = state_dir / "writes"
    writes.mkdir(exist_ok=True)
    (writes / f"{len(list(writes.iterdir())):04d}.json").write_bytes(payload_path.read_bytes())
    state["body"] = payload["body"]
    state["queue"] = []
    state_file.write_text(json.dumps(state), encoding="utf-8")
    body = payload["body"]

record = {"endpoint": endpoint, "body": body}
sys.stdout.buffer.write(json.dumps(record, ensure_ascii=False).encode("utf-8"))
"""


class FakeGh:
    """A fake ``gh`` first on PATH with a mutable body and a GET queue."""

    def __init__(self, root: Path, body: str | None) -> None:
        self.root = root
        self.bin = root / "bin"
        self.state_dir = root / "gh-state"
        self.bin.mkdir()
        self.state_dir.mkdir()
        self.set_body(body)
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

    def set_body(self, body: str | None) -> None:
        (self.state_dir / "state.json").write_text(json.dumps({"body": body}), encoding="utf-8")

    def queue_body(self, body: str) -> None:
        state = json.loads((self.state_dir / "state.json").read_text(encoding="utf-8"))
        state.setdefault("queue", []).append(body)
        (self.state_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")

    @property
    def body(self) -> str | None:
        state = json.loads((self.state_dir / "state.json").read_text(encoding="utf-8"))
        body = state.get("body")
        return body if isinstance(body, str) else None

    def environment(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PATH"] = str(self.bin) + os.pathsep + env.get("PATH", "")
        env["FAKE_GH_STATE"] = str(self.state_dir)
        env["PYTHONIOENCODING"] = "utf-8"
        return env

    def calls(self) -> list[dict[str, Any]]:
        path = self.state_dir / "calls.jsonl"
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def written_bodies(self) -> list[str]:
        directory = self.state_dir / "writes"
        if not directory.is_dir():
            return []
        bodies = []
        for path in sorted(directory.iterdir()):
            bodies.append(json.loads(path.read_text(encoding="utf-8"))["body"])
        return bodies

    def patched(self) -> bool:
        return any("--method" in call["argv"] for call in self.calls())

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=ROOT,
            env=self.environment(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=LIVENESS_S,
            check=False,
        )


def write_text(path: Path, text: str) -> Path:
    path.write_bytes(text.encode("utf-8"))
    return path


def plan(
    gh: FakeGh,
    tmp_path: Path,
    old: str,
    new: str,
    *,
    max_changed_lines: int = 4,
    kind: str = "issue",
    number: int = 409,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    old_file = write_text(tmp_path / "old.md", old)
    new_file = write_text(tmp_path / "new.md", new)
    plan_dir = tmp_path / "plan"
    result = gh.run(
        "plan",
        "--repo",
        "RoboNater/robomate",
        "--number",
        str(number),
        "--kind",
        kind,
        "--old-file",
        str(old_file),
        "--new-file",
        str(new_file),
        "--max-changed-lines",
        str(max_changed_lines),
        "--plan-dir",
        str(plan_dir),
    )
    return result, plan_dir


def test_plan_fetches_builds_and_prints_the_diff_without_writing(tmp_path: Path) -> None:
    body = "intro\nv28 reserved for #N (in progress); next is v29\noutro\n\n"
    old = "v28 reserved for #N (in progress); next is v29"
    new = "v28 reserved for #N (shipped for #885, PR #900); next is v29"
    gh = FakeGh(tmp_path, body)

    result, plan_dir = plan(gh, tmp_path, old, new)

    assert result.returncode == 0, result.stderr
    assert f"plan {plan_dir}" in result.stdout
    assert "Changed lines: 2 (maximum 4)" in result.stdout
    assert "+v28 reserved for #N (shipped for #885, PR #900); next is v29" in result.stdout
    assert (plan_dir / "snapshot.md").read_bytes() == body.encode("utf-8")
    assert (plan_dir / "body.md").read_bytes() == body.replace(old, new).encode("utf-8")
    assert gh.written_bodies() == []
    assert not gh.patched()


def test_apply_writes_the_exact_bytes_and_verifies(tmp_path: Path) -> None:
    body = "intro \u2014 dash\r\nv1 reserved\r\nlast line\r\n\r\n"
    old = "v1 reserved"
    new = "v1 reserved \u2713"
    expected = body.replace(old, new)
    gh = FakeGh(tmp_path, body)
    plan_result, plan_dir = plan(gh, tmp_path, old, new)
    assert plan_result.returncode == 0, plan_result.stderr

    result = gh.run("apply", "--plan-dir", str(plan_dir))

    assert result.returncode == 0, result.stderr
    assert gh.written_bodies() == [expected]
    assert gh.body == expected
    assert "verification diff (snapshot to live):" in result.stdout
    assert "+v1 reserved \u2713" in result.stdout
    assert "verified repos/RoboNater/robomate/issues/409" in result.stdout
    payload = (plan_dir / "payload.json").read_bytes()
    assert json.loads(payload.decode("utf-8"))["body"].encode("utf-8") == expected.encode("utf-8")


@pytest.mark.parametrize(
    ("body", "old", "detail"),
    [
        ("one\ntwo\n", "absent", "occurs 0 times"),
        ("dup\ndup\n", "dup", "occurs 2 times"),
        ("banana", "ana", "occurs 2 times"),
    ],
)
def test_plan_refuses_a_missing_or_duplicated_anchor(
    tmp_path: Path, body: str, old: str, detail: str
) -> None:
    gh = FakeGh(tmp_path, body)

    result, plan_dir = plan(gh, tmp_path, old, "replacement")

    assert result.returncode == 1
    assert detail in result.stderr
    assert (plan_dir / "snapshot.md").read_bytes() == body.encode("utf-8")
    assert gh.written_bodies() == []


@pytest.mark.parametrize("where", ["snapshot", "replacement"])
def test_plan_refuses_a_bom(tmp_path: Path, where: str) -> None:
    body = "\ufeffintro\nanchor\n" if where == "snapshot" else "intro\nanchor\n"
    new = "\ufeffreplacement" if where == "replacement" else "replacement"
    gh = FakeGh(tmp_path, body)

    result, _ = plan(gh, tmp_path, "anchor", new)

    assert result.returncode == 1
    assert "U+FEFF" in result.stderr
    assert gh.written_bodies() == []


def test_plan_refuses_more_changed_lines_than_reviewed(tmp_path: Path) -> None:
    gh = FakeGh(tmp_path, "a\nb\nc\n")

    result, _ = plan(gh, tmp_path, "a\nb\nc", "A\nB\nC", max_changed_lines=2)

    assert result.returncode == 1
    assert "changed lines 6 exceed --max-changed-lines 2" in result.stderr
    assert gh.written_bodies() == []


def test_apply_refuses_a_stale_snapshot(tmp_path: Path) -> None:
    body = "alpha\nbeta\n"
    gh = FakeGh(tmp_path, body)
    plan_result, plan_dir = plan(gh, tmp_path, "beta", "gamma")
    assert plan_result.returncode == 0, plan_result.stderr
    edited = "alpha\nedited by someone else\ngamma\n"
    gh.queue_body(edited)

    result = gh.run("apply", "--plan-dir", str(plan_dir))

    assert result.returncode == 1
    assert "stale snapshot" in result.stderr
    assert (plan_dir / "fresh.md").read_bytes() == edited.encode("utf-8")
    assert gh.written_bodies() == []
    assert gh.body == body


def test_apply_refuses_a_tampered_candidate(tmp_path: Path) -> None:
    gh = FakeGh(tmp_path, "alpha\nbeta\n")
    plan_result, plan_dir = plan(gh, tmp_path, "beta", "gamma")
    assert plan_result.returncode == 0, plan_result.stderr
    (plan_dir / "body.md").write_bytes(b"tampered\n")

    result = gh.run("apply", "--plan-dir", str(plan_dir))

    assert result.returncode == 1
    assert "differs from the anchored replacement" in result.stderr
    assert gh.written_bodies() == []


def test_diffs_show_separate_records_when_the_body_lacks_a_final_newline(
    tmp_path: Path,
) -> None:
    gh = FakeGh(tmp_path, "old")

    plan_result, plan_dir = plan(gh, tmp_path, "old", "new")
    assert plan_result.returncode == 0, plan_result.stderr
    assert "-old\n+new" in plan_result.stdout
    assert "-old+new" not in plan_result.stdout

    result = gh.run("apply", "--plan-dir", str(plan_dir))

    assert result.returncode == 0, result.stderr
    assert "-old\n+new" in result.stdout
    assert "-old+new" not in result.stdout
    assert gh.written_bodies() == ["new"]
    assert gh.body == "new"


def test_apply_finishes_output_before_the_final_fetch_and_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A body change made while the review diff prints is seen by the final fetch."""
    store = {"body": "old\n"}
    patches: list[str] = []
    monkeypatch.setattr(EDIT, "fetch_body", lambda endpoint: store["body"].encode("utf-8"))

    def patch(endpoint: str, payload_path: Path) -> None:
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
        patches.append(payload["body"])
        store["body"] = payload["body"]

    monkeypatch.setattr(EDIT, "patch_body", patch)
    old_file = write_text(tmp_path / "old.md", "old")
    new_file = write_text(tmp_path / "new.md", "new")
    plan_dir = tmp_path / "plan"
    plan_args = Namespace(
        repo="RoboNater/robomate",
        number=985,
        kind="issue",
        old_file=old_file,
        new_file=new_file,
        max_changed_lines=2,
        plan_dir=plan_dir,
    )
    assert EDIT.plan_command(plan_args) == 0

    def concurrent_edit(diff: str) -> None:
        store["body"] = "another editor\n"

    monkeypatch.setattr(EDIT, "print_diff", concurrent_edit)

    with pytest.raises(EDIT.EditError, match="stale snapshot"):
        EDIT.apply_command(Namespace(plan_dir=plan_dir))

    assert patches == []
    assert store["body"] == "another editor\n"


def test_plan_defaults_to_a_new_temporary_directory(tmp_path: Path) -> None:
    gh = FakeGh(tmp_path, "anchor\n")
    old_file = write_text(tmp_path / "old.md", "anchor")
    new_file = write_text(tmp_path / "new.md", "replacement")

    result = gh.run(
        "plan",
        "--repo",
        "RoboNater/robomate",
        "--number",
        "409",
        "--old-file",
        str(old_file),
        "--new-file",
        str(new_file),
        "--max-changed-lines",
        "2",
    )

    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line.startswith(PLAN_LINE)]
    assert lines
    plan_dir = Path(lines[0].removeprefix(PLAN_LINE))
    try:
        assert plan_dir.name.startswith("robomate-body-")
        assert plan_dir != tmp_path
        assert (plan_dir / "snapshot.md").read_bytes() == b"anchor\n"
    finally:
        shutil.rmtree(plan_dir, ignore_errors=True)


def test_pull_request_bodies_are_read_through_issues_and_written_through_pulls() -> None:
    assert EDIT.endpoints("RoboNater/robomate", 12, "pr") == (
        "repos/RoboNater/robomate/issues/12",
        "repos/RoboNater/robomate/pulls/12",
    )


def test_check_refuses_non_ascii_damage_outside_the_replacement() -> None:
    snapshot = "caf\u00e9\nold\n".encode("utf-8")
    damaged = "caf\u00c3\u00a9\nold\n".encode("utf-8")

    with pytest.raises(EDIT.EditError, match="non-ASCII change outside the replacement"):
        EDIT.check(snapshot, damaged, b"", 10)


def test_check_permits_non_ascii_inside_the_replacement() -> None:
    replacement = "caf\u00e9 \u2713"
    changed, diff = EDIT.check(b"old\n", (replacement + "\n").encode(), replacement.encode(), 2)

    assert changed == 2
    assert "caf\u00e9 \u2713" in diff


def test_help_runs() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=LIVENESS_S,
        check=False,
    )

    assert result.returncode == 0
    assert "plan" in result.stdout
    assert "apply" in result.stdout
