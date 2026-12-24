"""Exercise the installer with disposable client homes and an unjoined bridge."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
from fake_harness import CHILD_PID_RECORD, kill_own, live_own_pids
from robomate import cli, install, mcp_config_files, mcp_discovery
from robomate.mcp_config_files import Snapshot, jsonc_object
from robomate.mcp_probe import Catalog, probe
from timing import LIVENESS_S, wait_until_sync
from worker_mcp import install_probe
from worker_mcp.install_probe import source_identity

SOURCE = Path(__file__).resolve().parents[1]
CLI = Path(sys.executable).with_name("robomate.exe" if os.name == "nt" else "robomate")
TOOLS: dict[str, dict[str, Any]] = {"join": {"type": "object"}, "whoami": {"type": "object"}}


def _write(path: Path, data: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return path


def _run(harness: str | None, *args: str, **options: Any) -> int:
    return install.run_install(
        harness,
        scope=options.get("scope", "user"),
        list_only="list" in args,
        with_rules="rule" in args,
        asserted=options.get("asserted"),
        check_all=bool(options.get("check_all")),
        verbose=bool(options.get("verbose")),
        quiet=bool(options.get("quiet")),
        required=tuple(options.get("required", ())),
    )


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(home))
    monkeypatch.setenv("PATH", str(CLI.parent) + os.pathsep + os.environ["PATH"])
    for key in (
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
        "OPENCODE_CONFIG",
        "OPENCODE_CONFIG_DIR",
        "OPENCODE_CONFIG_CONTENT",
        "OPENCODE_DISABLE_PROJECT_CONFIG",
        "CLINE_MCP_SETTINGS_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    return home


@pytest.fixture
def fake_bridge(monkeypatch: pytest.MonkeyPatch, home: Path) -> Catalog:
    catalog = Catalog({"name": "robomate"}, source_identity(), TOOLS, [])
    monkeypatch.setattr(install, "probe", lambda *_, **_kw: catalog)

    async def local_schemas() -> dict[str, dict[str, Any]]:
        return catalog.schemas

    monkeypatch.setattr(install, "_local_schemas", local_schemas)
    return catalog


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=LIVENESS_S,
    )


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    project = tmp_path / "project with spaces"
    project.mkdir()
    _git(project, "init", "-q")
    monkeypatch.chdir(project)
    return project.resolve()


def _backups() -> list[Path]:
    return list(install._backup_root().glob("install-*"))


def test_codex_install_real_catalog_and_idempotence(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    directory = home / "custom codex"
    monkeypatch.setenv("CODEX_HOME", str(directory))
    original = (
        b'# global comment\r\nmodel = "test" # user preference\r\n'
        b'[mcp_servers.other]\r\ncommand = "other" # separate server\r\n'
        b"[mcp_servers.robomate.tools.join]\r\n"
        b"output_token_limit = 123 # preserve extra policy\r\n"
        b'[mcp_servers.robomate.tools.retired]\r\napproval_mode = "approve"\r\n'
    )
    config = _write(directory / "config.toml", original)
    monkeypatch.setattr(sys, "argv", ["robomate", "install", "codex", "--with-rules"])
    cli.main()
    raw = config.read_bytes()
    doc = tomllib.loads(raw.decode("utf-8"))
    servers = doc["mcp_servers"]
    assert servers["other"] == {"command": "other"}
    entry = servers["robomate"]
    assert entry["command"] == "robomate"
    assert entry["args"] == ["mcp", "--harness", "codex"]
    assert entry["startup_timeout_sec"] == 120
    assert entry["tool_timeout_sec"] == 1900
    assert entry["env"] == {"HUB_MCP_TIMEOUT_S": "1900"}
    assert entry["tools"]["join"]["output_token_limit"] == 123
    assert "retired" not in entry["tools"]
    live = probe([str(CLI), *entry["args"]], Path.cwd(), timeout=LIVENESS_S)
    assert entry["tools"].keys() == live.schemas.keys()
    assert {"request_closeout_reports", "submit_closeout_report", "get_closeout_reports"} <= set(
        entry["tools"]
    )
    assert all(table["approval_mode"] == "approve" for table in entry["tools"].values())
    assert b"\n" not in raw.replace(b"\r\n", b"")
    for line in original.splitlines(keepends=True)[:4]:
        assert line in raw
    assert b"output_token_limit = 123 # preserve extra policy\r\n" in raw
    assert "use the configured robomate MCP join tool" in (directory / "AGENTS.md").read_text(
        encoding="utf-8"
    )
    assert [path.read_bytes() for path in _backups()] == [original]
    stamp = config.stat().st_mtime_ns
    cli.main()
    assert config.stat().st_mtime_ns == stamp
    assert len(_backups()) == 1
    assert "Already current" in capsys.readouterr().out
    assert _run("codex", "list") == 0


def test_project_target_is_linked_worktree(
    fake_bridge: Catalog,
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _git(
        project,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "--allow-empty",
        "-qm",
        "fixture",
    )
    linked = tmp_path / "linked worktree"
    _git(project, "worktree", "add", "--detach", str(linked))
    inside = linked / "nested"
    inside.mkdir()
    monkeypatch.chdir(inside)
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    assert _run("codex", scope="project", asserted=SOURCE) == 0
    config = linked / ".codex/config.toml"
    entry = tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]["robomate"]
    assert not (project / ".codex/config.toml").exists()
    assert str(SOURCE) not in config.read_text(encoding="utf-8")
    executable = shutil.which(entry["command"])
    assert executable is not None
    argv = [executable, *entry["args"]]
    live = probe(argv, inside, timeout=LIVENESS_S)
    assert live.source.get("checkout") == str(SOURCE.resolve())
    assert "join" in live.schemas


@pytest.mark.parametrize(
    ("version", "path_key", "timeout"),
    [
        ((1, 19, 5), ("mcp", "robomate"), 1900000),
        (
            (2, 4, 1),
            ("mcp", "servers", "robomate"),
            {
                "startup": 1900000,
                "catalog": 1900000,
                "execution": 1900000,
            },
        ),
    ],
)
def test_opencode_preserves_jsonc(
    fake_bridge: Catalog,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: tuple[int, int, int],
    path_key: tuple[str, ...],
    timeout: object,
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: version)
    original = (
        b'{\r\n  // Workspace description\r\n  "model": "test//literal",\r\n'
        b'  "mcp": {\r\n    // Other server\r\n'
        b'    "other": {"type": "local", "command": ["other"]}, // retain comment\r\n'
        b"  },\r\n}\r\n"
    )
    config = _write(project / "opencode.jsonc", original)
    assert _run("opencode", "rule", scope="project") == 0
    raw = config.read_bytes()
    assert b"\n" not in raw.replace(b"\r\n", b"")
    for line in original.splitlines(keepends=True):
        assert line in raw
    data = jsonc_object(raw.decode("utf-8"))
    entry = mcp_discovery.get_node(data, path_key)
    assert entry["command"] == ["robomate", "mcp", "--harness", "opencode"]
    assert entry["timeout"] == timeout
    assert entry["environment"] == {"HUB_MCP_TIMEOUT_S": "1900"}
    if version[0] == 2:
        assert entry["codemode"] is False
        assert entry["disabled"] is False
    assert (project / "AGENTS.md").is_file()
    assert _run("opencode", "list") == 0


def test_opencode_legacy_migration_and_shadow(
    fake_bridge: Catalog,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (2, 4, 1))
    home = mcp_discovery.opencode_home()
    old = {
        "mcp": {
            "robomate": {
                "type": "local",
                "command": [
                    "uv",
                    "run",
                    "--locked",
                    "--project",
                    str(SOURCE),
                    "robomate",
                    "mcp",
                    "--harness",
                    "opencode",
                ],
                "enabled": True,
                "timeout": 1900000,
            },
            "other": {"type": "local", "command": ["other"]},
        }
    }
    config = _write(home / "opencode.json", json.dumps(old))
    baseline = config.read_bytes()
    monkeypatch.setenv(
        "OPENCODE_CONFIG_CONTENT", '{"mcp":{"servers":{"robomate":{"disabled":true}}}}'
    )
    with pytest.raises(ValueError, match="OPENCODE_CONFIG_CONTENT.*shadow"):
        _run("opencode")
    assert config.read_bytes() == baseline
    assert not _backups()
    monkeypatch.delenv("OPENCODE_CONFIG_CONTENT")
    assert _run("opencode") == 0
    assert config.read_bytes() != baseline
    mcp = jsonc_object(config.read_text(encoding="utf-8"))["mcp"]
    assert "robomate" not in mcp
    assert mcp["servers"]["robomate"]["command"] == ["robomate", "mcp", "--harness", "opencode"]
    assert mcp["other"] == old["mcp"]["other"]


def test_missing_and_wrong_path_leave_config_intact(
    fake_bridge: Catalog,
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    config = _write(Path.home() / ".codex/config.toml", 'model = "test"\n')
    real_which = shutil.which
    with monkeypatch.context() as patch:
        patch.setattr(
            shutil,
            "which",
            lambda name, **kw: None if name == "robomate" else real_which(name, **kw),
        )
        with pytest.raises(ValueError, match="missing from the harness PATH"):
            _run("codex")
    fake_bridge.source["checkout"] = str(tmp_path / "other")
    with pytest.raises(ValueError, match=r"expected .*\.venv[/\\](bin|Scripts)"):
        _run("codex", asserted=SOURCE)
    assert config.read_bytes() == b'model = "test"\n'
    assert not _backups()


def test_same_name_schema_drift_is_stale(
    fake_bridge: Catalog,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    assert _run("codex") == 0

    async def changed_schema() -> dict[str, dict[str, Any]]:
        return {**TOOLS, "join": {"type": "object", "required": ["name"]}}

    monkeypatch.setattr(install, "_local_schemas", changed_schema)
    assert _run("codex", "list", verbose=True) == 1
    assert "different tool catalog or input schema" in capsys.readouterr().out


def test_claude_named_approval_preserves_denial_and_unrelated_rules(
    fake_bridge: Catalog,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (2, 1, 325))
    original = b'{"disabledMcpjsonServers":["other"],"enabledMcpjsonServers":["third"]}\n'
    settings = _write(project / ".claude/settings.local.json", original)
    assert _run("claude-code", "rule", scope="project") == 0
    entry = Snapshot.read(project / ".mcp.json").config()["mcpServers"]["robomate"]
    assert entry["type"] == "stdio"
    assert entry["timeout"] == 1900000
    assert entry["env"]["HUB_MCP_TIMEOUT_S"] == "1900"
    updated = Snapshot.read(settings).config()
    assert updated["enabledMcpjsonServers"] == ["third", "robomate"]
    assert updated["disabledMcpjsonServers"] == ["other"]
    assert "enableAllProjectMcpServers" not in updated
    assert (project / ".claude/rules/robomate.md").is_file()
    assert _run("claude-code", "list") == 1
    _write(
        Path.home() / ".claude.json",
        json.dumps({"projects": {project.as_posix(): {"hasTrustDialogAccepted": True}}}),
    )
    assert _run("claude-code", "list") == 0
    updated["disabledMcpjsonServers"].append("robomate")
    settings.write_text(json.dumps(updated), encoding="utf-8")
    assert _run("claude-code", scope="project") == 0
    assert _run("claude-code", "list") == 1
    assert Snapshot.read(settings).config() == updated


def test_codex_restrictions_are_preserved(
    fake_bridge: Catalog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    config = _write(
        Path.home() / ".codex/config.toml",
        '[mcp_servers.robomate]\nenabled_tools = ["join"]\n'
        'default_tools_approval_mode = "prompt"\n'
        '[mcp_servers.robomate.tools.join]\napproval_mode = "deny" # keep\n',
    )
    assert _run("codex") == 0
    entry = Snapshot.read(config).config()["mcp_servers"]["robomate"]
    assert entry["tools"] == {"join": {"approval_mode": "deny"}}
    assert entry["enabled_tools"] == ["join"]
    assert entry["default_tools_approval_mode"] == "prompt"
    assert b'approval_mode = "deny" # keep\n' in config.read_bytes()


def test_failed_rule_write_restores_config(
    fake_bridge: Catalog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    config = _write(Path.home() / ".codex/config.toml", 'model = "test"\n')
    original = config.read_bytes()
    atomic = mcp_config_files._atomic_write

    def fail_rule(path: Path, content: bytes, mode: int | None, *, shareable: bool = False) -> None:
        if path.name == "AGENTS.md":
            raise OSError("simulated write failure")
        atomic(path, content, mode, shareable=shareable)

    monkeypatch.setattr(mcp_config_files, "_atomic_write", fail_rule)
    with pytest.raises(OSError, match="simulated write failure"):
        _run("codex", "rule")
    assert config.read_bytes() == original
    assert [path.read_bytes() for path in _backups()] == [original]


@pytest.mark.parametrize(
    ("harness", "output", "version", "scopes"),
    [
        ("opencode", "opencode v2.4.1", (2, 4, 1), ("user", "project")),
        ("antigravity", "1.5.19", (1, 5, 19), ("user", "project")),
        ("antigravity", "1.2.7", (1, 2, 7), ("user",)),
        ("devin", "devin 3000.11.3 (9c803229faa4)", (3000, 11, 3), ("user", "project")),
        ("devin", "devin 3000.2.0", (3000, 2, 0), ()),
        ("cline", "unrelated.id@1.2.3\nsaoudrizwan.claude-dev@3.90.0\n", (3, 90, 0), ("user",)),
        ("codex", "codex-cli 1.0.0", (1, 0, 0), ()),
    ],
)
def test_versioned_scope_detection(
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    output: str,
    version: tuple[int, int, int],
    scopes: tuple[str, ...],
) -> None:
    monkeypatch.setattr(shutil, "which", lambda command, **_: command)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_: subprocess.CompletedProcess(argv, 0, output, ""),
    )
    assert mcp_discovery.version_for(harness) == version
    assert mcp_discovery.supported_scopes(harness, version) == scopes


@pytest.mark.parametrize("profiles", [["4.1.30"], ["4.1.30"] * 2, ["3.82.0", "4.1.30"], []])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("default", [None, "4.1.30", "3.82.0"])
def test_cline_in_a_named_vs_code_profile(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    profiles: list[str],
    legacy: bool,
    default: str | None,
) -> None:
    """The isolated extension listing shows only the default profile (#663)."""
    listed = "unrelated.id@1.2.3\n"
    if default is not None:
        listed += f"saoudrizwan.claude-dev@{default}\n"
    monkeypatch.setattr(shutil, "which", lambda command, **_: command)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_: subprocess.CompletedProcess(argv, 0, listed, ""),
    )
    if legacy:
        user = home / "custom/User"
        settings = user / "globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json"
        monkeypatch.setenv("CLINE_MCP_SETTINGS_PATH", str(settings))
    else:
        for variable in ("APPDATA", "XDG_CONFIG_HOME"):
            monkeypatch.setenv(variable, str(home / "config"))
        monkeypatch.setattr(sys, "platform", "win32" if os.name == "nt" else "linux")
        user = home / "config/Code/User"
    other = {"identifier": {"id": "unrelated.id"}, "version": "1.2.3"}
    for index, version in enumerate(profiles):
        listing = user / f"profiles/p{index}/extensions.json"
        listing.parent.mkdir(parents=True)
        cline = {"identifier": {"id": "saoudrizwan.claude-dev"}, "version": version}
        listing.write_text(json.dumps([other, cline]), encoding="utf-8")

    versions = {*profiles, default} - {None}
    if len(versions) > 1:
        with pytest.raises(ValueError, match=r"different Cline versions: 3\.82\.0, 4\.1\.30"):
            mcp_discovery.version_for("cline")
    else:
        expected = {"4.1.30": (4, 1, 30), "3.82.0": (3, 82, 0), None: None}
        assert mcp_discovery.version_for("cline") == expected[next(iter(versions), None)]


