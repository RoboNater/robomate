"""Tests for robomate uninstall across harnesses, scopes, skills, rules, and edge cases."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
from robomate import cli, install, install_skills, uninstall
from robomate.mcp_config_files import jsonc_object
from robomate.mcp_probe import Catalog
from timing import LIVENESS_S
from worker_mcp.install_probe import source_identity

SOURCE = Path(__file__).resolve().parents[1]
CLI = Path(sys.executable).with_name("robomate.exe" if os.name == "nt" else "robomate")
TOOLS: dict[str, dict[str, Any]] = {"join": {"type": "object"}, "whoami": {"type": "object"}}

HARNESS_VERSIONS: dict[str, tuple[int, int, int]] = {
    "claude-code": (2, 1, 207),
    "codex": (0, 171, 0),
    "opencode": (2, 4, 1),
    "antigravity": (1, 5, 18),
    "devin": (3000, 3, 0),
    "cline": (3, 18, 0),
}


def _write(path: Path, data: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return path


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=LIVENESS_S,
    )


def _uninstall_backups() -> list[Path]:
    root = install._backup_root()
    if not root.exists():
        return []
    return list(root.glob("uninstall-*")) + list(root.glob("skills-uninstall-*"))


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local/state"))
    monkeypatch.setenv("APPDATA", str(home / "AppData/Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData/Local"))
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


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    project = tmp_path / "project with spaces"
    project.mkdir()
    _git(project, "init", "-q")
    monkeypatch.chdir(project)
    return project.resolve()


def _config_file(harness: str, scope: str, home: Path, project: Path | None) -> Path:
    paths = uninstall._scope_config_paths(harness, scope, project)
    assert paths, f"no config path for {harness} {scope}"
    return paths[0]


def _parse_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    if path.suffix == ".toml":
        return tomllib.loads(raw)
    return jsonc_object(raw)


def _seed_other_server(harness: str, path: Path) -> dict[str, Any]:
    if harness == "codex":
        _write(path, '[mcp_servers.other]\ncommand = "other"\n')
    elif harness == "opencode":
        _write(
            path,
            '{\n  // keep comment\n  "mcp": {\n    "servers": {\n'
            '      "other": {"type": "local", "command": ["other"]}\n'
            "    }\n  }\n}\n",
        )
    else:
        _write(path, json.dumps({"mcpServers": {"other": {"command": "other"}}}, indent=2) + "\n")
    return _parse_config(path)


@pytest.mark.parametrize("harness", tuple(HARNESS_VERSIONS))
def test_roundtrip_user_and_project_with_rules_and_idempotence(
    harness: str,
    home: Path,
    fake_bridge: Catalog,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(install, "version_for", lambda h: HARNESS_VERSIONS[h])
    if harness == "cline":
        monkeypatch.setenv("CLINE_MCP_SETTINGS_PATH", str(home / "cline/cline_mcp_settings.json"))

    # 1. User scope: install with --with-rules, then uninstall
    user_cfg = _config_file(harness, "user", home, None)
    pre_user = _seed_other_server(harness, user_cfg)
    assert (
        install.run_install(harness, scope="user", list_only=False, with_rules=True, asserted=None)
        == 0
    )
    capsys.readouterr()

    rc = uninstall.run_uninstall(harness, all_harnesses=False, scope="user", dry_run=False)
    out = capsys.readouterr().out
    assert rc == 0
    assert f"{harness} (user): removed" in out
    assert "backup:" in out
    assert _parse_config(user_cfg) == pre_user
    for root in install_skills.skill_roots(harness, project, project)["user"]:
        for name in install_skills.ALL_SKILLS:
            assert not install_skills._present(root / name)
    rules = uninstall._rule_targets(harness, "user", None, [user_cfg])
    assert rules and not any(rule.exists() for rule in rules)
    assert _uninstall_backups()

    # Second run reports nothing to remove and exits 0
    rc2 = uninstall.run_uninstall(harness, all_harnesses=False, scope="user", dry_run=False)
    out2 = capsys.readouterr().out
    assert rc2 == 0
    assert f"{harness} (user): nothing to remove" in out2

    # 2. Project scope (for harnesses supporting project scope)
    if harness == "cline":
        return

    proj_cfg = _config_file(harness, "project", home, project)
    pre_proj = _seed_other_server(harness, proj_cfg)
    pre_agents = None
    if harness in {"codex", "opencode"}:
        pre_agents = "# Existing instructions\n"
        _write(project / "AGENTS.md", pre_agents)
    if harness == "claude-code":
        _write(
            project / ".claude/settings.local.json",
            json.dumps({"enabledMcpjsonServers": ["other"]}, indent=2) + "\n",
        )

    assert (
        install.run_install(
            harness, scope="project", list_only=False, with_rules=True, asserted=None
        )
        == 0
    )
    capsys.readouterr()

    exclude_file = project / ".git/info/exclude"
    assert exclude_file.exists()
    assert b"worker" in exclude_file.read_bytes()

    rc_proj = uninstall.run_uninstall(harness, all_harnesses=False, scope="project", dry_run=False)
    out_proj = capsys.readouterr().out
    assert rc_proj == 0
    assert f"{harness} (project): removed" in out_proj
    assert _parse_config(proj_cfg) == pre_proj

    for root in install_skills.skill_roots(harness, project, project)["project"]:
        for name in install_skills.ALL_SKILLS:
            assert not install_skills._present(root / name)
    assert b"worker" not in exclude_file.read_bytes()
    assert b"alice-orchestrator" not in exclude_file.read_bytes()

    if harness in {"codex", "opencode"}:
        assert (project / "AGENTS.md").read_text(encoding="utf-8") == pre_agents
    else:
        proj_rules = uninstall._rule_targets(harness, "project", project, [proj_cfg])
        assert proj_rules and not any(rule.exists() for rule in proj_rules)

    if harness == "claude-code":
        local_settings = json.loads(
            (project / ".claude/settings.local.json").read_text(encoding="utf-8")
        )
        assert local_settings == {"enabledMcpjsonServers": ["other"]}

    # Second project run reports nothing to remove and exits 0
    rc_proj2 = uninstall.run_uninstall(harness, all_harnesses=False, scope="project", dry_run=False)
    out_proj2 = capsys.readouterr().out
    assert rc_proj2 == 0
    assert f"{harness} (project): nothing to remove" in out_proj2


def test_other_server_and_unrelated_skill_survive(
    home: Path,
    fake_bridge: Catalog,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(install, "version_for", lambda h: HARNESS_VERSIONS[h])
    cfg = home / ".codex/config.toml"
    _write(cfg, '[mcp_servers.other]\ncommand = "other"\n')
    assert (
        install.run_install("codex", scope="user", list_only=False, with_rules=False, asserted=None)
        == 0
    )
    unrelated_skill = home / ".agents/skills/my-custom-skill/SKILL.md"
    _write(unrelated_skill, "# Custom skill\n")
    capsys.readouterr()

    rc = uninstall.run_uninstall("codex", all_harnesses=False, scope="user", dry_run=False)
    assert rc == 0
    assert _parse_config(cfg) == {"mcp_servers": {"other": {"command": "other"}}}
    assert unrelated_skill.read_text(encoding="utf-8") == "# Custom skill\n"


def test_dry_run_writes_nothing(
    home: Path,
    fake_bridge: Catalog,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(install, "version_for", lambda h: HARNESS_VERSIONS[h])
    assert (
        install.run_install(
            "claude-code", scope="project", list_only=False, with_rules=True, asserted=None
        )
        == 0
    )
    capsys.readouterr()

    mcp_path = project / ".mcp.json"
    approval_path = project / ".claude/settings.local.json"
    rule_path = project / ".claude/rules/robomate.md"
    exclude_path = project / ".git/info/exclude"
    skill_path = project / ".claude/skills/worker"

    before = {p: p.read_bytes() for p in (mcp_path, approval_path, rule_path, exclude_path)}
    rc = uninstall.run_uninstall("claude-code", all_harnesses=False, scope="project", dry_run=True)
    out = capsys.readouterr().out
    assert rc == 0
    assert "claude-code (project): would remove" in out
    assert "would remove MCP entry" in out
    assert "would remove approval" in out
    assert "would remove join rule" in out
    assert "would remove skill" in out
    assert "would remove git excludes" in out
    assert "backup:" not in out
    for p, content in before.items():
        assert p.read_bytes() == content
    assert install_skills._present(skill_path)
    assert not _uninstall_backups()


def test_dangling_tool_install_and_deleted_checkout_links_removed(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Simulate a removed uv tool install: .../robomate_assets/skills/<name>
    tool_skills = tmp_path / "uv-tools/robomate/lib/site-packages/robomate_assets/skills"
    (home / ".agents/skills").mkdir(parents=True)
    for name in ("worker", "alice-orchestrator", "alice-relay"):
        (tool_skills / name).mkdir(parents=True)
        install_skills._create_link(tool_skills / name, home / ".agents/skills" / name)
    shutil.rmtree(tmp_path / "uv-tools")

    # Simulate a deleted checkout with arbitrary name referenced in legacy Codex config
    deleted_checkout = tmp_path / "ephemeral-checkout"
    (deleted_checkout / "skills/worker").mkdir(parents=True)
    codex_skills = home / ".codex/skills"
    codex_skills.mkdir(parents=True)
    install_skills._create_link(deleted_checkout / "skills/worker", codex_skills / "worker")
    shutil.rmtree(deleted_checkout)

    _write(
        home / ".codex/config.toml",
        (
            "[mcp_servers.robomate]\n"
            'command = "uv"\n'
            f'args = ["run", "--locked", "--project", "{deleted_checkout.as_posix()}", '
            '"robomate", "mcp", "--harness", "codex"]\n'
        ),
    )

    # Confirm all links are dangling before uninstall
    for p in (
        home / ".agents/skills/worker",
        home / ".agents/skills/alice-orchestrator",
        home / ".agents/skills/alice-relay",
        codex_skills / "worker",
    ):
        assert install_skills._present(p)
        assert not p.exists()

    rc = uninstall.run_uninstall("codex", all_harnesses=False, scope="user", dry_run=False)
    out = capsys.readouterr().out
    assert rc == 0
    assert "codex (user): removed" in out
    for p in (
        home / ".agents/skills/worker",
        home / ".agents/skills/alice-orchestrator",
        home / ".agents/skills/alice-relay",
        codex_skills / "worker",
    ):
        assert not install_skills._present(p)


def test_non_robomate_links_and_modified_copies_left_alone_exit_1(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Matching copy of known skill -> removed
    shutil.copytree(SOURCE / "skills/worker", home / ".claude/skills/worker")
    # 2. Modified copy of alice-orchestrator -> left alone
    modified = home / ".claude/skills/alice-orchestrator"
    shutil.copytree(SOURCE / "skills/alice-orchestrator", modified)
    _write(modified / "SKILL.md", "# User customized skill\n")
    # 3. Link pointing outside robomate -> left alone
    outside = tmp_path / "other-project/skills/alice-relay"
    outside.mkdir(parents=True)
    install_skills._create_link(outside, home / ".claude/skills/alice-relay")

    rc = uninstall.run_uninstall("claude-code", all_harnesses=False, scope="user", dry_run=False)
    out = capsys.readouterr().out
    assert rc == 1
    assert "claude-code (user): removed (some items left alone)" in out
    assert not install_skills._present(home / ".claude/skills/worker")
    assert modified.exists()
    assert install_skills._present(home / ".claude/skills/alice-relay")
    assert "left alone:" in out


def test_codex_implicit_tools_table_and_unrecognized_server(
    home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Implicit Codex tools-only table is removed cleanly
    codex_cfg = _write(
        home / ".codex/config.toml",
        'model = "gpt-5"\n[mcp_servers.robomate.tools.join]\napproval_mode = "approve"\n',
    )
    rc = uninstall.run_uninstall("codex", all_harnesses=False, scope="user", dry_run=False)
    assert rc == 0
    assert _parse_config(codex_cfg) == {"model": "gpt-5"}

    # Unrecognized custom server named robomate is left alone with exit 1
    claude_cfg = _write(
        home / ".claude.json",
        json.dumps({"mcpServers": {"robomate": {"url": "https://example.invalid/mcp"}}}),
    )
    capsys.readouterr()
    rc2 = uninstall.run_uninstall("claude-code", all_harnesses=False, scope="user", dry_run=False)
    out2 = capsys.readouterr().out
    assert rc2 == 1
    assert "claude-code (user): left alone" in out2
    assert _parse_config(claude_cfg) == {
        "mcpServers": {"robomate": {"url": "https://example.invalid/mcp"}}
    }


def test_unreadable_config_exits_2(
    home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(home / ".claude.json", "{not valid json")
    rc = uninstall.run_uninstall("claude-code", all_harnesses=False, scope="user", dry_run=False)
    out = capsys.readouterr().out
    assert rc == 2
    assert "claude-code (user): error" in out


def test_unmanaged_rule_file_left_alone_exit_1(
    home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rule = _write(home / ".claude/rules/robomate.md", "# My hand-written rule\n")
    rc = uninstall.run_uninstall("claude-code", all_harnesses=False, scope="user", dry_run=False)
    out = capsys.readouterr().out
    assert rc == 1
    assert "left alone:" in out
    assert "unmanaged rule file" in out
    assert rule.read_text(encoding="utf-8") == "# My hand-written rule\n"


def test_opencode_v1_and_v2_and_all_harnesses_cli(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Populate OpenCode v1 in opencode.json and v2 in opencode.jsonc without any harness on PATH
    v1_cfg = _write(
        home / ".config/opencode/opencode.json",
        json.dumps(
            {
                "mcp": {
                    "robomate": {
                        "type": "local",
                        "command": ["robomate", "mcp", "--harness", "opencode"],
                    },
                    "other": {"type": "local", "command": ["other"]},
                }
            }
        ),
    )
    v2_cfg = _write(
        home / ".config/opencode/opencode.jsonc",
        '{\n  // user comment\n  "mcp": {\n    "servers": {\n'
        '      "robomate": {\n'
        '        "type": "local",\n'
        '        "command": ["robomate", "mcp", "--harness", "opencode"]\n'
        "      }\n"
        "    }\n  }\n}\n",
    )
    _write(
        home / ".gemini/config/mcp_config.json",
        json.dumps(
            {
                "mcpServers": {
                    "robomate": {
                        "command": "robomate",
                        "args": ["mcp", "--harness", "antigravity"],
                    }
                }
            }
        ),
    )

    monkeypatch.setattr(sys, "argv", ["robomate", "uninstall", "--all"])
    cli.main()
    out = capsys.readouterr().out
    assert "opencode (user): removed" in out
    assert "antigravity (user): removed" in out
    assert "codex (user): nothing to remove" in out
    assert _parse_config(v1_cfg) == {"mcp": {"other": {"type": "local", "command": ["other"]}}}
    assert _parse_config(v2_cfg) == {}
    assert "// user comment" in v2_cfg.read_text(encoding="utf-8")
    assert _parse_config(home / ".gemini/config/mcp_config.json") == {}


def test_cli_validation_and_project_scope_requires_git(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    non_git = tmp_path / "not-a-repo"
    non_git.mkdir()
    monkeypatch.chdir(non_git)

    monkeypatch.setattr(sys, "argv", ["robomate", "uninstall"])
    with pytest.raises(SystemExit) as exc1:
        cli.main()
    assert exc1.value.code == 2

    monkeypatch.setattr(sys, "argv", ["robomate", "uninstall", "codex", "--all"])
    with pytest.raises(SystemExit) as exc2:
        cli.main()
    assert exc2.value.code == 2

    monkeypatch.setattr(sys, "argv", ["robomate", "uninstall", "codex", "--scope", "project"])
    with pytest.raises(SystemExit) as exc3:
        cli.main()
    assert exc3.value.code == 2
    assert "Git worktree" in capsys.readouterr().err


def test_cline_4_nested_entry_is_removed(
    home: Path, fake_bridge: Catalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cline 4.x moves the launch fields under `transport` when it migrates (#663)."""
    monkeypatch.setattr(install, "version_for", lambda _: (4, 1, 30))
    path = home / ".cline/data/settings/cline_mcp_settings.json"
    monkeypatch.setenv("CLINE_MCP_SETTINGS_PATH", str(path))
    before = _seed_other_server("cline", path)
    assert (
        install.run_install("cline", scope="user", list_only=False, with_rules=False, asserted=None)
        == 0
    )
    config = _parse_config(path)
    entry = config["mcpServers"]["robomate"]
    transport = {"type": "stdio", "command": entry.pop("command"), "args": entry.pop("args")}
    entry["transport"] = transport

    # Neither a nested working directory nor outer launch fields beside another
    # nested command are ours to remove.
    with_cwd = copy.deepcopy(config)
    with_cwd["mcpServers"]["robomate"]["transport"]["cwd"] = str(home)
    two_forms = copy.deepcopy(config)
    two_forms["mcpServers"]["robomate"] |= {
        "command": transport["command"],
        "args": transport["args"],
        "transport": {"type": "stdio", "command": "other-server", "args": []},
    }
    for foreign in (with_cwd, two_forms):
        _write(path, json.dumps(foreign))
        rc = uninstall.run_uninstall("cline", all_harnesses=False, scope="user", dry_run=False)
        assert rc == 1
        assert _parse_config(path) == foreign

    _write(path, json.dumps(config))
    assert uninstall.run_uninstall("cline", all_harnesses=False, scope="user", dry_run=False) == 0
    assert _parse_config(path) == before


