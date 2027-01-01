"""Exercise the PowerShell job-log recipe in ci-windows-step-logs.md (#1038).

The §5 snippet is read from the document and run with a fake ``gh`` first on
``PATH``, so the test covers the recipe text itself. The fixture log mirrors a
Windows ``Run changed test files`` step: ANSI codes, a script group before the
output, a folded skip count for one file, and skipped files from both the PR
diff and another file the merge ref brought in. The tests run on native Windows
where PowerShell is always present, and on other hosts when ``pwsh`` is.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from doc_sections import section
from forge_cli import install_forge_shim
from timing import LIVENESS_S

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs/development/ci-windows-step-logs.md"
HEAD_SHA = "0123456789abcdef0123456789abcdef01234567"
PR_NUMBER = "1038"
ESCAPE = "\x1b"
LOG_PREFIX = "2027-01-01T12:00:00.0000000Z "
PR_CHANGED = ["tests/test_alpha.py", "tests/test_beta.py"]
OUTSIDE_FILES = [
    "tests/test_gamma.py",
    "tests/test_kappa.py",
    "tests/test_omega.py",
    "tests/test_outside.py",
    "tests/test_zeta.py",
]

FAKE_GH = r"""
import json
import os
import sys
from pathlib import Path

state_dir = Path(os.environ["FAKE_GH_STATE"])
state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
args = sys.argv[1:]
with (state_dir / "calls.jsonl").open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")

REFUSAL = (
    "the response contains terminal escape sequences; "
    "pass --allow-escape-sequences to output it anyway\n"
)


def api_endpoint() -> str:
    for arg in args[1:]:
        if arg.startswith("repos/"):
            return arg
    return ""


if args[:2] == ["run", "list"]:
    print("101")
elif args[:2] == ["pr", "diff"]:
    for changed in state["changed"]:
        print(changed)
elif args[:1] == ["api"]:
    endpoint = api_endpoint()
    if endpoint.endswith("/logs"):
        mode = state["mode"]
        flagged = "--allow-escape-sequences" in args
        if mode == "old-gh" and flagged:
            sys.stderr.write("unknown flag: --allow-escape-sequences\nUsage: gh api\n")
            raise SystemExit(1)
        if mode == "refuse-stderr" and flagged:
            sys.stderr.write(REFUSAL)
            raise SystemExit(1)
        if mode == "refuse-stderr-success" and flagged:
            sys.stdout.buffer.write((state_dir / "windows.log").read_bytes())
            sys.stderr.write(REFUSAL)
            raise SystemExit(0)
        if mode == "refuse-stdout" and flagged:
            sys.stdout.write(REFUSAL)
            raise SystemExit(0)
        if mode == "empty-output" and flagged:
            raise SystemExit(0)
        if mode == "nonzero-log" and flagged:
            sys.stdout.buffer.write((state_dir / "windows.log").read_bytes())
            sys.stderr.write("HTTP 503: Service Unavailable\n")
            raise SystemExit(1)
        sys.stdout.buffer.write((state_dir / "windows.log").read_bytes())
    elif endpoint.endswith("/jobs"):
        print("202")
    elif endpoint.endswith("/202"):
        print("completed success")
    else:
        raise SystemExit(f"unexpected api endpoint {endpoint!r}")
else:
    raise SystemExit(f"unexpected gh args {args!r}")
