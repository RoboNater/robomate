"""Unit tests for forge detection (spec §10)."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from agent_hub_common.discovery import (
    DiscoveryError,
    detect_forge,
    extract_origin_host,
    resolve_repository,
)
from forge_cli import install_forge_shim


@pytest.fixture(autouse=True)
def isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure tests run with isolated user config directories."""
    empty_config = tmp_path / "empty_xdg"
    empty_config.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(empty_config))
    monkeypatch.setenv("APPDATA", str(empty_config))


def test_extract_origin_host() -> None:
    cases = [
        ("git@github.com:RoboNater/robomate.git", "github.com"),
        ("https://github.com/RoboNater/robomate.git", "github.com"),
        ("git@gitlab.com:gitlab-org/gitlab.git", "gitlab.com"),
        ("https://gitlab.com/gitlab-org/gitlab.git", "gitlab.com"),
        ("git@gitlab-box.local:RoboNater/robomate-glab-sandbox.git", "gitlab-box.local"),
        ("https://gitlab-box.local/RoboNater/robomate-glab-sandbox.git", "gitlab-box.local"),
        ("https://gitlab.corp.net:8443/team/project.git", "gitlab.corp.net"),
        ("ssh://git@my-gitlab.org:2222/org/proj.git", "my-gitlab.org"),
        ("/var/git/local.git", None),
        # Local Windows paths never name a forge host (#301).
        (r"C:\n\w\robomate", None),
        ("C:/n/w/robomate", None),
        ("C:", None),
        (r"\\server\share\repo", None),
        ("file:///C:/n/w/robomate", None),
        ("file:///var/git/local.git", None),
    ]
    for origin, expected in cases:
        assert extract_origin_host(origin) == expected


def test_detect_forge_well_known_hosts() -> None:
    assert detect_forge("git@github.com:example/repo.git") == "github"
    assert detect_forge("https://github.com/example/repo.git") == "github"
    assert detect_forge("git@gitlab.com:example/repo.git") == "gitlab"
    assert detect_forge("https://gitlab.com/example/repo.git") == "gitlab"


