"""Tests for the authorized `robomate forge` CLI utility (#974)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import robomate.cli as cli
from forge_cli import RECORD_ARGS, install_forge_shim
from robomate import certify_probe, forge


def test_validate_hostname_accepts_valid_hosts() -> None:
    assert forge.validate_hostname("github.com") == "github.com"
    assert forge.validate_hostname("gitlab-box.local") == "gitlab-box.local"
    assert forge.validate_hostname("git.corp.internal") == "git.corp.internal"
    assert forge.validate_hostname("gitlab") == "gitlab"
    assert forge.validate_hostname("GitLab-Box.Local") == "GitLab-Box.Local"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        " gitlab-box.local",
        "gitlab-box.local ",
        "gitlab-box.local\n",
        "-flag",
        "--host",
        "gitlab-box.local-",
        "https://gitlab-box.local",
        "http://gitlab-box.local",
        "gitlab-box.local/api",
        "gitlab-box.local:443",
        "gitlab-box.local?x=1",
        "gitlab-box.local#fragment",
        "gitlab-box.local\t",
        "bad host",
        "git_lab.local",
        "a..b",
        "gitlab..local",
        ".gitlab.local",
        "gitlab.local.",
        "gitl\u0430b.local",
        "a" * 64 + ".local",
        "a" * 249 + ".local",
    ],
)
def test_validate_hostname_rejects_invalid_hosts(bad: str) -> None:
    with pytest.raises(ValueError, match="invalid forge hostname"):
        forge.validate_hostname(bad)


def test_resolve_workspace_output_keeps_writes_inside_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    nested = workspace / "reports"
    nested.mkdir(parents=True)
    allowed = workspace / "reports-link"
    allowed.symlink_to(nested, target_is_directory=True)

    assert forge.resolve_workspace_output("check.json", cwd=workspace) == workspace / "check.json"
    assert forge.resolve_workspace_output("reports/check.json", cwd=workspace) == (
        workspace / "reports" / "check.json"
    )
    # A symlink that stays inside the workspace is not an escape.
    assert forge.resolve_workspace_output("reports-link/check.json", cwd=workspace) == (
        workspace / "reports" / "check.json"
    )


def test_resolve_workspace_output_rejects_escape_and_symlinks(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    link = workspace / "link.json"
    link.symlink_to(outside)
    escape = workspace / "escape"
    escape.symlink_to(tmp_path, target_is_directory=True)
    (workspace / "reports").mkdir()

    for bad in (
        str(outside),
        str(workspace / "check.json"),
        "../outside.json",
        "reports/../../outside.json",
        "reports/../check.json",
        "",
        ".",
        "missing/check.json",
        "link.json",
        "escape/check.json",
        "reports/",
        "reports/.",
    ):
        with pytest.raises(ValueError):
            forge.resolve_workspace_output(bad, cwd=workspace)


def test_resolve_workspace_output_rejects_token_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    token_dir = workspace / "token-dir"
    token_dir.mkdir()
    (token_dir / "token").write_text("secret", encoding="utf-8")
    (workspace / "token-alias").symlink_to(token_dir, target_is_directory=True)
    monkeypatch.delenv("ROBOMATE_TOKEN_FILE", raising=False)
    monkeypatch.delenv("HUB_TOKEN_FILE", raising=False)

    monkeypatch.setenv("ROBOMATE_TOKEN_FILE", str(token_dir / "token"))
    for bad in ("token-dir/out.json", "token-alias/out.json"):
        with pytest.raises(ValueError, match="token directory"):
            forge.resolve_workspace_output(bad, cwd=workspace)

    monkeypatch.delenv("ROBOMATE_TOKEN_FILE")
    monkeypatch.setenv("HUB_TOKEN_FILE", str(token_dir / "token"))
    with pytest.raises(ValueError, match="token directory"):
        forge.resolve_workspace_output("token-dir/out.json", cwd=workspace)

    # A workspace that is itself the token directory gets no writable output.
    monkeypatch.delenv("HUB_TOKEN_FILE")
    monkeypatch.setenv("ROBOMATE_TOKEN_FILE", str(token_dir / "token"))
    with pytest.raises(ValueError, match="token directory"):
        forge.resolve_workspace_output("out.json", cwd=token_dir)


@pytest.mark.parametrize(
    ("kind", "host", "program"),
    [
        ("github", "github.com", "gh"),
        ("gitlab", "gitlab-box.local", "glab"),
    ],
)
def test_check_auth_runs_one_read_only_probe_and_discards_output(
    kind: str, host: str, program: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(shutil, "which", lambda name: f"/tools/{name}")
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert forge.check_auth(kind, host) is True
    assert seen[0][0] == [f"/tools/{program}", "api", "--hostname", host, "user"]
    kwargs = seen[0][1]
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["timeout"] == 45.0
    assert kwargs["check"] is False
    env = kwargs["env"]
    assert isinstance(env, dict)
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GH_PROMPT_DISABLED"] == "1"


@pytest.mark.parametrize("failure", ["exit", "missing", "timeout"])
def test_check_auth_reports_a_failed_probe(failure: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if failure == "missing":
            raise FileNotFoundError(command[0])
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 45.0)
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(shutil, "which", lambda name: f"/tools/{name}")
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert forge.check_auth("gitlab", "gitlab-box.local") is False


@pytest.mark.parametrize(
    ("kind", "host"),
    [("github", "github.com"), ("gitlab", "gitlab-box.local")],
)
def test_check_auth_reports_false_when_cli_is_missing(
    kind: str, host: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing executable keeps the old False result without starting a child."""

    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no probe should run when shutil.which finds nothing")

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(subprocess, "run", fail)
    assert forge.check_auth(kind, host) is False