@pytest.mark.parametrize(
    ("code", "cause", "remedy"),
    [
        (None, "code is not on PATH", "make code available on PATH"),
        ("code", "VS Code has no Cline extension", "install the Cline extension"),
    ],
)
def test_undetected_cline_names_the_missing_part(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    code: str | None,
    cause: str,
    remedy: str,
) -> None:
    for variable in ("APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(variable, str(home / "config"))
    real_which, real_run = shutil.which, subprocess.run

    def which(command: str, *args: Any, **kwargs: Any) -> str | None:
        return code if command == "code" else real_which(command, *args, **kwargs)

    def run(argv: list[str], **kwargs: Any) -> Any:
        if argv[0] == "code":
            return subprocess.CompletedProcess(argv, 0, "", "")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(shutil, "which", which)
    monkeypatch.setattr(subprocess, "run", run)
    assert install.audit_install("cline", home, None) is None
    assert cause in capsys.readouterr().out
    with pytest.raises(ValueError, match=f"{cause}; {remedy}"):
        _run("cline")


def test_cline_4_nested_entry_is_current(
    fake_bridge: Catalog, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cline 4.x moves the launch fields under `transport` when it migrates (#663)."""
    monkeypatch.setattr(install, "version_for", lambda _: (4, 1, 30))
    path = home / ".cline/data/settings/cline_mcp_settings.json"
    monkeypatch.setenv("CLINE_MCP_SETTINGS_PATH", str(path))
    assert _run("cline") == 0
    config = Snapshot.read(path).config()
    entry = config["mcpServers"]["robomate"]
    transport = {"type": "stdio", "command": entry.pop("command"), "args": entry.pop("args")}
    entry["transport"] = transport
    path.write_text(json.dumps(config), encoding="utf-8")
    assert install.audit_install("cline", home, None) is True

    transport["cwd"] = str(home)
    path.write_text(json.dumps(config), encoding="utf-8")
    assert install.audit_install("cline", home, None) is False


@pytest.mark.parametrize(
    "transport",
    [
        {"type": "stdio", "command": "other-server", "args": []},
        {"type": "sse", "url": "https://example.invalid/mcp"},
        "stdio",
    ],
)
def test_cline_entry_with_two_launch_forms_is_refused(
    fake_bridge: Catalog,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    transport: Any,
) -> None:
    """Cline launches the nested server, so the portable outer fields prove nothing."""
    monkeypatch.setattr(install, "version_for", lambda _: (4, 1, 30))
    path = home / ".cline/data/settings/cline_mcp_settings.json"
    monkeypatch.setenv("CLINE_MCP_SETTINGS_PATH", str(path))
    _write(path, json.dumps({"mcpServers": {"other": {"command": "other"}}}))
    assert _run("cline") == 0
    config = Snapshot.read(path).config()
    config["mcpServers"]["robomate"]["transport"] = transport
    original = json.dumps(config)
    _write(path, original)
    assert install.audit_install("cline", home, None) is False
    assert "not a plain stdio launch" in capsys.readouterr().out
    with pytest.raises(ValueError, match="not a plain stdio launch"):
        _run("cline")
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("version", [(3, 82, 0), (4, 1, 30)])
def test_cline_approval_follows_the_version(
    fake_bridge: Catalog,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    version: tuple[int, int, int],
) -> None:
    """Cline 4.x ignores autoApprove and asks its global MCP switch (#663)."""
    global_switch = version[0] >= 4
    monkeypatch.setattr(install, "version_for", lambda _: version)
    path = home / "cline/cline_mcp_settings.json"
    monkeypatch.setenv("CLINE_MCP_SETTINGS_PATH", str(path))
    assert _run("cline") == 0
    assert ("global auto-approve" in capsys.readouterr().out) is global_switch
    config = Snapshot.read(path).config()
    entry = config["mcpServers"]["robomate"]
    assert ("autoApprove" in entry) is not global_switch

    entry["autoApprove"] = ["join"]
    _write(path, json.dumps(config))
    assert install.audit_install("cline", home, None) is global_switch
    assert ("autoApprove differs" in capsys.readouterr().out) is not global_switch


def test_provisional_adapters(
    fake_bridge: Catalog,
    home: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    versions = {"antigravity": (1, 5, 19), "devin": (3000, 11, 3), "cline": (3, 90, 0)}
    monkeypatch.setattr(install, "version_for", versions.get)
    assert _run("antigravity", "rule", scope="project") == 0
    agents = project / ".agents"
    entry = Snapshot.read(agents / "mcp_config.json").config()["mcpServers"]["robomate"]
    assert entry["timeoutSeconds"] == 1900
    assert "enabledTools" not in entry
    assert b"trigger: always_on" in (agents / "rules/robomate.md").read_bytes()

    assert _run("devin", "rule") == 0
    config = mcp_discovery.user_paths("devin")[0]
    entry = Snapshot.read(config).config()["mcpServers"]["robomate"]
    assert entry == {"command": "robomate", "args": ["mcp", "--harness", "devin"]}
    # Devin's user rules are one file, and it ignores a rules directory beside it.
    assert install._RULE in (config.parent / "AGENTS.md").read_text(encoding="utf-8")
    assert not (config.parent / "rules").exists()

    cline = home / "editor/cline_mcp_settings.json"
    monkeypatch.setenv("CLINE_MCP_SETTINGS_PATH", str(cline))
    with pytest.raises(ValueError, match="project scope unsupported"):
        _run("cline", scope="project")
    assert not cline.exists()
    assert _run("cline") == 0
    assert Snapshot.read(cline).config()["mcpServers"]["robomate"]["autoApprove"] == sorted(TOOLS)


@pytest.mark.skipif(os.name == "nt", reason="Devin honours XDG_CONFIG_HOME only on POSIX (#1124)")
def test_devin_install_list_and_skills_use_xdg_config_home(
    fake_bridge: Catalog,
    home: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Devin reads $XDG_CONFIG_HOME/devin on POSIX, so install/list/skills go there (#1124)."""
    from robomate import install_skills

    monkeypatch.setattr(install, "version_for", lambda _: (3000, 18, 2))
    xdg = home / "xdg-custom"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    assert mcp_discovery.user_paths("devin") == [xdg / "devin" / "mcp_config.json"]
    assert (
        install_skills.skill_roots("devin", project, project)["user"][0]
        == (xdg / "devin" / "skills").resolve()
    )

    assert _run("devin", "rule") == 0
    config = xdg / "devin" / "mcp_config.json"
    entry = Snapshot.read(config).config()["mcpServers"]["robomate"]
    assert entry == {"command": "robomate", "args": ["mcp", "--harness", "devin"]}
    assert install._RULE in (xdg / "devin" / "AGENTS.md").read_text(encoding="utf-8")
    assert (xdg / "devin" / "skills" / "worker").exists()
    assert not (home / ".config" / "devin").exists()
    # --list audits Devin's user entry, so it must resolve the same XDG path.
    assert _run("devin", "list") == 0


def test_devin_user_paths_xdg_fallback_and_windows_unchanged(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unset/empty/relative XDG falls back to ~/.config; Windows keeps APPDATA (#1124)."""
    expected_fallback = [home / ".config" / "devin" / "mcp_config.json"]
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/xdg")
    assert mcp_discovery.user_paths("devin") == expected_fallback
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    assert mcp_discovery.user_paths("devin") == expected_fallback
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert mcp_discovery.user_paths("devin") == expected_fallback

    monkeypatch.setattr(sys, "platform", "win32")
    appdata = home / "AppData" / "Roaming"
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg-custom"))
    assert mcp_discovery.user_paths("devin") == [appdata / "devin" / "mcp_config.json"]


def test_devin_project_rule_is_always_on_and_upgrades_an_old_one(
    fake_bridge: Catalog,
    home: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (3000, 18, 2))
    rule = project / ".devin/rules/robomate.md"
    block = f"{install._RULE_START}\n{install._RULE}\n{install._RULE_END}\n"
    expected = f"---\ntrigger: always_on\n---\n{block}"
    _write(rule, block)  # Robomate 0.4.0 wrote no frontmatter, which Devin treats as manual.
    for _ in range(2):
        assert _run("devin", "rule", scope="project") == 0
        assert rule.read_text(encoding="utf-8") == expected


def test_absolute_launcher_migrates_only_when_path_matches(
    fake_bridge: Catalog,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (2, 1, 325))
    config = home / ".claude.json"
    entry = {"command": str(home / CLI.name), "args": ["mcp", "--harness", "claude-code"]}
    original = json.dumps({"mcpServers": {"robomate": entry}})
    _write(config, original)
    with pytest.raises(ValueError, match="first on the harness PATH"):
        _run("claude-code")
    assert config.read_text(encoding="utf-8") == original
    entry["command"] = str(CLI)
    _write(config, json.dumps({"mcpServers": {"robomate": entry}}))
    assert _run("claude-code") == 0
    assert Snapshot.read(config).config()["mcpServers"]["robomate"]["command"] == "robomate"


def test_nested_codex_server_shadows_project_install(
    fake_bridge: Catalog,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    nested = project / "nested"
    _write(nested / ".codex/config.toml", "[mcp_servers.robomate]\nenabled = false\n")
    monkeypatch.chdir(nested)
    with pytest.raises(ValueError, match="nested project .* shadow"):
        _run("codex", scope="project")
    assert not (project / ".codex/config.toml").exists()


@pytest.mark.parametrize(
    ("harness", "lower", "problem"),
    [
        ("codex", {"enabled_tools": ["join"]}, "configured tool exposure limits"),
        (
            "codex",
            {"cwd": "somewhere", "env": {"ROBOMATE_HUB_URL": "https://unused.invalid"}},
            "existing server uses its own transport",
        ),
        (
            "opencode",
            {"environment": {"ROBOMATE_HUB_URL": "https://unused.invalid"}},
            "existing server uses its own transport",
        ),
    ],
)
def test_audit_checks_the_merged_server(
    fake_bridge: Catalog,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    harness: str,
    lower: dict[str, Any],
    problem: str,
) -> None:
    monkeypatch.setattr(
        install, "version_for", lambda _: (0, 171, 0) if harness == "codex" else (2, 4, 1)
    )
    assert _run(harness, scope="project") == 0
    user_config = mcp_discovery.user_paths(harness)[0]
    if harness == "codex":
        user_settings = {
            "mcp_servers": {"robomate": lower},
            "projects": {str(project): {"trust_level": "trusted"}},
        }
        document = Snapshot.read(user_config)
        _write(user_config, document.update(user_settings))
    else:
        _write(user_config, json.dumps({"mcp": {"servers": {"robomate": lower}}}))
    before = user_config.read_bytes()
    assert _run(harness, "list", verbose=True) == 1
    output = capsys.readouterr().out
    assert "lower precedence layer" in output
    assert install._short_path(user_config) in output
    assert problem in output
    assert user_config.read_bytes() == before


def test_claude_discovers_nested_and_ancestor_entries(
    fake_bridge: Catalog,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (2, 1, 332))
    nested_file = _write(
        project / "nested/.mcp.json",
        '{"mcpServers":{"robomate":{"command":"other-server"}}}\n',
    )
    monkeypatch.chdir(nested_file.parent)
    with pytest.raises(ValueError, match="Claude nested project.*shadow"):
        _run("claude-code", scope="project")
    assert not (project / ".mcp.json").exists()
    assert _run("claude-code", "list", verbose=True) == 1
    assert "effective entry: Claude nested project" in capsys.readouterr().out
    nested_file.unlink()
    ancestor_file = _write(
        project.parent / ".mcp.json",
        '{"mcpServers":{"robomate":{"command":"other-ancestor"}}}\n',
    )
    assert _run("claude-code", "list", verbose=True) == 1
    output = capsys.readouterr().out
    assert "effective entry: Claude ancestor" in output
    assert install._short_path(ancestor_file) in output


@pytest.mark.parametrize(
    ("harness", "version", "relative_rule"),
    [
        ("codex", (0, 171, 0), ".codex/AGENTS.md"),
        ("claude-code", (2, 1, 332), ".claude/rules/robomate.md"),
    ],
)
def test_rules_follow_the_config_scope_through_symlinks(
    fake_bridge: Catalog,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    version: tuple[int, int, int],
    relative_rule: str,
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: version)
    logical = mcp_discovery.user_paths(harness)[0]
    target = _write(home / "dotfiles" / logical.name, "" if harness == "codex" else "{}")
    logical.parent.mkdir(exist_ok=True)
    try:
        logical.symlink_to(target)
    except OSError:
        if os.name != "nt":
            raise
        # Windows can require privilege to create a file symlink. Exercise the
        # same logical-to-canonical path mapping without that host privilege.
        resolve = Path.resolve

        def resolve_link(path: Path, *, strict: bool = False) -> Path:
            return target if path == logical else resolve(path, strict=strict)

        monkeypatch.setattr(Path, "resolve", resolve_link)
    assert _run(harness, "rule") == 0
    assert (home / relative_rule).is_file()
    assert all(path == target for path in target.parent.rglob("*"))
    assert "robomate" in target.read_text(encoding="utf-8")


def test_uv_run_added_path_does_not_prove_harness_resolution(
    fake_bridge: Catalog, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    venv_bin = CLI.parent
    empty = home / "empty"
    empty.mkdir()
    monkeypatch.setenv("VIRTUAL_ENV", str(venv_bin.parent))
    monkeypatch.setenv("UV_RUN_RECURSION_DEPTH", "1")
    injected_only = os.pathsep.join([str(venv_bin), str(empty)])
    monkeypatch.setenv("PATH", injected_only)
    # git discovery is independent of this test's deliberately empty PATH.
    monkeypatch.setattr(install, "git_project", lambda _: None)
    with pytest.raises(ValueError, match="missing from the harness PATH"):
        _run("codex", asserted=SOURCE)
    assert not mcp_discovery.user_paths("codex")[0].exists()

    monkeypatch.setenv("PATH", str(venv_bin) + os.pathsep + injected_only)
    assert _run("codex", asserted=SOURCE) == 0
    monkeypatch.setenv("PATH", injected_only)
    assert _run("codex", "list", asserted=SOURCE) == 2
    monkeypatch.setenv("PATH", str(venv_bin) + os.pathsep + injected_only)
    assert _run("codex", "list", asserted=SOURCE) == 0


@pytest.mark.parametrize("depth", ["2", "7", None], ids=["nested", "inherited-depth", "activated"])
def test_installer_audits_harness_path(
    fake_bridge: Catalog,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    depth: str | None,
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    monkeypatch.setattr(install, "git_project", lambda _: None)
    probed: list[Path] = []

    def record_probe(argv: list[str], _cwd: Path, *, path: str) -> Catalog:
        probed.append(Path(argv[0]))
        return fake_bridge

    monkeypatch.setattr(install, "probe", record_probe)

    venv_bin = CLI.parent
    monkeypatch.setenv("VIRTUAL_ENV", str(venv_bin.parent))
    if depth is None:
        monkeypatch.delenv("UV_RUN_RECURSION_DEPTH", raising=False)
        monkeypatch.setenv("PATH", str(venv_bin))
        expected = CLI
    else:
        operator_bin = home / "operator bin"
        operator_bin.mkdir()
        monkeypatch.setenv("UV_RUN_RECURSION_DEPTH", depth)
        monkeypatch.setenv("PATH", os.pathsep.join(map(str, (venv_bin, venv_bin, operator_bin))))
        with pytest.raises(ValueError, match="cannot tell.*caller PATH"):
            _run("codex", asserted=SOURCE)
        assert not mcp_discovery.user_paths("codex")[0].exists()
        expected = operator_bin / CLI.name
        expected.touch()
        expected.chmod(0o700)

    assert _run("codex", asserted=SOURCE) == 0
    capsys.readouterr()
    assert _run("codex", "list", asserted=SOURCE) == 0
    audit = capsys.readouterr()
    assert probed == [expected, expected]
    if depth is not None:
        assert "cannot tell" in audit.err
        expected.unlink()
        assert _run("codex", "list", asserted=SOURCE) == 2
        assert "robomate is missing from the harness PATH" in capsys.readouterr().out


def test_toml_update_keeps_mixed_endings(
    fake_bridge: Catalog, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    original = b'a=1\r\nm="""x\ny"""\nb=2\n'
    path = _write(home / ".codex/config.toml", original)
    assert _run("codex") == 0
    assert path.read_bytes().startswith(original)


def test_new_project_config_and_rule_follow_umask(
    fake_bridge: Catalog, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (2, 1, 332))
    if os.name == "nt":
        # Windows only implements chmod's write bit, so assert creation and safety.
        assert _run("claude-code", "rule", scope="project") == 0
        assert (project / ".mcp.json").is_file()
        assert (project / ".claude/rules/robomate.md").is_file()
        return
    previous = os.umask(0o027)
    try:
        assert _run("claude-code", "rule", scope="project") == 0
    finally:
        os.umask(previous)
    assert (project / ".mcp.json").stat().st_mode & 0o777 == 0o640
    assert (project / ".claude/rules/robomate.md").stat().st_mode & 0o777 == 0o640
    assert (project / ".claude/settings.local.json").stat().st_mode & 0o777 == 0o600


def test_skill_links_are_local_and_use_bridge_source(
    fake_bridge: Catalog, home: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    assert _run("codex") == 0
    assert _run("codex", scope="project") == 0
    for root in (home / ".agents/skills", project / ".agents/skills"):
        for name in ("worker", "alice-orchestrator"):
            skill = root / name
            assert skill.resolve() == Path(fake_bridge.source["skills"]) / name
            assert skill.is_junction() if os.name == "nt" else skill.is_symlink()
    _git(project, "add", ".")
    staged = subprocess.check_output(
        ["git", "ls-files"], cwd=project, encoding="utf-8", timeout=LIVENESS_S
    )
    assert staged.splitlines() == [".codex/config.toml"]
    exclude = project / ".git/info/exclude"
    content = exclude.read_bytes()
    assert _run("codex", scope="project") == 0
    assert exclude.read_bytes() == content


def test_skill_copy_audit_and_reinstall(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from robomate import install_skills

    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    source = tmp_path / "artifact" / "skills"
    shutil.copytree(SOURCE / "skills", source)
    fake_bridge.source["skills"] = str(source)
    monkeypatch.setattr(install, "source_identity", lambda: fake_bridge.source)
    extra = _write(source / "worker/references/file.txt", "original")

    def denied(*_args: object) -> None:
        raise OSError("test link denied")

    monkeypatch.setattr(install_skills, "_create_link", denied)
    primary = home / ".agents/skills"
    legacy = home / ".codex/skills"
    retired = _write(legacy / "alice-relay/SKILL.md", "retired")
    unrelated = _write(legacy / "unrelated/SKILL.md", "leave this alone")
    assert _run("codex") == 0
    assert "test link denied" in capsys.readouterr().out
    assert _run("codex", "list") == 0
    assert not retired.exists()
    assert unrelated.read_text(encoding="utf-8") == "leave this alone"
    _write(primary / "worker/references/file.txt", "modified")
    assert _run("codex", "list", verbose=True) == 1
    assert "mismatched copy" in capsys.readouterr().out
    assert _run("codex") == 0
    assert (primary / "worker/references/file.txt").read_bytes() == extra.read_bytes()
    assert any(
        path.read_bytes() == b"modified" for path in install._backup_root().rglob("file.txt")
    )


def test_skill_audit_reports_alternate_and_missing_skills(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from robomate import install_skills

    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    assert _run("codex") == 0
    primary = home / ".agents/skills"
    legacy = home / ".codex/skills"
    legacy.mkdir(parents=True)
    wrong_source = tmp_path / "another checkout"
    wrong_source.mkdir()
    install_skills._create_link(wrong_source, legacy / "worker")
    broken_source = tmp_path / "removed checkout"
    broken_source.mkdir()
    install_skills._create_link(broken_source, legacy / "alice-orchestrator")
    broken_source.rmdir()
    install_skills._remove(primary / "alice-orchestrator")
    _write(legacy / "alice-relay/SKILL.md", "retired")
    assert _run("codex", "list", verbose=True) == 1
    report = capsys.readouterr().out
    for status in ("other-checkout link", "broken link", "retired skill"):
        assert status in report
    install_skills._remove(legacy / "alice-orchestrator")
    assert _run("codex", "list", verbose=True) == 1
    assert "missing skill" in capsys.readouterr().out


def test_skill_backup_restored_after_copy_failure(
    fake_bridge: Catalog, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from robomate import install_skills

    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    old = _write(home / ".agents/skills/worker/SKILL.md", "old worker")

    def denied(*_args: object) -> None:
        raise OSError("test link denied")

    def partial_copy(_source: Path, destination: Path) -> None:
        _write(destination / "SKILL.md", "partial copy")
        raise OSError("test copy failed")

    monkeypatch.setattr(install_skills, "_create_link", denied)
    monkeypatch.setattr(shutil, "copytree", partial_copy)
    with pytest.raises(OSError, match="test copy failed"):
        _run("codex")
    assert old.read_bytes() == b"old worker"
    assert not (home / ".codex/config.toml").exists()


def test_catalog_audit_only_checks_bridge(
    fake_bridge: Catalog, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_client_discovery(_harness: str) -> tuple[int, int, int]:
        pytest.fail("catalog check read client configuration")

    monkeypatch.setattr(install, "version_for", unexpected_client_discovery)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    _write(home / "xdg/opencode/opencode.json", "invalid config")

    def catalog_status() -> int:
        return install.run_install(
            None, scope="user", list_only=False, with_rules=False, asserted=None, catalog_only=True
        )

    assert catalog_status() == 0

    async def changed_schema() -> dict[str, dict[str, Any]]:
        return {**TOOLS, "join": {"type": "object", "required": ["name"]}}

    monkeypatch.setattr(install, "_local_schemas", changed_schema)
    assert catalog_status() == 1


@pytest.mark.skipif(os.name != "nt", reason="pywin32 is a native Windows tool conflict")
def test_tool_audit_reports_pywin32_distribution(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from worker_mcp import install_probe

    metadata = "Metadata-Version: 2.1\nName: pywin32\nVersion: 999\n"
    _write(home / "pywin32-999.dist-info/METADATA", metadata)
    monkeypatch.syspath_prepend(str(home))
    assert install_probe.pywin32_problem()
    monkeypatch.setattr(
        install, "source_identity", lambda: {"problem": install_probe.pywin32_problem()}
    )
    assert _run("codex", "list") == 1
    assert "reinstall with scripts/install-tool.py" in capsys.readouterr().out


@pytest.mark.parametrize("responds", [False, True])
def test_probe_terminates_tree_holding_stdout(
    responds: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from robomate.mcp_probe import ProbeError

    pids = tmp_path / "probe-pids"
    monkeypatch.setenv("FAKE_PIDS", str(pids))
    # The descendant inherits stdout. The marker identifies the actual
    # interpreter on native Windows, even when started through a venv shim.
    child = _write(
        tmp_path / "stdout-holder.py",
        CHILD_PID_RECORD + "\nimport threading\nthreading.Event().wait()\n",
    )
    parent = _write(
        tmp_path / "probe-stub.py",
        CHILD_PID_RECORD
        + """
import subprocess, threading
subprocess.Popen([sys.executable, sys.argv[1]], stdout=sys.stdout)
if sys.argv[2] == "respond":
    sys.exit(subprocess.call(
        [sys.argv[3], "mcp", "--harness", "codex"],
        stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr,
    ))
threading.Event().wait()
""",
    )
    argv = [sys.executable, str(parent), str(child), "respond" if responds else "wait", str(CLI)]
    try:
        if responds:
            assert probe(argv, tmp_path, timeout=LIVENESS_S).schemas
        else:
            with pytest.raises(ProbeError, match="timed out"):
                probe(argv, tmp_path, timeout=LIVENESS_S / 10)
        assert str(child) in pids.read_text(encoding="utf-8")
        wait_until_sync(lambda: not live_own_pids(pids), "probe process tree has exited")
    finally:
        kill_own(pids)


@pytest.mark.parametrize(
    ("harness", "mode", "entry", "expected"),
    [
        ("claude-code", "print", {"timeout": 1700000}, "timeout must allow"),
        ("claude-code", "print", {"timeout": 1800000}, "exceeds timeout"),
        ("claude-code", "print", {"timeout": 1900000}, ""),
        ("codex", "headless", {}, "tool_timeout_sec must allow"),
        ("opencode", "headless", {"timeout": {"execution": 1900000}}, ""),
        ("antigravity", "headless", {"timeoutSeconds": -1}, ""),
        ("antigravity", "headless", {"timeoutSeconds": 0}, "timeoutSeconds must allow"),
    ],
)
def test_audit_timeout_profile(
    harness: str, mode: str, entry: dict[str, Any], expected: str
) -> None:
    from robomate.mcp_timeouts import timeout_problems

    entry["environment" if harness == "opencode" else "env"] = {"HUB_MCP_TIMEOUT_S": "1900"}
    result = timeout_problems(harness, entry, mode)
    assert any(expected in problem for problem in result) if expected else result == []


def test_opencode_timeout_problems_name_the_execution_subfield() -> None:
    """#878 r1-1: both audit messages name the 2.x object's execution timeout."""
    from robomate.mcp_timeouts import timeout_problems

    entry = {
        "timeout": {"startup": 1900000, "catalog": 1900000, "execution": 1800000},
        "environment": {"HUB_MCP_TIMEOUT_S": "1900"},
    }
    assert timeout_problems("opencode", entry, "headless") == [
        "timeout.execution must allow at least 1815 s",
        "HUB_MCP_TIMEOUT_S=1900 s exceeds timeout.execution (1800 s)",
    ]
    scalar = {"timeout": 1900000, "environment": {"HUB_MCP_TIMEOUT_S": "1900"}}
    assert timeout_problems("opencode", scalar, "headless") == []


def test_opencode_legacy_scalar_timeout_keeps_the_outer_name() -> None:
    """#878 r1-2: a deprecated 1.x scalar is named timeout, not timeout.execution."""
    from robomate.mcp_timeouts import timeout_problems

    entry = {"timeout": 5000, "environment": {"HUB_MCP_TIMEOUT_S": "1900"}}
    assert timeout_problems("opencode", entry, "headless") == [
        "timeout must allow at least 1815 s",
        "HUB_MCP_TIMEOUT_S=1900 s exceeds timeout (5 s)",
    ]


def test_opencode_timeout_report_matches_the_installed_object() -> None:
    """#878: --list prints the three subfields that install writes."""
    entry = {
        "timeout": {"startup": 1900000, "catalog": 1900000, "execution": 1900000},
        "environment": {"HUB_MCP_TIMEOUT_S": "1900"},
    }
    assert install._timeout_report("opencode", entry) == (
        "timeout startup=1900000, catalog=1900000, execution=1900000; bridge timeout 1900"
    )


def test_project_skill_tracked_conflict(
    fake_bridge: Catalog, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    locked = _write(project / ".agents/skills/worker/SKILL.md", "tracked skill")
    _git(project, "add", ".agents/skills/worker/SKILL.md")
    with pytest.raises(ValueError, match="tracked skill conflict"):
        _run("codex", scope="project")
    assert locked.read_bytes() == b"tracked skill"
    assert not (project / ".codex/config.toml").exists()


def test_shared_skill_links_retarget_when_sources_agree(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#838 test 1: shared links to another checkout move to the bridge source."""
    from robomate import install_skills

    versions = {"claude-code": (2, 1, 332), "codex": (0, 171, 0), "opencode": (2, 4, 1)}
    monkeypatch.setattr(install, "version_for", versions.get)
    for harness in ("claude-code", "codex", "opencode"):
        assert _run(harness) == 0
    canonical = Path(fake_bridge.source["skills"])
    stale = tmp_path / "other checkout/skills"
    shared_roots = (home / ".claude/skills", home / ".agents/skills")
    for root in shared_roots:
        for name in ("worker", "alice-orchestrator"):
            install_skills._remove(root / name)
            _write(stale / name / "SKILL.md", "other checkout")
            install_skills._create_link(stale / name, root / name)
    capsys.readouterr()

    assert _run("claude-code") == 0
    report = capsys.readouterr().out
    assert "also serves opencode" in report
    for name in ("worker", "alice-orchestrator"):
        assert (home / ".claude/skills" / name).resolve() == canonical / name
    assert any(
        install_skills._present(backup / "0" / "worker")
        for backup in install._backup_root().glob("skills-*")
    )

    assert _run("codex") == 0
    assert _run("opencode") == 0
    for root in shared_roots:
        for name in ("worker", "alice-orchestrator"):
            assert (root / name).resolve() == canonical / name
    assert (
        install.run_install(None, scope="user", list_only=True, with_rules=False, asserted=None)
        == 0
    )


def test_shared_skill_link_refuses_when_sources_differ(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#838 test 2: a sharing harness on another source blocks the retarget."""
    from robomate import install_skills

    versions = {"claude-code": (2, 1, 332), "opencode": (2, 4, 1)}
    monkeypatch.setattr(install, "version_for", versions.get)
    assert _run("claude-code") == 0
    assert _run("opencode") == 0
    other = tmp_path / "other checkout"
    (other / "skills").mkdir(parents=True)
    config = mcp_discovery.opencode_home() / "opencode.json"
    data = jsonc_object(config.read_text(encoding="utf-8"))
    data["mcp"]["servers"]["robomate"]["command"] = [
        "uv",
        "run",
        "--locked",
        "--project",
        str(other),
        "robomate",
        "mcp",
        "--harness",
        "opencode",
    ]
    config.write_text(json.dumps(data), encoding="utf-8")
    baseline = config.read_bytes()
    shared = home / ".claude/skills/worker"
    stale = tmp_path / "old checkout/skills/worker"
    _write(stale / "SKILL.md", "old checkout")
    install_skills._remove(shared)
    install_skills._create_link(stale, shared)

    with pytest.raises(ValueError) as error:
        _run("claude-code")

    message = str(error.value)
    assert "shared by claude-code and opencode" in message
    assert f"claude-code expects {Path(fake_bridge.source['skills']) / 'worker'}" in message
    assert f"opencode expects {other / 'skills' / 'worker'} from its user-scope entry" in message
    assert f"points to {stale.resolve()}" in message
    assert "robomate install opencode --scope user" in message
    assert shared.resolve() == stale.resolve()
    assert config.read_bytes() == baseline


def test_shared_skill_link_refuses_unreadable_harness_source(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#838: an unreadable sharing config cannot prove agreement, so it refuses."""
    from robomate import install_skills

    versions = {"claude-code": (2, 1, 332), "opencode": (2, 4, 1)}
    monkeypatch.setattr(install, "version_for", versions.get)
    assert _run("claude-code") == 0
    assert _run("opencode") == 0
    mcp_discovery.opencode_home().joinpath("opencode.json").write_text(
        "{not json", encoding="utf-8"
    )
    shared = home / ".claude/skills/worker"
    stale = tmp_path / "stale checkout/skills/worker"
    _write(stale / "SKILL.md", "old checkout")
    install_skills._remove(shared)
    install_skills._create_link(stale, shared)

    with pytest.raises(ValueError) as error:
        _run("claude-code")

    assert "opencode expects an unresolved source" in str(error.value)
    assert "fix opencode's robomate entry" in str(error.value)
    assert shared.resolve() == stale.resolve()


def test_shared_skill_link_resolves_a_pinned_harness_source(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#838: a pinned sharing harness resolves from the executable its entry uses."""
    from robomate import install_skills

    versions = {"claude-code": (2, 1, 332), "opencode": (2, 4, 1)}
    monkeypatch.setattr(install, "version_for", versions.get)
    assert _run("claude-code") == 0
    assert _run("opencode") == 0
    other = tmp_path / "bin/robomate"
    other.parent.mkdir()
    other.write_text("", encoding="utf-8")
    other_skills = tmp_path / "pinned checkout/skills"
    _write(other_skills / "worker/SKILL.md", "pinned checkout")
    config = mcp_discovery.opencode_home() / "opencode.json"

    def pin(executable: Path) -> None:
        config.write_text(
            json.dumps(
                {
                    "mcp": {
                        "servers": {
                            "robomate": {
                                "type": "local",
                                "command": [str(executable), "mcp", "--harness", "opencode"],
                            }
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

    def pinned_probe(argv: list[str], cwd: Path, **kwargs: Any) -> Catalog:
        if argv[0] == str(other):
            return Catalog(
                {"name": "robomate"},
                {**fake_bridge.source, "skills": str(other_skills)},
                TOOLS,
                [],
            )
        return fake_bridge

    monkeypatch.setattr(install, "probe", pinned_probe)
    shared = home / ".claude/skills/worker"
    stale = tmp_path / "old checkout/skills/worker"
    _write(stale / "SKILL.md", "old checkout")

    pin(CLI)
    install_skills._remove(shared)
    install_skills._create_link(stale, shared)
    assert _run("claude-code") == 0
    assert shared.resolve() == Path(fake_bridge.source["skills"]) / "worker"

    pin(other)
    install_skills._remove(shared)
    install_skills._create_link(stale, shared)
    with pytest.raises(ValueError) as error:
        _run("claude-code")

    assert f"opencode expects {other_skills / 'worker'}" in str(error.value)
    assert shared.resolve() == stale.resolve()


@pytest.mark.parametrize(
    "extra",
    [
        {"environment": {"PATH": "/other checkout/.venv/bin"}},
        {"cwd": "/other checkout"},
    ],
    ids=["environment", "cwd"],
)
def test_shared_skill_link_refuses_a_portable_entry_with_launch_settings(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra: dict[str, Any],
) -> None:
    """#838 r1-1: a portable command with its own PATH or cwd is not the same source."""
    from robomate import install_skills

    versions = {"claude-code": (2, 1, 332), "opencode": (2, 4, 1)}
    monkeypatch.setattr(install, "version_for", versions.get)
    assert _run("claude-code") == 0
    assert _run("opencode") == 0
    config = mcp_discovery.opencode_home() / "opencode.json"
    data = jsonc_object(config.read_text(encoding="utf-8"))
    data["mcp"]["servers"]["robomate"].update(extra)
    config.write_text(json.dumps(data), encoding="utf-8")
    shared = home / ".claude/skills/worker"
    stale = tmp_path / "old checkout/skills/worker"
    _write(stale / "SKILL.md", "old checkout")
    install_skills._remove(shared)
    install_skills._create_link(stale, shared)

    with pytest.raises(ValueError) as error:
        _run("claude-code")

    message = str(error.value)
    assert "opencode expects an unresolved source" in message
    assert "own transport, working directory, or environment" in message
    assert "fix opencode's robomate entry" in message
    assert shared.resolve() == stale.resolve()


def test_shared_skill_refusal_names_the_project_scope(
    fake_bridge: Catalog,
    home: Path,
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#838 r1-2: the next step uses the scope of the entry that decides the source."""
    from robomate import install_skills

    versions = {"claude-code": (2, 1, 332), "opencode": (2, 4, 1)}
    monkeypatch.setattr(install, "version_for", versions.get)
    assert _run("claude-code") == 0
    assert _run("opencode") == 0
    other = tmp_path / "other checkout"
    (other / "skills").mkdir(parents=True)
    _write(
        project / "opencode.json",
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "robomate": {
                            "type": "local",
                            "command": [
                                "uv",
                                "run",
                                "--locked",
                                "--project",
                                str(other),
                                "robomate",
                                "mcp",
                                "--harness",
                                "opencode",
                            ],
                        }
                    }
                }
            }
        ),
    )
    shared = home / ".claude/skills/worker"
    stale = tmp_path / "old checkout/skills/worker"
    _write(stale / "SKILL.md", "old checkout")
    install_skills._remove(shared)
    install_skills._create_link(stale, shared)

    with pytest.raises(ValueError) as error:
        _run("claude-code")

    message = str(error.value)
    assert f"opencode expects {other / 'skills' / 'worker'} from its project-scope entry" in message
    assert "robomate uninstall opencode --scope project" in message
    assert "robomate install opencode --scope project" in message
    assert shared.resolve() == stale.resolve()


def test_non_primary_shared_root_retargets_instead_of_removing(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#838 r1-3: opencode retargets ~/.claude/skills, which claude-code also uses."""
    from robomate import install_skills

    versions = {"claude-code": (2, 1, 332), "opencode": (2, 4, 1)}
    monkeypatch.setattr(install, "version_for", versions.get)
    assert _run("opencode") == 0
    assert _run("claude-code") == 0
    canonical = Path(fake_bridge.source["skills"])
    stale = tmp_path / "old checkout/skills"
    for name in ("worker", "alice-orchestrator"):
        path = home / ".claude/skills" / name
        install_skills._remove(path)
        _write(stale / name / "SKILL.md", "old checkout")
        install_skills._create_link(stale / name, path)

    assert _run("opencode") == 0

    for name in ("worker", "alice-orchestrator"):
        assert (home / ".claude/skills" / name).resolve() == canonical / name


def test_shared_skill_link_uses_the_layered_effective_entry(
    fake_bridge: Catalog,
    home: Path,
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#838 r1-4: the merged entry decides the source, not only the highest layer."""
    from robomate import install_skills

    versions = {"claude-code": (2, 1, 332), "opencode": (2, 4, 1)}
    monkeypatch.setattr(install, "version_for", versions.get)
    assert _run("claude-code") == 0
    assert _run("opencode") == 0
    other = tmp_path / "other checkout"
    (other / "skills").mkdir(parents=True)
    config = mcp_discovery.opencode_home() / "opencode.json"
    data = jsonc_object(config.read_text(encoding="utf-8"))
    data["mcp"]["servers"]["robomate"]["command"] = [
        "uv",
        "run",
        "--locked",
        "--project",
        str(other),
        "robomate",
        "mcp",
        "--harness",
        "opencode",
    ]
    config.write_text(json.dumps(data), encoding="utf-8")
    _write(
        project / "opencode.json",
        json.dumps({"mcp": {"servers": {"robomate": {"timeout": 1800000}}}}),
    )
    shared = home / ".claude/skills/worker"
    stale = tmp_path / "old checkout/skills/worker"
    _write(stale / "SKILL.md", "old checkout")
    install_skills._remove(shared)
    install_skills._create_link(stale, shared)

    with pytest.raises(ValueError) as error:
        _run("claude-code")

    message = str(error.value)
    assert f"opencode expects {other / 'skills' / 'worker'} from its user-scope entry" in message
    assert f"update the robomate entry at project ({project / 'opencode.json'})" in message
    assert "--scope" not in message
    assert shared.resolve() == stale.resolve()

    _write(
        project / "opencode.json",
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "robomate": {
                            "type": "local",
                            "command": ["robomate", "mcp", "--harness", "opencode"],
                        }
                    }
                }
            }
        ),
    )
    assert _run("claude-code") == 0
    assert (home / ".claude/skills/worker").resolve() == Path(
        fake_bridge.source["skills"]
    ) / "worker"


def test_shared_skill_refusal_names_a_read_only_entry(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#838 r2-2: an entry outside user/project scope gets a manual update step."""
    from robomate import install_skills

    versions = {"claude-code": (2, 1, 332), "opencode": (2, 4, 1)}
    monkeypatch.setattr(install, "version_for", versions.get)
    assert _run("claude-code") == 0
    custom = tmp_path / "custom opencode"
    custom.mkdir()
    other = tmp_path / "other checkout"
    (other / "skills").mkdir(parents=True)
    _write(
        custom / "opencode.json",
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "robomate": {
                            "type": "local",
                            "command": [
                                "uv",
                                "run",
                                "--locked",
                                "--project",
                                str(other),
                                "robomate",
                                "mcp",
                                "--harness",
                                "opencode",
                            ],
                        }
                    }
                }
            }
        ),
    )
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(custom))
    shared = home / ".claude/skills/worker"
    stale = tmp_path / "old checkout/skills/worker"
    _write(stale / "SKILL.md", "old checkout")
    install_skills._remove(shared)
    install_skills._create_link(stale, shared)

    with pytest.raises(ValueError) as error:
        _run("claude-code")

    message = str(error.value)
    assert f"opencode expects {other / 'skills' / 'worker'}" in message
    assert (
        f"update the robomate entry at OPENCODE_CONFIG_DIR ({custom / 'opencode.json'})" in message
    )
    assert "--scope None" not in message
    assert shared.resolve() == stale.resolve()


@pytest.mark.parametrize(
    "entry", [True, False, 7, "robomate"], ids=["true", "false", "number", "string"]
)
def test_shared_skill_link_refuses_a_scalar_harness_entry(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry: object,
) -> None:
    """#838 r3-1: a scalar robomate entry is refused, not a TypeError traceback."""
    from robomate import install_skills

    versions = {"claude-code": (2, 1, 332), "opencode": (2, 4, 1)}
    monkeypatch.setattr(install, "version_for", versions.get)
    assert _run("claude-code") == 0
    assert _run("opencode") == 0
    config = mcp_discovery.opencode_home() / "opencode.json"
    data = jsonc_object(config.read_text(encoding="utf-8"))
    data["mcp"]["servers"]["robomate"] = entry
    config.write_text(json.dumps(data), encoding="utf-8")
    shared = home / ".claude/skills/worker"
    stale = tmp_path / "old checkout/skills/worker"
    _write(stale / "SKILL.md", "old checkout")
    install_skills._remove(shared)
    install_skills._create_link(stale, shared)

    with pytest.raises(ValueError) as error:
        _run("claude-code")

    message = str(error.value)
    assert "opencode expects an unresolved source" in message
    assert "not a server object" in message
    assert shared.resolve() == stale.resolve()


def test_shared_skill_retarget_rolls_back_after_config_failure(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#838 test 3: a failure after retargeting restores the original link."""
    from robomate import install_skills

    versions = {"claude-code": (2, 1, 332), "opencode": (2, 4, 1)}
    monkeypatch.setattr(install, "version_for", versions.get)
    assert _run("claude-code") == 0
    assert _run("opencode") == 0
    stale = tmp_path / "old checkout/skills"
    for name in ("worker", "alice-orchestrator"):
        path = home / ".claude/skills" / name
        install_skills._remove(path)
        _write(stale / name / "SKILL.md", "old checkout")
        install_skills._create_link(stale / name, path)
    created: list[Path] = []
    create_link = install_skills._create_link

    def record(source: Path, destination: Path) -> None:
        created.append(destination)
        create_link(source, destination)

    def failed(*_args: object, **_kwargs: object) -> None:
        raise OSError("test config write failed")

    monkeypatch.setattr(install_skills, "_create_link", record)
    monkeypatch.setattr(install, "apply_updates", failed)

    with pytest.raises(OSError, match="test config write failed"):
        _run("claude-code")

    assert created == [home / ".claude/skills/worker", home / ".claude/skills/alice-orchestrator"]
    for name in ("worker", "alice-orchestrator"):
        assert (home / ".claude/skills" / name).resolve() == (stale / name).resolve()


def test_source_identity_never_inherits_the_mcp_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#814 r1-1: git children during a live join must not read MCP stdin."""

    root = tmp_path / "robomate"
    package = root / "packages" / "worker_mcp" / "src" / "worker_mcp"
    package.mkdir(parents=True)
    (root / "uv.lock").write_text("", encoding="utf-8")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    class FakeSubprocess:
        DEVNULL = subprocess.DEVNULL
        SubprocessError = subprocess.SubprocessError

        @staticmethod
        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append((argv, kwargs))
            stdout = "a" * 40 + "\n" if "rev-parse" in argv else ""
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(install_probe, "__file__", str(package / "install_probe.py"))
    monkeypatch.setattr(install_probe, "version", lambda _: "0.1.0")
    monkeypatch.setattr(install_probe, "subprocess", FakeSubprocess)
    monkeypatch.setattr(install_probe, "source_revision", lambda _: "a" * 40)

    identity = install_probe.source_identity()

    assert identity["revision"] == "a" * 40
    assert identity["dirty"] is False
    assert [argv[0] for argv, _ in calls] == ["git"]
    assert all(kwargs["stdin"] is subprocess.DEVNULL for _, kwargs in calls)
    assert all(kwargs["encoding"] == "utf-8" for _, kwargs in calls)


def _legacy_codex_config(path: Path, checkout: Path) -> bytes:
    args = ["run", "--locked", "--project", str(checkout)]
    args += ["robomate", "mcp", "--harness", "codex"]
    lines = [
        "[mcp_servers.robomate]",
        'command = "uv"',
        "args = [" + ", ".join(json.dumps(value) for value in args) + "]",
        "startup_timeout_sec = 123",
        "",
    ]
    for name in TOOLS:
        lines.extend([f"[mcp_servers.robomate.tools.{name}]", 'approval_mode = "approve"'])
        if name == "join":
            lines.append("output_token_limit = 321")
    lines.extend(
        [
            "",
            "[mcp_servers.robomate.tools.retired]",
            'approval_mode = "approve"',
        ]
    )
    return _write(path, "\n".join(lines) + "\n").read_bytes()


def test_install_migrates_a_legacy_checkout_pin(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#831 test 1: a legacy pin migrates to the portable entry, keeping approvals."""
    monkeypatch.setattr(
        install, "version_for", lambda harness: (0, 171, 0) if harness == "codex" else None
    )
    legacy = tmp_path / "legacy checkout"
    config = home / ".codex/config.toml"
    original = _legacy_codex_config(config, legacy)
    projected = install._short_path(config)

    assert _run(None, check_all=True) == 1
    report = capsys.readouterr().out
    assert "codex" in report
    assert "STALE" in report
    assert "fix: robomate install codex" in report

    assert _run("codex") == 0
    output = capsys.readouterr().out
    assert "migrated: replaced the legacy checkout pin" in output
    entry = Snapshot.read(config).config()["mcp_servers"]["robomate"]
    assert entry["command"] == "robomate"
    assert entry["args"] == ["mcp", "--harness", "codex"]
    assert entry["startup_timeout_sec"] == 123
    assert entry["tools"] == {
        "join": {"approval_mode": "approve", "output_token_limit": 321},
        "whoami": {"approval_mode": "approve"},
        "retired": {"approval_mode": "approve"},
    }
    assert [path.read_bytes() for path in _backups()] == [original]
    for name in ("worker", "alice-orchestrator"):
        assert (home / ".agents/skills" / name).resolve() == Path(
            fake_bridge.source["skills"]
        ) / name

    assert _run("codex", "list") == 0
    listing = capsys.readouterr().out
    assert listing.startswith("Bridge: ")
    assert "codex" in listing and " OK " in listing and "current in user scope" in listing
    assert "portable PATH candidate" not in listing
    assert "bridge budget" not in listing
    assert str(home) not in listing

    assert _run("codex", "list", verbose=True) == 0
    detail = capsys.readouterr().out
    assert f"effective entry: user ({projected})" in detail
    assert "bridge timeout 1900" in detail

    assert _run(None, "list") == 0
    listing = capsys.readouterr().out
    assert listing.count("Bridge:") == 1
    assert len(listing.splitlines()) == 1 + len(mcp_discovery.HARNESSES)

    assert _run(None, check_all=True) == 0
    summary = capsys.readouterr().out
    assert "All detected harnesses are current." in summary


def test_install_refuses_a_legacy_migration_without_the_intended_bridge(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#831: the refusal names how to make the intended bridge available."""
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    config = home / ".codex/config.toml"
    original = _legacy_codex_config(config, tmp_path / "legacy checkout")
    fake_bridge.source["checkout"] = str(tmp_path / "other checkout")

    with pytest.raises(ValueError, match=r"cannot migrate .*first one on the harness PATH"):
        _run("codex")

    assert config.read_bytes() == original
    assert not _backups()


def test_check_all_requires_a_probeable_bridge(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#831 test 3: no robomate on PATH is an exit-2 probe failure."""
    real_which = shutil.which
    monkeypatch.setattr(
        install,
        "version_for",
        lambda _: pytest.fail("check-all probed client configuration without a bridge"),
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            shutil,
            "which",
            lambda name, **kw: None if name == "robomate" else real_which(name, **kw),
        )
        assert _run(None, check_all=True) == 2
    assert "cannot probe the robomate bridge" in capsys.readouterr().out


def test_check_all_quiet_and_require(
    fake_bridge: Catalog,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#831 test 4: quiet succeeds silently and --require fails on undetected."""
    monkeypatch.setattr(
        install, "version_for", lambda harness: (0, 171, 0) if harness == "codex" else None
    )
    assert _run("codex") == 0
    capsys.readouterr()

    assert _run(None, check_all=True, quiet=True) == 0
    assert capsys.readouterr().out == ""

    assert _run(None, check_all=True, required=("devin",)) == 1
    required = capsys.readouterr().out
    assert "devin" in required and "NOT DETECTED" in required and "(required)" in required
    assert "fix: install devin and rerun" in required
    assert "Some harnesses need attention." in required

    assert _run(None, check_all=True, required=("codex",)) == 0


def test_check_all_reports_a_missing_entry_and_the_native_gap(
    fake_bridge: Catalog,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#831: a detected harness without an entry is MISSING; native checks are named."""
    versions = {"codex": (0, 171, 0), "opencode": (2, 4, 1)}
    monkeypatch.setattr(install, "version_for", versions.get)
    assert _run("codex") == 0
    capsys.readouterr()

    assert _run(None, check_all=True, verbose=True) == 1
    summary = capsys.readouterr().out
    assert "opencode" in summary and "MISSING" in summary
    assert "fix: robomate install opencode" in summary
    assert "effective entry: user" in summary
    assert "does not run a harness-native connection check" in summary
    assert "claude mcp get robomate" in summary


def test_migration_retargets_shared_skill_links_from_the_legacy_checkout(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#831 / #838: migration moves shared links off the checkout it replaced."""
    from robomate import install_skills

    versions = {
        "claude-code": (2, 1, 332),
        "codex": (0, 171, 0),
        "opencode": (2, 4, 1),
    }
    monkeypatch.setattr(install, "version_for", versions.get)
    legacy = tmp_path / "legacy checkout"
    legacy_skills = legacy / "skills"
    for name in install_skills.CURRENT_SKILLS:
        _write(legacy_skills / name / "SKILL.md", "legacy checkout")
    for root in (home / ".claude/skills", home / ".agents/skills"):
        root.mkdir(parents=True)
        for name in install_skills.CURRENT_SKILLS:
            install_skills._create_link(legacy_skills / name, root / name)

    def legacy_args(harness: str) -> list[str]:
        return [
            "uv",
            "run",
            "--locked",
            "--project",
            str(legacy),
            "robomate",
            "mcp",
            "--harness",
            harness,
        ]

    _write(
        home / ".claude.json",
        json.dumps(
            {
                "mcpServers": {
                    "robomate": {
                        "command": "uv",
                        "args": legacy_args("claude-code")[1:],
                        "type": "stdio",
                    }
                }
            }
        ),
    )
    _legacy_codex_config(home / ".codex/config.toml", legacy)
    opencode = mcp_discovery.opencode_home() / "opencode.json"
    _write(
        opencode,
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "robomate": {
                            "type": "local",
                            "command": legacy_args("opencode"),
                        }
                    }
                }
            }
        ),
    )

    canonical = Path(fake_bridge.source["skills"])
    assert _run("claude-code") == 0
    report = capsys.readouterr().out
    assert "also serves opencode" in report
    assert (home / ".claude/skills/worker").resolve() == canonical / "worker"

    assert _run("codex") == 0
    report = capsys.readouterr().out
    assert "also serves opencode" in report
    assert (home / ".agents/skills/worker").resolve() == canonical / "worker"

    assert _run("opencode") == 0
    assert _run(None, check_all=True) == 0


def test_check_all_exits_2_on_an_unreadable_config(
    fake_bridge: Catalog,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#831: an unreadable harness config is a cannot-probe result."""
    monkeypatch.setattr(
        install, "version_for", lambda harness: (0, 171, 0) if harness == "codex" else None
    )
    _write(home / ".codex/config.toml", "[mcp_servers.robomate\n")

    assert _run(None, check_all=True) == 2
    summary = capsys.readouterr().out
    assert "codex" in summary and "STALE" in summary
    assert f"cannot read {install._short_path(home / '.codex/config.toml')}" in summary
    assert "Could not probe one or more harnesses." in summary


def test_codex_migration_preserves_non_default_approvals_and_retired_tools(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#831 r1-2/r2-2: migration changes the launch command, not tool policy."""
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    config = home / ".codex/config.toml"
    _legacy_codex_config(config, tmp_path / "legacy checkout")
    document = Snapshot.read(config)
    data = document.config()
    tools = data["mcp_servers"]["robomate"]["tools"]
    tools["join"]["approval_mode"] = "prompt"
    tools["whoami"]["approval_mode"] = "deny"
    _write(config, document.update(data))

    assert _run("codex") == 0
    entry = Snapshot.read(config).config()["mcp_servers"]["robomate"]
    assert entry["command"] == "robomate"
    assert entry["startup_timeout_sec"] == 123
    assert entry["tools"]["join"]["approval_mode"] == "prompt"
    assert entry["tools"]["whoami"]["approval_mode"] == "deny"
    assert entry["tools"]["retired"] == {"approval_mode": "approve"}

    assert _run("codex", "list") == 1
    listing = capsys.readouterr().out
    review = (
        f"review approval_mode for join, whoami in {install._short_path(config)}; "
        'set "approve" for tools that should run unattended'
    )
    assert review in listing
    assert "fix: robomate install codex" not in listing

    assert _run("codex") == 0
    again = Snapshot.read(config).config()["mcp_servers"]["robomate"]
    assert again["tools"]["join"]["approval_mode"] == "prompt"
    assert again["tools"]["whoami"]["approval_mode"] == "deny"
    assert _run("codex", "list") == 1
    assert review in capsys.readouterr().out


def test_check_all_shares_the_catalog_check_when_project_names_another_source(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#831 r1-3: --check-all must catch catalog drift for an asserted checkout too."""
    monkeypatch.setattr(
        install, "version_for", lambda harness: (0, 171, 0) if harness == "codex" else None
    )
    assert _run("codex") == 0
    capsys.readouterr()

    asserted = tmp_path / "asserted checkout"
    (asserted / "packages/worker_mcp/src/worker_mcp").mkdir(parents=True)
    (asserted / "packages/worker_mcp/src/worker_mcp/main.py").write_text("", encoding="utf-8")
    (asserted / "uv.lock").write_text("", encoding="utf-8")
    fake_bridge.source["checkout"] = str(asserted)

    async def changed_schema() -> dict[str, dict[str, Any]]:
        return {**TOOLS, "join": {"type": "object", "required": ["name"]}}

    monkeypatch.setattr(install, "_local_schemas", changed_schema)
    assert _run(None, check_all=True, asserted=asserted) == 1
    summary = capsys.readouterr().out
    assert "bridge catalog or input schemas differ" in summary
    assert "fix: install the robomate build that matches the asserted checkout" in summary

    assert install.audit_catalog("codex", Path.cwd(), asserted) == 1
    assert "catalog or input schemas differ" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("harness", "version", "component"),
    [
        ("codex", (0, 171, 0), None),
        ("opencode", (2, 4, 1), "startup"),
        ("opencode", (2, 4, 1), "catalog"),
    ],
    ids=["codex-startup", "opencode-startup", "opencode-catalog"],
)
def test_an_invalid_timeout_setting_is_stale_and_repaired(
    fake_bridge: Catalog,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    harness: str,
    version: tuple[int, int, int],
    component: str | None,
) -> None:
    """#831 r2-1: every timeout field is validated, not only the call timeout."""
    monkeypatch.setattr(install, "version_for", lambda name: version if name == harness else None)
    assert _run(harness) == 0
    capsys.readouterr()

    config = mcp_discovery.user_paths(harness)[0]
    document = Snapshot.read(config)
    data = document.config()
    if harness == "codex":
        entry = data["mcp_servers"]["robomate"]
        entry["startup_timeout_sec"] = "not-a-timeout"
        message = "startup_timeout_sec must be a positive number"
    else:
        entry = data["mcp"]["servers"]["robomate"]
        assert component is not None
        entry["timeout"][component] = "not-a-timeout"
        message = f"timeout.{component} must be a positive number"
    _write(config, document.update(data))

    assert _run(harness, "list") == 1
    listing = capsys.readouterr().out
    assert message in listing
    assert f"fix: robomate install {harness}" in listing

    assert _run(harness) == 0
    repaired = Snapshot.read(config).config()
    if harness == "codex":
        value = repaired["mcp_servers"]["robomate"]["startup_timeout_sec"]
    else:
        value = repaired["mcp"]["servers"]["robomate"]["timeout"][component]
    assert isinstance(value, int) and value > 0
    assert _run(harness, "list") == 0


def test_audit_accepts_a_valid_explicit_opencode_component_timeout(
    fake_bridge: Catalog,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#831 r2-1: the new component validation does not reject a positive 123."""
    monkeypatch.setattr(
        install, "version_for", lambda name: (2, 4, 1) if name == "opencode" else None
    )
    assert _run("opencode") == 0

    config = mcp_discovery.user_paths("opencode")[0]
    document = Snapshot.read(config)
    data = document.config()
    data["mcp"]["servers"]["robomate"]["timeout"]["startup"] = 123
    _write(config, document.update(data))

    assert _run("opencode", "list") == 0
    entry = Snapshot.read(config).config()["mcp"]["servers"]["robomate"]
    assert entry["timeout"]["startup"] == 123


def test_list_fix_uses_the_effective_project_scope(
    fake_bridge: Catalog,
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#831 r1-4: the printed fix must be the command that migrates this entry."""
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    config = project / ".codex/config.toml"
    _legacy_codex_config(config, tmp_path / "legacy checkout")

    assert _run("codex", "list") == 1
    listing = capsys.readouterr().out
    assert "fix: robomate install codex --scope project" in listing
    assert "fix: robomate install codex\n" not in listing

    assert _run("codex", scope="project") == 0
    entry = Snapshot.read(config).config()["mcp_servers"]["robomate"]
    assert entry["command"] == "robomate"


def test_list_fix_names_a_read_only_entry_instead_of_an_install_command(
    fake_bridge: Catalog,
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#831 r1-4: a read-only entry gets a concrete file action, not a bad install."""
    monkeypatch.setattr(install, "version_for", lambda _: (2, 1, 332))
    args = ["run", "--locked", "--project", str(tmp_path / "legacy checkout")]
    args += ["robomate", "mcp", "--harness", "claude-code"]
    ancestor = _write(
        project.parent / ".mcp.json",
        json.dumps({"mcpServers": {"robomate": {"command": "uv", "args": args, "type": "stdio"}}}),
    )

    assert _run("claude-code", "list") == 1
    listing = capsys.readouterr().out
    assert f"fix: edit or remove the robomate entry in {install._short_path(ancestor)}" in listing


def test_check_all_quiet_suppresses_harness_path_warnings(
    fake_bridge: Catalog,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#831 r1-5: a successful quiet check writes nothing to either stream."""
    monkeypatch.setattr(
        install, "version_for", lambda harness: (0, 171, 0) if harness == "codex" else None
    )
    monkeypatch.setattr(install, "source_identity", lambda: fake_bridge.source)
    assert _run("codex") == 0
    capsys.readouterr()

    venv_bin = CLI.parent
    operator_bin = home / "operator bin"
    operator_bin.mkdir()
    (operator_bin / CLI.name).touch()
    (operator_bin / CLI.name).chmod(0o700)
    monkeypatch.setenv("VIRTUAL_ENV", str(venv_bin.parent))
    monkeypatch.setenv("UV_RUN_RECURSION_DEPTH", "2")
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, (venv_bin, venv_bin, operator_bin))))

    assert _run(None, check_all=True, quiet=True) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""

    assert _run(None, check_all=True) == 0
    assert "cannot tell" in capsys.readouterr().err


def test_default_prompt_approval_gets_a_review_action(
    fake_bridge: Catalog,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#831 r2-2: a preserved default approval policy gets a review action too."""
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    assert _run("codex") == 0
    capsys.readouterr()

    config = home / ".codex/config.toml"
    document = Snapshot.read(config)
    data = document.config()
    entry = data["mcp_servers"]["robomate"]
    entry.pop("tools", None)
    entry["default_tools_approval_mode"] = "prompt"
    _write(config, document.update(data))

    review = (
        f'review default_tools_approval_mode = "prompt" in {install._short_path(config)}; '
        'set "approve" for tools that should run unattended'
    )
    assert _run("codex", "list") == 1
    listing = capsys.readouterr().out
    assert review in listing
    assert "fix: robomate install codex" not in listing

    assert _run("codex") == 0
    after = Snapshot.read(config).config()["mcp_servers"]["robomate"]
    assert after["default_tools_approval_mode"] == "prompt"
    assert _run("codex", "list") == 1
    assert review in capsys.readouterr().out


@pytest.mark.parametrize("harness", ["codex", "opencode"])
def test_legacy_migration_repairs_an_invalid_timeout_component(
    fake_bridge: Catalog,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
) -> None:
    """#831 r2-1: migration replaces an invalid component while keeping valid ones."""
    versions = {"codex": (0, 171, 0), "opencode": (2, 4, 1)}
    monkeypatch.setattr(install, "version_for", versions.get)
    if harness == "codex":
        config = home / ".codex/config.toml"
        _legacy_codex_config(config, tmp_path / "legacy checkout")
        document = Snapshot.read(config)
        data = document.config()
        data["mcp_servers"]["robomate"]["startup_timeout_sec"] = "not-a-timeout"
        _write(config, document.update(data))
    else:
        config = mcp_discovery.user_paths("opencode")[0]
        legacy = ["uv", "run", "--locked", "--project", str(tmp_path / "legacy checkout")]
        legacy += ["robomate", "mcp", "--harness", "opencode"]
        data = {
            "mcp": {
                "servers": {
                    "robomate": {
                        "type": "local",
                        "command": legacy,
                        "timeout": {
                            "startup": "not-a-timeout",
                            "catalog": 1800000,
                            "execution": 1900000,
                        },
                    }
                }
            }
        }
        _write(config, json.dumps(data))

    assert _run(harness) == 0
    entry = Snapshot.read(config).config()
    if harness == "codex":
        value = entry["mcp_servers"]["robomate"]["startup_timeout_sec"]
        assert isinstance(value, int) and value > 0
    else:
        timeout = entry["mcp"]["servers"]["robomate"]["timeout"]
        assert isinstance(timeout["startup"], int) and timeout["startup"] > 0
        assert timeout["catalog"] == 1800000
        assert timeout["execution"] == 1900000
    assert _run(harness, "list") == 0


def _trusted_codex_project(home: Path, project: Path) -> None:
    config = home / ".codex/config.toml"
    document = Snapshot.read(config)
    data = document.config()
    data["projects"] = {str(project): {"trust_level": "trusted"}}
    _write(config, document.update(data))


def _portable_project_entry(project: Path) -> None:
    _write(
        project / ".codex/config.toml",
        '[mcp_servers.robomate]\ncommand = "robomate"\n'
        'args = ["mcp", "--harness", "codex"]\nstartup_timeout_sec = 123\n',
    )


def test_codex_policy_fix_names_the_layer_defining_a_tool_approval(
    fake_bridge: Catalog,
    home: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#831 r3-1: name the file that defines the approval, not just the top layer."""
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    assert _run("codex") == 0
    _trusted_codex_project(home, project)
    user = home / ".codex/config.toml"
    document = Snapshot.read(user)
    data = document.config()
    data["mcp_servers"]["robomate"]["tools"]["join"]["approval_mode"] = "prompt"
    _write(user, document.update(data))
    _portable_project_entry(project)
    capsys.readouterr()

    assert _run("codex", "list") == 1
    listing = capsys.readouterr().out
    review = (
        f"review approval_mode for join in {install._short_path(user)}; "
        'set "approve" for tools that should run unattended'
    )
    assert review in listing
    assert (
        f"approval_mode for join in {install._short_path(project / '.codex/config.toml')}"
        not in listing
    )

    document = Snapshot.read(user)
    data = document.config()
    data["mcp_servers"]["robomate"]["tools"]["join"]["approval_mode"] = "approve"
    _write(user, document.update(data))
    assert _run("codex", "list") == 0


def test_codex_policy_fix_names_the_layer_defining_the_default_approval(
    fake_bridge: Catalog,
    home: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#831 r3-1: an inherited default approval mode is attributed to its layer."""
    monkeypatch.setattr(install, "version_for", lambda _: (0, 171, 0))
    assert _run("codex") == 0
    _trusted_codex_project(home, project)
    user = home / ".codex/config.toml"
    document = Snapshot.read(user)
    data = document.config()
    entry = data["mcp_servers"]["robomate"]
    entry.pop("tools", None)
    entry["default_tools_approval_mode"] = "prompt"
    _write(user, document.update(data))
    _portable_project_entry(project)
    capsys.readouterr()

    assert _run("codex", "list") == 1
    listing = capsys.readouterr().out
    review = (
        f'review default_tools_approval_mode = "prompt" in {install._short_path(user)}; '
        'set "approve" for tools that should run unattended'
    )
    assert review in listing
    assert install._short_path(project / ".codex/config.toml") not in listing

    document = Snapshot.read(user)
    data = document.config()
    entry = data["mcp_servers"]["robomate"]
    entry["default_tools_approval_mode"] = "approve"
    entry["tools"] = {name: {"approval_mode": "approve"} for name in TOOLS}
    _write(user, document.update(data))
    assert _run("codex", "list") == 0