@pytest.mark.parametrize("sim_platform", ["linux", "win32"])
def test_detect_forge_via_repository_and_user_config_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sim_platform: str
) -> None:
    monkeypatch.setattr(sys, "platform", sim_platform)
    repo = tmp_path / "repo"
    common = repo / ".git"
    repo_config = common / "robomate" / "config.toml"
    repo_config.parent.mkdir(parents=True)
    repo_config.write_text(
        """[forge]
gitlab_hosts = ["gitlab-repo.corp.com", "shared.corp.com"]
""",
        encoding="utf-8",
    )

    user_base = tmp_path / ("appdata" if sim_platform == "win32" else "xdg")
    user_config = user_base / "robomate" / "config.toml"
    user_config.parent.mkdir(parents=True)
    user_config.write_text(
        """[forge]
gitlab_hosts = ["gitlab-user.corp.com"]
github_hosts = ["github-user.corp.com", "shared.corp.com"]
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))

    assert detect_forge("git@gitlab-repo.corp.com:team/repo.git", root=repo) == "gitlab"
    # github_hosts is unset in repository layer, so user layer supplies it
    assert detect_forge("git@github-user.corp.com:team/repo.git", root=repo) == "github"
    # Repository layer overrides user layer for gitlab_hosts and shared hosts
    assert detect_forge("git@shared.corp.com:team/repo.git", root=repo) == "gitlab"
    assert detect_forge("git@gitlab-user.corp.com:team/repo.git", root=repo) == "unknown"
    # Without a repository layer, user layer gitlab_hosts applies
    assert detect_forge("git@gitlab-user.corp.com:team/repo.git") == "gitlab"


def test_detect_forge_via_config_toml(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    config = repo / ".robomate" / "config.toml"
    config.parent.mkdir()
    config.write_text(
        """[forge]
gitlab_hosts = ["gitlab-internal.corp.com", "gl.local"]
github_hosts = ["github-internal.corp.com"]
""",
        encoding="utf-8",
    )
    before = config.read_text(encoding="utf-8")

    assert detect_forge("git@gitlab-internal.corp.com:team/repo.git", root=repo) == "gitlab"
    assert detect_forge("https://gl.local/team/repo.git", root=repo) == "gitlab"
    assert detect_forge("git@github-internal.corp.com:team/repo.git", root=repo) == "github"
    assert detect_forge("git@unknown-host.net:team/repo.git", root=repo) == "unknown"
    assert config.read_text(encoding="utf-8") == before


def test_detect_forge_ignores_repo_root_config_toml(tmp_path: Path) -> None:
    """Only .robomate/config.toml is inspected; a root config.toml is ignored."""
    repo = tmp_path / "repo"
    repo.mkdir()
    root_config = repo / "config.toml"
    root_config.write_text(
        """[forge]
gitlab_hosts = ["gitlab-ignored.corp.com"]
""",
        encoding="utf-8",
    )

    assert detect_forge("git@gitlab-ignored.corp.com:team/repo.git", root=repo) == "unknown"


def test_detect_forge_malformed_config_toml_raises_discovery_error(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    config = repo / ".robomate" / "config.toml"
    config.parent.mkdir()
    config.write_text("invalid toml content [[[", encoding="utf-8")

    with pytest.raises(DiscoveryError, match="invalid configuration in"):
        detect_forge("git@some-host.com:team/repo.git", root=repo)


def test_detect_forge_via_glab_config_exact_host_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "xdg" / "glab-cli"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yml").write_text(
        """hosts:
    gitlab.com:
        token: xxx
    gitlab.example.com:
        token: yyy
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    # Exact match works
    assert detect_forge("git@gitlab.example.com:team/repo.git") == "gitlab"

    # Substrings must NOT match
    assert detect_forge("git@example.com:team/repo.git") == "unknown"
    assert detect_forge("git@lab.example.com:team/repo.git") == "unknown"


def test_detect_forge_via_gh_hosts_exact_host_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "xdg" / "gh"
    config_dir.mkdir(parents=True)
    (config_dir / "hosts.yml").write_text(
        """github.com:
    user: test
    oauth_token: xxx
ghe.corp.net:
    user: test
    oauth_token: yyy
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    # Exact match works
    assert detect_forge("https://ghe.corp.net/team/repo.git") == "github"

    # Substring must NOT match
    assert detect_forge("https://hub.com/team/repo.git") == "unknown"
    assert detect_forge("https://corp.net/team/repo.git") == "unknown"


def test_detect_forge_cli_probes_not_run_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """When probe_cli=False (the default), subprocess.run is never invoked."""
    called = False

    def fake_run(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("subprocess.run should not be called when probe_cli=False")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/" + cmd)

    result = detect_forge("git@unknown-server.net:team/repo.git", probe_cli=False)
    assert result == "unknown"
    assert called is False


def test_detect_forge_local_windows_path_never_probes_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#301: a Windows local-path origin is not a host, so no gh/glab probe runs."""

    def fake_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run should not probe a local path")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/" + cmd)
    for origin in (r"C:\n\w\robomate", "C:/n/w/robomate", "file:///C:/n/w/robomate"):
        assert detect_forge(origin, probe_cli=True) == "unknown"


def test_detect_forge_cli_probe_glab_success(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_which(cmd: str) -> str | None:
        return f"/usr/bin/{cmd}" if cmd == "glab" else None

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[0] == "/usr/bin/glab" and "--hostname=gl.internal.net" in args:
            return subprocess.CompletedProcess(
                args, 0, stdout="Logged in to gl.internal.net", stderr=""
            )
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="error")

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(subprocess, "run", fake_run)

    result = detect_forge("git@gl.internal.net:team/repo.git", probe_cli=True)
    assert result == "gitlab"
    assert calls == [["/usr/bin/glab", "auth", "status", "--hostname=gl.internal.net"]]


def test_detect_forge_cli_probe_gh_success(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_which(cmd: str) -> str | None:
        return f"/usr/bin/{cmd}" if cmd == "gh" else None

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[0] == "/usr/bin/gh" and "--hostname=gh.internal.net" in args:
            return subprocess.CompletedProcess(
                args, 0, stdout="Logged in to gh.internal.net", stderr=""
            )
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="error")

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(subprocess, "run", fake_run)

    result = detect_forge("git@gh.internal.net:team/repo.git", probe_cli=True)
    assert result == "github"
    assert calls == [["/usr/bin/gh", "auth", "status", "--hostname=gh.internal.net"]]


def test_detect_forge_cli_probe_skips_missing_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing CLI is not probed and leaves the forge unknown, as before."""

    def fake_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not run without an executable")

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert detect_forge("git@unknown-server.net:team/repo.git", probe_cli=True) == "unknown"


SHIM_AUTH_STATUS = """\
import sys
from pathlib import Path

words = sys.argv[1:]
host = next((word.split("=", 1)[1] for word in words if word.startswith("--hostname=")), "")
if (
    Path(sys.argv[0]).name.startswith("__PROGRAM___shim")
    and words[:2] == ["auth", "status"]
    and host
):
    print(f"Logged in to {host}")
"""


@pytest.mark.parametrize(
    ("program", "origin", "expected", "seen_count"),
    [
        ("glab", "git@gl.internal.net:team/repo.git", "gitlab", 1),
        ("gh", "git@gh.internal.net:team/repo.git", "github", 2),
    ],
)
def test_detect_forge_cli_probe_runs_the_cmd_shim_resolved_on_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    program: str,
    origin: str,
    expected: str,
    seen_count: int,
) -> None:
    """#1051: a .cmd shim on PATH answers the auth probe by its resolved path."""

    bin_dir = tmp_path / "bin"
    shims = {
        name: install_forge_shim(
            bin_dir,
            name,
            SHIM_AUTH_STATUS.replace("__PROGRAM__", name) if name == program else "pass\n",
        )
        for name in ("glab", "gh")
    }
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    real_run = subprocess.run
    seen: list[list[str]] = []

    def spy(command: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        seen.append(list(command))
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    assert detect_forge(origin, probe_cli=True) == expected
    assert len(seen) == seen_count
    assert all(Path(command[0]).resolve().parent == bin_dir.resolve() for command in seen)
    assert Path(seen[-1][0]).resolve() == shims[program].resolve()


def test_resolve_repository_detects_gitlab_forge(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-m", "init"], cwd=repo, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@gitlab.com:group/project.git"],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        cwd=repo,
        check=True,
    )

    info = resolve_repository(repo)
    assert info.forge == "gitlab"
    assert info.default_branch == "main"


@pytest.mark.parametrize("origin", ["https://[::1/a/b.git", "https://[gitlab-box.local]/a/b.git"])
def test_malformed_bracketed_host(origin: str) -> None:
    assert extract_origin_host(origin) is None
    assert detect_forge(origin, probe_cli=True) == "unknown"
