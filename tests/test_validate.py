"""dev/validate.py runs the AGENTS.md steps in order, one log per step."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import stat
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("dev_validate", ROOT / "dev/validate.py")
assert SPEC is not None and SPEC.loader is not None
VALIDATE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VALIDATE)


def stub(code: str) -> tuple[str, ...]:
    return (sys.executable, "-c", code)


def marker_step(directory: Path, name: str) -> tuple[str, tuple[tuple[str, ...], ...]]:
    code = (
        "from pathlib import Path; "
        f"Path({str(directory / name)!r}).write_text('ran', encoding='utf-8')"
    )
    return name, (stub(code),)


def log_path(output: str, step: str) -> Path:
    match = re.search(rf"^{re.escape(step)} exit \d+ log (.+)$", output, re.MULTILINE)
    assert match is not None, output
    return Path(match.group(1))


def agents_validation_commands() -> list[tuple[str, ...]]:
    lines = (ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines()
    start = lines.index("## Validation")
    commands: list[tuple[str, ...]] = []
    fence = False
    for line in lines[start + 1 :]:
        if line.startswith("```"):
            if fence:
                break
            fence = True
            continue
        if fence and line.strip():
            commands.extend(tuple(shlex.split(part)) for part in line.split("&&"))
    assert fence, "the Validation section has no shell block"
    return commands


def test_a_failing_step_exits_nonzero_names_the_step_and_prints_the_log_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    later = tmp_path / "later-ran.txt"
    steps = (
        ("passes", (stub("print('pass-detail')"),)),
        ("stubbed-fail", (stub("print('fail-detail'); raise SystemExit(3)"),)),
        (
            "later",
            (
                stub(
                    "from pathlib import Path; "
                    f"Path({str(later)!r}).write_text('ran', encoding='utf-8')"
                ),
            ),
        ),
    )
    monkeypatch.setattr(VALIDATE, "STEPS", steps)

    code = VALIDATE.main([])
    output = capsys.readouterr().out

    assert code == 3
    assert "passes exit 0 log " in output
    assert "stubbed-fail exit 3 log " in output
    assert "fail-detail" in output
    assert not later.exists()
    log = log_path(output, "stubbed-fail")
    assert log.read_text(encoding="utf-8").splitlines()[-1] == "fail-detail"
    assert log.parent.name.startswith("robomate-validate-")


def test_every_passing_step_reports_zero_and_keeps_its_own_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    steps = (
        ("alpha", (stub("print('alpha-output')"),)),
        ("beta", (stub("print('beta-output')"),)),
    )
    monkeypatch.setattr(VALIDATE, "STEPS", steps)

    code = VALIDATE.main([])
    output = capsys.readouterr().out

    assert code == 0
    alpha = log_path(output, "alpha")
    beta = log_path(output, "beta")
    assert alpha.parent == beta.parent
    assert "alpha-output" in alpha.read_text(encoding="utf-8")
    assert "beta-output" in beta.read_text(encoding="utf-8")


def test_steps_run_as_if_from_the_callers_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    activation = tmp_path / "activation"
    bin_name = "Scripts" if os.name == "nt" else "bin"
    (activation / bin_name).mkdir(parents=True)
    observed = tmp_path / "environment.json"
    monkeypatch.setenv("UV_RUN_RECURSION_DEPTH", "2")
    monkeypatch.setenv("VIRTUAL_ENV", str(activation))
    monkeypatch.setenv("PATH", str(activation / bin_name) + os.pathsep + os.environ["PATH"])
    code = (
        "import json, os; "
        f"open({str(observed)!r}, 'w', encoding='utf-8').write(json.dumps({{"
        "'depth': os.environ.get('UV_RUN_RECURSION_DEPTH'), "
        "'venv': os.environ.get('VIRTUAL_ENV'), "
        "'path': os.environ.get('PATH')}))"
    )
    steps = (("environment", (stub(code),)),)
    monkeypatch.setattr(VALIDATE, "STEPS", steps)

    assert VALIDATE.main([]) == 0

    seen = json.loads(observed.read_text(encoding="utf-8"))
    entries = [
        os.path.normcase(os.path.realpath(entry)) for entry in seen["path"].split(os.pathsep)
    ]
    bin_dir = os.path.normcase(os.path.realpath(activation / bin_name))
    assert (seen["depth"], seen["venv"], bin_dir in entries) == (None, None, False), seen


def test_only_runs_the_named_steps_in_step_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps = tuple(marker_step(tmp_path, name) for name in ("alpha", "beta", "gamma"))
    monkeypatch.setattr(VALIDATE, "STEPS", steps)

    assert VALIDATE.main(["--only", "beta", "--only", "alpha"]) == 0

    assert (tmp_path / "alpha").exists()
    assert (tmp_path / "beta").exists()
    assert not (tmp_path / "gamma").exists()


def test_skip_omits_the_named_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steps = tuple(marker_step(tmp_path, name) for name in ("alpha", "beta", "gamma"))
    monkeypatch.setattr(VALIDATE, "STEPS", steps)

    assert VALIDATE.main(["--skip", "beta"]) == 0

    assert (tmp_path / "alpha").exists()
    assert not (tmp_path / "beta").exists()
    assert (tmp_path / "gamma").exists()


def test_log_directory_uses_agent_dir_mode_under_gettempdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#1039: the log directory is created with Path.mkdir(mode=agent_dir_mode())."""
    calls: list[tuple[Path, int]] = []
    original_mkdir = Path.mkdir

    def record_mkdir(
        path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False
    ) -> None:
        calls.append((path, mode))
        original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(VALIDATE, "STEPS", (("alpha", (stub("print('alpha-output')"),)),))
    monkeypatch.setattr(VALIDATE, "agent_dir_mode", lambda: 0o755)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(Path, "mkdir", record_mkdir)

    assert VALIDATE.main([]) == 0

    directory = log_path(capsys.readouterr().out, "alpha").parent
    assert directory.parent == tmp_path
    assert directory.name.startswith("robomate-validate-")
    assert calls == [(directory, 0o755)]