def test_shared_skill_root_preserved_for_other_configured_harness(
    home: Path,
    fake_bridge: Catalog,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(install, "version_for", lambda h: HARNESS_VERSIONS[h])
    monkeypatch.setenv("CLINE_MCP_SETTINGS_PATH", str(home / "cline/cline_mcp_settings.json"))

    # User scope: claude-code + opencode share ~/.claude/skills
    assert (
        install.run_install(
            "claude-code", scope="user", list_only=False, with_rules=False, asserted=None
        )
        == 0
    )
    assert (
        install.run_install(
            "opencode", scope="user", list_only=False, with_rules=False, asserted=None
        )
        == 0
    )
    capsys.readouterr()

    rc = uninstall.run_uninstall("opencode", all_harnesses=False, scope="user", dry_run=False)
    out = capsys.readouterr().out
    assert rc == 0
    assert "shared with configured harness: claude-code" in out
    assert install_skills._present(home / ".claude/skills/worker")
    assert install_skills._present(home / ".claude/skills/alice-orchestrator")
    assert not install_skills._present(home / ".config/opencode/skills/worker")

    # Uninstalling claude-code afterwards removes ~/.claude/skills/*
    rc_claude = uninstall.run_uninstall(
        "claude-code", all_harnesses=False, scope="user", dry_run=False
    )
    assert rc_claude == 0
    assert not install_skills._present(home / ".claude/skills/worker")
    assert not install_skills._present(home / ".claude/skills/alice-orchestrator")

    # User scope: codex + cline share ~/.agents/skills
    assert (
        install.run_install("codex", scope="user", list_only=False, with_rules=False, asserted=None)
        == 0
    )
    assert (
        install.run_install("cline", scope="user", list_only=False, with_rules=False, asserted=None)
        == 0
    )
    capsys.readouterr()

    rc_cline = uninstall.run_uninstall("cline", all_harnesses=False, scope="user", dry_run=False)
    out_cline = capsys.readouterr().out
    assert rc_cline == 0
    assert "shared with configured harness: codex" in out_cline
    assert install_skills._present(home / ".agents/skills/worker")
    assert not install_skills._present(home / ".cline/skills/worker")

    # --all removes shared skills across all harnesses
    assert (
        install.run_install(
            "claude-code", scope="user", list_only=False, with_rules=False, asserted=None
        )
        == 0
    )
    assert (
        install.run_install(
            "opencode", scope="user", list_only=False, with_rules=False, asserted=None
        )
        == 0
    )
    capsys.readouterr()
    rc_all = uninstall.run_uninstall(None, all_harnesses=True, scope="user", dry_run=False)
    assert rc_all == 0
    assert not install_skills._present(home / ".claude/skills/worker")
    assert not install_skills._present(home / ".agents/skills/worker")

    # Project scope: claude-code + opencode share .claude/skills and its git excludes
    assert (
        install.run_install(
            "claude-code", scope="project", list_only=False, with_rules=False, asserted=None
        )
        == 0
    )
    assert (
        install.run_install(
            "opencode", scope="project", list_only=False, with_rules=False, asserted=None
        )
        == 0
    )
    capsys.readouterr()

    rc_proj = uninstall.run_uninstall(
        "opencode", all_harnesses=False, scope="project", dry_run=False
    )
    out_proj = capsys.readouterr().out
    assert rc_proj == 0
    assert "shared with configured harness: claude-code" in out_proj
    assert install_skills._present(project / ".claude/skills/worker")
    assert not install_skills._present(project / ".opencode/skills/worker")
    exclude_bytes = (project / ".git/info/exclude").read_bytes()
    assert b"/.claude/skills/worker" in exclude_bytes
    assert b"/.opencode/skills/worker" not in exclude_bytes


def test_dangling_link_under_robomate_named_ancestor_left_alone(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    unrelated = tmp_path / "robomate-dev/otherproj/skills/worker"
    unrelated.mkdir(parents=True)
    own = tmp_path / "robomate-checkout/skills/alice-orchestrator"
    own.mkdir(parents=True)
    skills_dir = home / ".claude/skills"
    skills_dir.mkdir(parents=True)
    install_skills._create_link(unrelated, skills_dir / "worker")
    install_skills._create_link(own, skills_dir / "alice-orchestrator")
    shutil.rmtree(tmp_path / "robomate-dev")
    shutil.rmtree(tmp_path / "robomate-checkout")

    rc = uninstall.run_uninstall("claude-code", all_harnesses=False, scope="user", dry_run=False)
    out = capsys.readouterr().out
    assert rc == 1
    assert install_skills._present(skills_dir / "worker")
    assert not install_skills._present(skills_dir / "alice-orchestrator")
    assert "left alone:" in out


def test_partial_apply_with_error_reports_removed_with_errors(
    home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    good = _write(
        home / ".config/opencode/opencode.json",
        json.dumps(
            {
                "mcp": {
                    "robomate": {
                        "type": "local",
                        "command": ["robomate", "mcp", "--harness", "opencode"],
                    }
                }
            }
        ),
    )
    _write(home / ".config/opencode/opencode.jsonc", "{bad json")
    rc = uninstall.run_uninstall("opencode", all_harnesses=False, scope="user", dry_run=False)
    out = capsys.readouterr().out
    assert rc == 2
    assert "opencode (user): removed with errors" in out
    assert _parse_config(good) == {}


@pytest.mark.skipif(os.name == "nt", reason="Devin honours XDG_CONFIG_HOME only on POSIX (#1124)")
def test_uninstall_devin_user_removes_xdg_paths_and_leaves_legacy(
    fake_bridge: Catalog, home: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uninstall resolves Devin's XDG user paths; a legacy ~/.config entry is left alone (#1124)."""
    monkeypatch.setattr(install, "version_for", lambda _: (3000, 18, 2))
    xdg = home / "xdg-custom"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    legacy = home / ".config" / "devin" / "mcp_config.json"
    legacy_entry = {
        "mcpServers": {"robomate": {"command": "robomate", "args": ["mcp", "--harness", "devin"]}}
    }
    _write(legacy, json.dumps(legacy_entry))
    legacy_rule = _write(
        home / ".config" / "devin" / "AGENTS.md",
        f"{install._RULE_START}\n{install._RULE}\n{install._RULE_END}\n",
    )
    legacy_bytes = legacy.read_bytes()
    legacy_rule_bytes = legacy_rule.read_bytes()

    options: dict[str, Any] = {"list_only": False, "with_rules": True, "asserted": None}
    assert install.run_install("devin", scope="user", **options) == 0
    config = xdg / "devin" / "mcp_config.json"
    assert config.exists()
    assert "robomate" in _parse_config(config)["mcpServers"]
    assert install._RULE in (xdg / "devin" / "AGENTS.md").read_text(encoding="utf-8")
    assert (xdg / "devin" / "skills" / "worker").exists()
    # Decision (#1124): install does not migrate or rewrite the legacy ~/.config entry.
    assert legacy.read_bytes() == legacy_bytes
    assert legacy_rule.read_bytes() == legacy_rule_bytes

    assert uninstall.run_uninstall("devin", all_harnesses=False, scope="user", dry_run=False) == 0
    assert "robomate" not in _parse_config(config).get("mcpServers", {})
    agents = xdg / "devin" / "AGENTS.md"
    assert not agents.exists() or install._RULE not in agents.read_text(encoding="utf-8")
    assert not (xdg / "devin" / "skills" / "worker").exists()
    # Decision (#1124): uninstall removes only Devin's current (XDG) paths; the
    # inert legacy entry under ~/.config/devin is left untouched while XDG is set.
    assert legacy.read_bytes() == legacy_bytes
    assert legacy_rule.read_bytes() == legacy_rule_bytes


def test_uninstall_removes_devin_user_rule_from_both_paths(
    fake_bridge: Catalog, home: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(install, "version_for", lambda _: (3000, 18, 2))
    folder = _config_file("devin", "user", home, None).parent
    own = "# My rules\n"
    agents = _write(folder / "AGENTS.md", own)
    old = _write(
        folder / "rules/robomate.md",
        f"{install._RULE_START}\n{install._RULE}\n{install._RULE_END}\n",
    )
    options: dict[str, Any] = {"list_only": False, "with_rules": True, "asserted": None}
    assert install.run_install("devin", scope="user", **options) == 0
    assert install._RULE in agents.read_text(encoding="utf-8")

    assert uninstall.run_uninstall("devin", all_harnesses=False, scope="user", dry_run=False) == 0
    assert agents.read_text(encoding="utf-8") == own
    assert not old.exists()