@pytest.mark.parametrize(
    ("kind", "host", "program"),
    [
        ("github", "github.com", "gh"),
        ("gitlab", "gitlab-box.local", "glab"),
    ],
)
def test_check_auth_runs_the_cmd_shim_resolved_on_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    host: str,
    program: str,
) -> None:
    """#1051: a .cmd shim on PATH is started by its resolved path."""

    bin_dir = tmp_path / "bin"
    shim = install_forge_shim(bin_dir, program, RECORD_ARGS)
    log = tmp_path / "shim.json"
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("FORGE_SHIM_LOG", str(log))
    real_run = subprocess.run
    seen: list[list[str]] = []

    def spy(command: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        seen.append(list(command))
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    assert forge.check_auth(kind, host) is True
    assert json.loads(log.read_text(encoding="utf-8")) == [
        "api",
        "--hostname",
        host,
        "user",
    ]
    assert [Path(command[0]).resolve() for command in seen] == [shim.resolve()]


def test_check_auth_rejects_unknown_forge_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no probe should run for invalid input")

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(ValueError, match="unsupported forge"):
        forge.check_auth("bitbucket", "example.com")
    with pytest.raises(ValueError, match="timeout"):
        forge.check_auth("github", "github.com", timeout_s=0)


def test_run_auth_check_writes_compact_workspace_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(shutil, "which", lambda name: f"/tools/{name}")
    monkeypatch.setattr(subprocess, "run", fake_run)
    args = argparse.Namespace(
        forge_command="auth-check",
        forge="gitlab",
        host="gitlab-box.local",
        output="certification-gitlab-auth.json",
    )
    assert forge.run(args) == forge.EXIT_OK
    assert seen == [["/tools/glab", "api", "--hostname", "gitlab-box.local", "user"]]
    rendered = '{"forge":"gitlab","host":"gitlab-box.local","ok":true}'
    written = (tmp_path / "certification-gitlab-auth.json").read_text(encoding="utf-8")
    assert written == rendered + "\n"
    assert capsys.readouterr().out == rendered + "\n"


def test_run_auth_check_failure_still_writes_the_compact_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(shutil, "which", lambda name: f"/tools/{name}")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 1),
    )
    args = argparse.Namespace(
        forge_command="auth-check",
        forge="github",
        host="github.example",
        output="auth.json",
    )
    assert forge.run(args) == forge.EXIT_AUTH_FAILED
    assert json.loads((tmp_path / "auth.json").read_text(encoding="utf-8")) == {
        "forge": "github",
        "host": "github.example",
        "ok": False,
    }
    assert json.loads(capsys.readouterr().out) == {
        "forge": "github",
        "host": "github.example",
        "ok": False,
    }


def test_run_rejects_bad_input_before_any_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)

    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no probe should run for invalid input")

    monkeypatch.setattr(subprocess, "run", fail)
    cases = [
        argparse.Namespace(forge_command="auth-check", forge="gitlab", host="-bad", output=None),
        argparse.Namespace(
            forge_command="auth-check",
            forge="gitlab",
            host="gitlab-box.local",
            output="../outside.json",
        ),
        argparse.Namespace(
            forge_command="auth-check",
            forge="gitlab",
            host="gitlab-box.local",
            output="missing/auth.json",
        ),
        argparse.Namespace(forge_command="other", forge="gitlab", host="x", output=None),
    ]
    for args in cases:
        capsys.readouterr()
        assert forge.run(args) == forge.EXIT_USAGE
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.startswith("robomate: ")


def test_forge_subcommands_are_allowlisted() -> None:
    assert forge.SUBCOMMANDS == ("auth-check",)
    assert tuple(forge.HANDLERS) == forge.SUBCOMMANDS


def test_cli_wiring_registers_forge(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: f"/tools/{name}")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 0),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "robomate",
            "forge",
            "auth-check",
            "--forge",
            "github",
            "--host",
            "github.com",
        ],
    )
    cli.main()
    assert json.loads(capsys.readouterr().out) == {
        "forge": "github",
        "host": "github.com",
        "ok": True,
    }

    monkeypatch.setattr(
        sys,
        "argv",
        ["robomate", "forge", "auth-check", "--forge", "bitbucket", "--host", "example.com"],
    )
    with pytest.raises(SystemExit) as refused:
        cli.main()
    assert refused.value.code == 2


def test_certify_probe_uses_prechecked_gitlab_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "certification-gitlab-auth.json").write_text(
        json.dumps({"forge": "gitlab", "host": "gitlab-box.local", "ok": True}),
        encoding="utf-8",
    )
    assert certify_probe._read_prechecked_gitlab_auth("gitlab-box.local") is True
    assert certify_probe._read_prechecked_gitlab_auth("other.example") is None