def test_log_directory_mode_is_private_on_posix_and_inherited_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#1039: real agent_dir_mode() keeps 0o700 on POSIX, inherited ACLs on Windows."""
    monkeypatch.setattr(VALIDATE, "STEPS", (("alpha", (stub("print('alpha-output')"),)),))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))

    assert VALIDATE.main([]) == 0

    directory = log_path(capsys.readouterr().out, "alpha").parent
    assert directory.parent == tmp_path
    assert directory.name.startswith("robomate-validate-")
    if sys.platform == "win32":
        from windows_acl import assert_windows_dacl_inherits

        assert_windows_dacl_inherits(directory)
    else:
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


@pytest.mark.parametrize(
    "argv",
    [
        ["--only", "alpha", "--skip", "alpha"],
        ["--skip", "alpha", "--skip", "beta"],
    ],
    ids=["only-cancelled-by-skip", "skip-all"],
)
def test_empty_selection_exits_nonzero_without_running_or_creating_logs(
    argv: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    steps = tuple(marker_step(tmp_path, name) for name in ("alpha", "beta"))
    monkeypatch.setattr(VALIDATE, "STEPS", steps)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))

    code = VALIDATE.main(argv)
    captured = capsys.readouterr()

    assert code == 2
    assert "no validation steps selected" in captured.err
    assert "logs " not in captured.out
    assert not (tmp_path / "alpha").exists()
    assert not (tmp_path / "beta").exists()
    assert list(tmp_path.glob("robomate-validate-*")) == []


def test_an_unknown_step_is_a_usage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(VALIDATE, "STEPS", (("alpha", ()),))

    with pytest.raises(SystemExit) as excinfo:
        VALIDATE.main(["--only", "nope"])

    assert excinfo.value.code == 2


def test_steps_match_the_agents_md_validation_block() -> None:
    flattened = [command for _, commands in VALIDATE.STEPS for command in commands]

    assert flattened == agents_validation_commands()


def test_validation_names_the_validator_before_the_reference_block() -> None:
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    section = agents.split("## Validation", 1)[1].split("\n## ", 1)[0]

    assert section.index("uv run --locked python dev/validate.py") < section.index("```sh")