"""


def _powershell() -> str | None:
    for name in ("pwsh", "powershell"):
        executable = shutil.which(name)
        if executable is not None:
            return executable
    return None


def _recipe() -> str:
    text = DOC.read_text(encoding="utf-8")
    body = section(text, "5. PowerShell equivalent", level=2)
    matches = list(
        re.finditer(r"^```powershell\n(.*?)\n```$", body, flags=re.MULTILINE | re.DOTALL)
    )
    assert len(matches) == 1, "expected one PowerShell recipe block in section 5"
    recipe = matches[0].group(1)
    assert isinstance(recipe, str)
    placeholders = {
        "$sha = '<head-sha>'": f"$sha = '{HEAD_SHA}'",
        "$pr = '<pr-number>'": f"$pr = '{PR_NUMBER}'",
    }
    for placeholder, value in placeholders.items():
        assert recipe.count(placeholder) == 1, placeholder
        recipe = recipe.replace(placeholder, value)
    return recipe


def _ansi(code: str, text: str) -> str:
    return f"{ESCAPE}[{code}m{text}{ESCAPE}[0m"


def _job_log() -> str:
    def line(text: str, color: str | None = None) -> str:
        body = _ansi(color, text) if color is not None else text
        return LOG_PREFIX + body

    lines = [
        line(r"SKIPPED [7] tests\test_before.py:1: before the step", "33;1"),
        line('##[group]Run changed_tests_file="$RUNNER_TEMP/changed-tests"', "36;1"),
        line('changed_tests_file="$RUNNER_TEMP/changed-tests"'),
        line('echo "No changed test files to run."'),
        line("##[endgroup]", "36;1"),
        line("================ 11 passed, 14 skipped in 2.3s ================", "32;1"),
        line(r"SKIPPED [2] tests\test_alpha.py:11: missing optional dependency", "33;1"),
        line(r"SKIPPED [3] tests\test_alpha.py:22: missing optional dependency", "33;1"),
        line(r"SKIPPED [2] tests\test_beta.py:33: opt-in", "33;1"),
        line(r"SKIPPED [2] tests\test_omega.py:44: platform gate", "33;1"),
        line(r"SKIPPED [1] tests\test_omega.py:55: platform gate", "33;1"),
        line(r"SKIPPED [1] tests\test_zeta.py:66: platform gate", "33;1"),
        line(r"SKIPPED [1] tests\test_gamma.py:77: platform gate", "33;1"),
        line(r"SKIPPED [1] tests\test_kappa.py:88: platform gate", "33;1"),
        line(r"SKIPPED [1] tests\test_outside.py:99: platform gate", "33;1"),
        line("##[group]Run uv run --locked pytest -n auto", "36;1"),
        line(r"SKIPPED [4] tests\test_leak.py:1: after the step", "33;1"),
        line("================ 1 failed, 4 skipped ================", "31;1"),
    ]
    return "\n".join(lines) + "\n"


def _run_recipe(tmp_path: Path, mode: str) -> tuple[subprocess.CompletedProcess[str], Path]:
    powershell = _powershell()
    if powershell is None:
        if os.name == "nt":
            pytest.fail("PowerShell is required to run the §5 recipe on Windows")
        pytest.skip("PowerShell (pwsh) is not installed")
    root = tmp_path / "recipe"
    bin_dir = root / "bin"
    state_dir = root / "state"
    temp_dir = root / "temp"
    for directory in (bin_dir, state_dir, temp_dir):
        directory.mkdir(parents=True)
    install_forge_shim(bin_dir, "gh", FAKE_GH)
    (state_dir / "state.json").write_text(
        json.dumps({"mode": mode, "changed": PR_CHANGED}), encoding="utf-8"
    )
    (state_dir / "windows.log").write_bytes(_job_log().encode("utf-8"))
    script = root / "recipe.ps1"
    script.write_text(_recipe(), encoding="utf-8")
    env = dict(os.environ)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    env["FAKE_GH_STATE"] = str(state_dir)
    env["PYTHONIOENCODING"] = "utf-8"
    env["TMPDIR"] = str(temp_dir)
    env["TEMP"] = str(temp_dir)
    env["TMP"] = str(temp_dir)
    result = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
        ],
        cwd=root,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=LIVENESS_S,
        check=False,
    )
    return result, state_dir


def _calls(state_dir: Path) -> list[list[str]]:
    path = state_dir / "calls.jsonl"
    if not path.is_file():
        return []
    calls: list[list[str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        parsed = json.loads(line)
        assert isinstance(parsed, list)
        calls.append([str(item) for item in parsed])
    return calls


def _log_calls(calls: list[list[str]]) -> list[list[str]]:
    return [call for call in calls if any(arg.endswith("/logs") for arg in call)]


def _assert_extraction(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert all(ESCAPE not in line for line in lines)
    expected_lines = [
        "================ 11 passed, 14 skipped in 2.3s ================",
        r"SKIPPED [2] tests\test_alpha.py:11: missing optional dependency",
        r"SKIPPED [3] tests\test_alpha.py:22: missing optional dependency",
        r"SKIPPED [2] tests\test_beta.py:33: opt-in",
        r"SKIPPED [2] tests\test_omega.py:44: platform gate",
        r"SKIPPED [1] tests\test_omega.py:55: platform gate",
        r"SKIPPED [1] tests\test_zeta.py:66: platform gate",
        r"SKIPPED [1] tests\test_gamma.py:77: platform gate",
        r"SKIPPED [1] tests\test_kappa.py:88: platform gate",
        r"SKIPPED [1] tests\test_outside.py:99: platform gate",
    ]
    for expected in expected_lines:
        assert any(line.endswith(expected) for line in lines), expected
    assert not any("test_before" in line for line in lines)
    assert not any("test_leak" in line for line in lines)

    table = [line for line in lines if re.fullmatch(r"\s*\d+ \S+\.py", line)]
    assert table == [
        "   5 tests/test_alpha.py",
        "   2 tests/test_beta.py",
        "   1 tests/test_gamma.py",
        "   1 tests/test_kappa.py",
        "   3 tests/test_omega.py",
        "   1 tests/test_outside.py",
        "   1 tests/test_zeta.py",
    ]

    heading = "skipped files not changed by this PR:"
    assert lines.count(heading) == 1
    outside_list = lines[lines.index(heading) + 1 :]
    assert outside_list == OUTSIDE_FILES


@pytest.mark.parametrize("mode", ["ok", "old-gh"])
def test_powershell_recipe_aggregates_folded_skips_and_lists_outside_files(
    tmp_path: Path, mode: str
) -> None:
    result, state_dir = _run_recipe(tmp_path, mode)
    _assert_extraction(result)

    calls = _calls(state_dir)
    fetch_calls = _log_calls(calls)
    if mode == "ok":
        assert len(fetch_calls) == 1
        assert "--allow-escape-sequences" in fetch_calls[0]
    else:
        assert len(fetch_calls) == 2
        assert "--allow-escape-sequences" in fetch_calls[0]
        assert "--allow-escape-sequences" not in fetch_calls[1]
    run_calls = [call for call in calls if call[:2] == ["run", "list"]]
    assert len(run_calls) == 1
    assert HEAD_SHA in run_calls[0]
    diff_calls = [call for call in calls if call[:2] == ["pr", "diff"]]
    assert len(diff_calls) == 1
    assert PR_NUMBER in diff_calls[0]


@pytest.mark.parametrize(
    ("mode", "expected_error"),
    [
        ("refuse-stderr", "the response contains terminal escape sequences"),
        ("refuse-stderr-success", "the response contains terminal escape sequences"),
        ("refuse-stdout", None),
        ("empty-output", None),
        ("nonzero-log", "HTTP 503: Service Unavailable"),
    ],
)
def test_powershell_recipe_rejects_a_fetched_log_it_cannot_trust(
    tmp_path: Path, mode: str, expected_error: str | None
) -> None:
    result, state_dir = _run_recipe(tmp_path, mode)
    combined = result.stdout + result.stderr
    assert result.returncode != 0, combined
    if expected_error is not None:
        assert expected_error in combined
    assert "SKIPPED [" not in result.stdout
    assert "tests/test_alpha.py" not in result.stdout

    fetch_calls = _log_calls(_calls(state_dir))
    assert len(fetch_calls) == 1
    assert "--allow-escape-sequences" in fetch_calls[0]
