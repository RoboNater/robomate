"""Tests for the proof-of-concept `robomate forge` CLI utility (#974)."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import pytest
from robomate import certify_probe, forge


def test_validate_hostname_accepts_valid_hosts() -> None:
    assert forge.validate_hostname("github.com") == "github.com"
    assert forge.validate_hostname("gitlab-box.local") == "gitlab-box.local"
    assert forge.validate_hostname(" git.corp.internal ") == "git.corp.internal"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "-flag",
        "https://gitlab-box.local",
        "gitlab-box.local/api",
        "gitlab-box.local:443",
        "bad host",
        "a..b",
    ],
)
def test_validate_hostname_rejects_invalid_hosts(bad: str) -> None:
    with pytest.raises(ValueError, match="invalid forge hostname"):
        forge.validate_hostname(bad)


def test_resolve_workspace_output_rejects_escape_and_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    link = workspace / "link.json"
    link.symlink_to(outside)

    assert forge.resolve_workspace_output("check.json", cwd=workspace) == workspace / "check.json"
    with pytest.raises(ValueError, match="relative"):
        forge.resolve_workspace_output(str(outside), cwd=workspace)
    with pytest.raises(ValueError, match="relative"):
        forge.resolve_workspace_output("../outside.json", cwd=workspace)
    with pytest.raises(ValueError, match="symlink"):
        forge.resolve_workspace_output("link.json", cwd=workspace)

    token_dir = workspace / "token"
    token_dir.mkdir()
    monkeypatch.setenv("ROBOMATE_TOKEN_FILE", str(token_dir / "token"))
    with pytest.raises(ValueError, match="token directory"):
        forge.resolve_workspace_output("token/out.json", cwd=workspace)


def test_run_auth_check_writes_workspace_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    args = argparse.Namespace(
        forge_command="auth-check",
        forge="gitlab",
        host="gitlab-box.local",
        output="certification-gitlab-auth.json",
    )
    assert forge.run(args) == 0
    assert seen == [["glab", "api", "--hostname", "gitlab-box.local", "user"]]
    written = json.loads((tmp_path / "certification-gitlab-auth.json").read_text(encoding="utf-8"))
    assert written == {"forge": "gitlab", "host": "gitlab-box.local", "ok": True}
    assert json.loads(capsys.readouterr().out) == written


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
