"""The scripted run start (#268).

Settings tests load ``scripts/start-run.py`` in process: precedence (defaults,
then the file, then the command line), refused keys, the issue/work-file choice,
config generation and the statement and launch commands it derives. The
end-to-end tests run the script as the operator would, under the isolated
smoke environment (#145): their own state, configuration, operator token and
port block, a local origin, and ``dev/fakes/mock-harness.py`` shims standing in
for ``claude`` and ``codex``. Each starts and stops its own hub and reaches a
``done`` run with no further input.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from conftest import reserve_port_block
from forge_cli import RECORD_ARGS, install_forge_shim
from start_run_diagnostics import failure_details
from timing import LIVENESS_S, wait_until_sync

ROOT = Path(__file__).resolve().parents[1]


def load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


START = load("start_run_cli", ROOT / "scripts/start-run.py")
HARNESS = load("mock_harness_cli", ROOT / "dev/fakes/mock-harness.py")
APPEND = load("log_append_test", ROOT / "internal" / "log_append.py")


def test_agent_directories_use_agent_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Path, int]] = []
    original = Path.mkdir

    def mkdir(path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
        calls.append((path, mode))
        original(path, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(START, "agent_dir_mode", lambda: 0o755)
    monkeypatch.setattr(Path, "mkdir", mkdir)
    START.create_lane_tmp_dir(tmp_path / "lane")
    START.private_dir(tmp_path / "private")
    assert calls == [(tmp_path / "lane", 0o755), (tmp_path / "private", 0o755)]


def settings(*words: str) -> tuple[dict[str, Any], dict[str, Any]]:
    values, policy = START.settings(START.parser().parse_args(list(words)))
    return values, policy


def write(path: Path, text: str) -> Path:
    """Exactly these bytes: text mode would write CRLF on Windows, which start-run keeps."""
    path.write_bytes(text.encode("utf-8"))
    return path


# -- settings --------------------------------------------------------------------------


def test_the_command_line_overrides_the_file_which_overrides_the_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configs = tmp_path / "configs"
    configs.mkdir()
    write(configs / "work.md", "Do it.\n")
    config = write(
        configs / "run.toml",
        'run_parent_dir = "parent"\nrun_dir = "first"\naccount = "file-bot"\n'
        'work_file = "work.md"\nbob_model = "file-model"\nbob_effort = "high"\n'
        "pytest_workers = 2\nresume_delay_s = 7\n\n[policy]\nmax_review_rounds = 4\n",
    )
    monkeypatch.chdir(tmp_path)

    values, policy = settings(
        "--config", str(config), "--account", "cli-bot", "--bob-effort", "max",
        "--policy", "max_review_rounds=5", "--policy", "allow_no_ci=auto",
    )  # fmt: skip

    assert values["account"] == "cli-bot"
    assert values["bob_model"] == "file-model"
    assert values["bob_effort"] == "max"
    assert values["pytest_workers"] == 2
    assert values["resume_delay_s"] == 7.0
    assert values["charlie_harness"] == START.DEFAULTS["charlie_harness"]
    # File paths are relative to the file; run_dir to run_parent_dir.
    assert values["work_file"] == str((configs / "work.md").resolve())
    assert values["run_parent_dir"] == str((configs / "parent").resolve())
    assert values["run_dir"] == str((configs / "parent" / "first").resolve())
    assert policy == {"max_review_rounds": 5, "allow_no_ci": "auto"}


def test_command_line_paths_are_relative_to_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "repo").mkdir()

    values, _ = settings("--repository", "repo", "--run-parent-dir", "runs", "--run-dir", "r1")

    assert values["repository"] == str((tmp_path / "repo").resolve())
    assert values["run_dir"] == str((tmp_path / "runs" / "r1").resolve())


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('surprise = "x"\n', "unknown config keys: surprise"),
        ('roadmap = "#2"\n', "roadmap was renamed to reservations"),
        ('issue = "42"\n', "issue must be a int"),
        ("auto_start = 1\n", "auto_start must be a bool"),
        ('resume_total_s = "1h"\n', "resume_total_s must be a number of seconds"),
        ('policy = "squash"\n', "policy must be a table"),
        ("stall_after_min = 5\n[policy]\nstall_after_min = 6\n", "set both at the top level"),
        ("[policy]\nsurprise = 1\n", "surprise"),
        ('[policy]\nmerge_method = "octopus"\n', "merge_method"),
        ('[policy]\n"bad key" = 1\n', "invalid policy key"),
    ],
)
def test_unknown_or_mistyped_keys_are_refused(tmp_path: Path, text: str, message: str) -> None:
    config = write(tmp_path / "run.toml", text)

    with pytest.raises(ValueError, match=message.replace("(", r"\(")):
        settings("--config", str(config))


def test_post_run_settings_survive_config_generation_and_cli_overrides(tmp_path: Path) -> None:
    defaults = tmp_path / "defaults.toml"
    assert START.main(["--generate-default-config", str(defaults)]) == 0
    default_values = tomllib.loads(defaults.read_text(encoding="utf-8"))
    assert default_values["post_run_mode"] == "off"
    assert default_values["post_run_allow_unsandboxed"] is False
    assert default_values["post_run_launcher_wait_s"] == 120
    config = write(
        tmp_path / "run.toml",
        'post_run_mode = "auto"\npost_run_agent = "fresh"\n'
        'post_run_harness = "opencode"\npost_run_allow_unsandboxed = true\n'
        'post_run_prompt_file = "review prompt.md"\npost_run_timeout_s = 30\n'
        "post_run_launcher_wait_s = 30\n",
    )
    generated = tmp_path / "generated.toml"
    assert START.main([
        "--config", str(config), "--post-run-timeout-s", "42.5",
        "--post-run-launcher-wait-s", "12.5",
        "--post-run-model", "review-model", "--generate-config", str(generated),
    ]) == 0  # fmt: skip
    values, _ = settings("--config", str(generated))
    assert values["post_run_prompt_file"] == str(tmp_path / "review prompt.md")
    assert values["post_run_mode"] == "auto"
    assert values["post_run_agent"] == "fresh"
    assert values["post_run_model"] == "review-model"
    assert values["post_run_timeout_s"] == 42.5
    assert values["post_run_launcher_wait_s"] == 12.5
    assert values["post_run_allow_unsandboxed"] is True
    overridden, _ = settings(
        "--config",
        str(generated),
        "--post-run-mode",
        "off",
        "--no-post-run-allow-unsandboxed",
        "--post-run-launcher-wait-s",
        "0",
    )
    assert overridden["post_run_mode"] == "off"
    assert overridden["post_run_allow_unsandboxed"] is False
    assert overridden["post_run_launcher_wait_s"] == 0


@pytest.mark.parametrize(
    ("config_text", "message"),
    [
        ('post_run_mode = "on"', "post_run_mode must be off, auto or interactive"),
        ('post_run_agent = "unknown"', "post_run_agent"),
        ('post_run_harness = "claude"', "require fresh"),
        ('post_run_agent = "fresh"\npost_run_harness = "unknown"', "invalid post_run_harness"),
        ("post_run_timeout_s = -1", "finite, non-negative"),
        ("post_run_timeout_s = inf", "finite, non-negative"),
        ("post_run_timeout_s = true", "number of seconds"),
        ("post_run_launcher_wait_s = -1", "finite, non-negative"),
        ("post_run_launcher_wait_s = inf", "finite, non-negative"),
        ("post_run_launcher_wait_s = true", "number of seconds"),
    ],
)
def test_post_run_invalid_config(tmp_path: Path, config_text: str, message: str) -> None:
    config = write(tmp_path / "run.toml", config_text)
    with pytest.raises(ValueError, match=message):
        settings("--config", str(config))


@pytest.mark.parametrize("agent", ["charlie", "alice", "bob", "fresh"])
@pytest.mark.parametrize(
    ("harness", "windows", "needs_override", "unsupported"),
    [
        ("codex", True, False, False),
        ("claude", False, False, False),
        ("claude", True, True, False),
        ("opencode", False, True, False),
        ("antigravity", False, False, True),
        ("devin", False, False, True),
    ],
)
def test_post_run_validates_effective_review_harness_only_in_review_modes(
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    harness: str,
    windows: bool,
    needs_override: bool,
    unsupported: bool,
) -> None:
    monkeypatch.setattr(START.launcher_defaults, "NATIVE_WINDOWS", windows)
    setting = "--post-run-harness" if agent == "fresh" else f"--{agent}-harness"
    words = ["--post-run-agent", agent, setting, harness]
    assert settings(*words)[0]["post_run_mode"] == "off"
    remedy = "post_run_harness" if agent == "fresh" else 'post_run_agent = "fresh"'
    for mode in ("auto", "interactive"):
        review = [*words, "--post-run-mode", mode]
        if needs_override or unsupported:
            with pytest.raises(ValueError, match=remedy):
                settings(*review)
        else:
            assert settings(*review)[0]["post_run_mode"] == mode
        if unsupported:
            with pytest.raises(ValueError, match=remedy):
                settings(*review, "--post-run-allow-unsandboxed")
        elif needs_override:
            assert settings(*review, "--post-run-allow-unsandboxed")[0]["post_run_mode"] == mode


def test_post_run_fresh_without_override_uses_charlies_codex_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(START.launcher_defaults, "NATIVE_WINDOWS", True)
    values, _ = settings(
        "--post-run-mode", "auto", "--post-run-agent", "fresh", "--charlie-harness", "codex"
    )
    assert values["post_run_mode"] == "auto"


def test_unknown_or_invalid_policy_overrides_are_refused() -> None:
    with pytest.raises(ValueError, match="surprise"):
        settings("--policy", "surprise=1")
    with pytest.raises(ValueError, match="max_review_rounds"):
        settings("--policy", "max_review_rounds=0")
    with pytest.raises(ValueError, match="k=v"):
        settings("--policy", "max_review_rounds")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[policy.typo]\n", "unknown policy table typo"),
        ("[policy]\nmax_review_rounds = {}\n", "policy max_review_rounds is a value, not a table"),
        ("[policy]\nreviewer_harness_differs = {}\n", "reviewer_harness_differs is a value"),
        ("[policy.role_policy.extra]\n", "unknown policy table role_policy.extra"),
        ("[policy.role_policy]\nreviewer_capabilities = {}\n", "role_policy.reviewer_cap"),
    ],
)
def test_empty_unknown_or_mistyped_policy_tables_are_refused(
    tmp_path: Path, text: str, message: str
) -> None:
    """r1-2: flattening keeps leaves, so an empty table must be refused before it vanishes."""

    config = write(tmp_path / "run.toml", text)
    merged = tmp_path / "merged.toml"

    with pytest.raises(ValueError, match=message):
        settings("--config", str(config))
    # The operator's command refuses it too, and writes nothing.
    assert START.main(["--config", str(config), "--generate-config", str(merged)]) == 1
    assert not merged.exists()


def test_policy_tables_the_model_has_are_kept_even_empty(tmp_path: Path) -> None:
    config = write(tmp_path / "run.toml", "[policy.role_policy]\n")

    _, policy = settings("--config", str(config))
    assert policy == {}
    _, policy = settings("--policy", "role_policy={reviewer_harness_differs=false}")
    assert policy == {"role_policy.reviewer_harness_differs": False}
    _, policy = settings("--policy", "role_policy={}")
    assert policy == {}
    with pytest.raises(ValueError, match="unknown policy table typo"):
        settings("--policy", "typo={}")
    with pytest.raises(ValueError, match="max_review_rounds is a value, not a table"):
        settings("--policy", "max_review_rounds={}")


def test_cross_field_policy_rules_wait_for_the_layers_submit_reads(tmp_path: Path) -> None:
    """r1-1: a layer may lower stall_after_min, so start-run leaves the comparison to submit."""

    from agent_hub.submit import _resolve_policy
    from agent_hub_common import WorkflowPolicy, load_config_layers

    _, policy = settings("--policy", "stall_action_after_min=10")
    assert policy == {"stall_action_after_min": 10}
    common = tmp_path / "common.git"
    (common / "robomate").mkdir(parents=True)
    write(common / "robomate" / "config.toml", "stall_after_min = 5\n")
    layers = load_config_layers(
        git_common_dir=common,
        environ={"XDG_CONFIG_HOME": str(tmp_path / "xdg"), "APPDATA": str(tmp_path / "appdata")},
    )

    # What submit does: the run's values over the configuration layers.
    resolved = _resolve_policy(layers.policy, policy)
    assert (resolved["stall_after_min"], resolved["stall_action_after_min"]) == (5, 10)
    # The rule is deferred, not dropped: over the built-in default submit refuses it.
    with pytest.raises(ValueError, match="stall_action_after_min"):
        _resolve_policy(WorkflowPolicy(), policy)
    # Key and type checks still happen before anything starts.
    with pytest.raises(ValueError, match="stall_action_after_min"):
        settings("--policy", "stall_action_after_min=-1")


def test_issue_and_work_file_are_mutually_exclusive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    work = write(tmp_path / "work.md", "Do it.\n")
    with pytest.raises(SystemExit) as exited:
        START.parser().parse_args(["--issue", "1", "--work-file", str(work)])
    assert exited.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err

    both = write(tmp_path / "both.toml", f"issue = 1\nwork_file = {json.dumps(str(work))}\n")
    with pytest.raises(ValueError, match="choose either issue or work_file"):
        settings("--config", str(both))

    # Selecting the work on the command line replaces the file's selection.
    issue = write(tmp_path / "issue.toml", "issue = 7\n")
    values, _ = settings("--config", str(issue), "--work-file", str(work))
    assert values["issue"] == 0 and values["work_file"] == str(work.resolve())
    worked = write(tmp_path / "worked.toml", f"work_file = {json.dumps(str(work))}\n")
    values, _ = settings("--config", str(worked), "--issue", "9")
    assert values["issue"] == 9 and values["work_file"] == ""


def test_generated_default_config_reads_back_as_the_defaults(tmp_path: Path) -> None:
    path = tmp_path / "default.toml"

    assert START.main(["--generate-default-config", str(path)]) == 0
    values, policy = START.load_config(path)

    assert policy == {}
    assert values == START.DEFAULTS | {
        # A path in the file is read relative to the file.
        "run_parent_dir": START.canonical_path(str(START.DEFAULTS["run_parent_dir"]), tmp_path)
    }
    text = path.read_text(encoding="utf-8")
    assert "[policy]" in text and "# merge_method" in text
    inherits = "Denise inherits from alice, bob (default) or charlie, or none."
    assert inherits in text
    assert inherits in " ".join(START.parser().format_help().split())
    assert "Doctor harness override: claude, codex, opencode or antigravity." in text
    assert "OpenCode requires version 2.x and a model." in text
    assert "Empty strings and 0 mean unset." in text
    assert "workspace_setup, where" not in text
    # Generation never overwrites.
    assert START.main(["--generate-default-config", str(path)]) == 1


def test_generated_config_saves_the_merged_settings_for_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    write(tmp_path / "work.md", "Do it.\n")
    config = write(
        tmp_path / "run.toml",
        'run_dir = "/abs/run"\naccount = "bot"\ncharlie_model = "gpt-x"\n'
        "[policy]\nrole_policy = { reviewer_harness_differs = false }\n",
    )
    merged = tmp_path / "merged.toml"

    code = START.main(
        ["--config", str(config), "--work-file", "work.md", "--alice-effort", "high",
         "--no-auto-start", "--policy", 'merge_method="rebase"', "--generate-config", str(merged)]
    )  # fmt: skip

    assert code == 0
    values, policy = START.load_config(merged)
    assert values["alice_effort"] == "high"
    assert values["charlie_model"] == "gpt-x"
    assert values["auto_start"] is False
    assert values["work_file"] == str((tmp_path / "work.md").resolve())
    assert policy == {"role_policy.reviewer_harness_differs": False, "merge_method": "rebase"}
    # The saved file starts the same run with no command-line options.
    again, policy_again = settings("--config", str(merged))
    original, original_policy = settings(
        "--config", str(config), "--work-file", "work.md", "--alice-effort", "high",
        "--no-auto-start", "--policy", 'merge_method="rebase"',
    )  # fmt: skip
    assert (again, policy_again) == (original, original_policy)


def test_top_level_stall_settings_in_older_config_are_policy(tmp_path: Path) -> None:
    path = tmp_path / "standard.toml"
    path.write_text(
        "stall_after_min = 25\nstall_action_after_min = 0\n"
        'auto_start = true\nalice_harness = "codex"\n',
        encoding="utf-8",
    )

    values, policy = START.load_config(path)

    assert values["alice_harness"] == "codex"
    assert values["auto_start"] is True
    # Its top-level stall keys are policy keys now.
    assert policy == {"stall_after_min": 25, "stall_action_after_min": 0}
    # So are its stall options, and --policy, given later, wins.
    _, policy = settings(
        "--config", str(path), "--stall-action-after-min", "60", "--stall-after-min", "30",
        "--policy", "stall_after_min=40",
    )  # fmt: skip
    assert policy == {"stall_after_min": 40, "stall_action_after_min": 60.0}


def test_starting_requires_the_run_inputs_and_refuses_unsafe_ones(tmp_path: Path) -> None:
    values, policy = settings("--run-dir", str(tmp_path / "run"))
    base = dict(values) | {"repository": "https://github.com/o/r.git", "account": "a", "issue": 1}
    START.validate(base, policy, starting=True)
    for key in ("repository", "run_dir", "account"):
        with pytest.raises(ValueError, match=f"{key} is required"):
            START.validate(base | {key: ""}, policy, starting=True)
    with pytest.raises(ValueError, match="choose --issue or --work-file"):
        START.validate(base | {"issue": 0}, policy, starting=True)
    with pytest.raises(ValueError, match="outside the robomate checkout"):
        START.validate(base | {"run_dir": str(ROOT / "run")}, policy, starting=True)
    with pytest.raises(ValueError, match="does not exist"):
        START.validate(
            base | {"issue": 0, "work_file": str(tmp_path / "missing.md")}, policy, starting=True
        )
    empty = write(tmp_path / "empty.md", "\n")
    with pytest.raises(ValueError, match="is empty"):
        START.validate(base | {"issue": 0, "work_file": str(empty)}, policy, starting=True)


@pytest.mark.parametrize(
    ("words", "message"),
    [
        (["--bob-harness", "vim"], "invalid bob_harness"),
        (["--bob-harness", "devin", "--bob-effort", "high"], "devin has no reasoning-effort"),
        (["--denise-settings-from", "nobody"], "denise_settings_from"),
        (["--hub-name", "Bad Name"], "invalid hub name"),
        (["--hub-port", "70000"], "hub_port"),
        (["--forge", "bitbucket"], "forge must be"),
        (["--max-resumes", "-2"], "max_resumes"),
        (["--resume-delay-s", "-1"], "resume_delay_s"),
        (["--warn-fast-exits", "-1"], "warn_fast_exits"),
        (["--max-fast-exits", "-1"], "max_fast_exits"),
        (["--warn-fast-exits", "5", "--max-fast-exits", "5"], "warn_fast_exits"),
        (["--pytest-workers", "-1"], "pytest_workers"),
    ],
)
def test_invalid_settings_are_refused_before_anything_starts(
    words: list[str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        settings(*words)


def test_harness_aliases_and_the_hub_name(tmp_path: Path) -> None:
    values, _ = settings("--alice-harness", "Claude", "--bob-harness", "agy")
    assert START.harness_of(values, "alice") == "claude-code"
    assert START.harness_of(values, "bob") == "antigravity"
    named, _ = settings("--run-dir", str(tmp_path / "Issue 268"))
    assert START.hub_name(named) == "issue-268"
    assert START.hub_name(named | {"hub_name": "chosen"}) == "chosen"


def test_a_long_claude_lane_tmp_is_reported_before_anything_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#769: refuse before the hub, checkout, submission or any agent starts."""

    monkeypatch.setattr(START.sys, "platform", "linux")
    run_dir = Path(START.canonical_path(str(tmp_path / ("long-" * 12)), tmp_path))
    lane_tmp = run_dir / "tmp" / "bob"

    def reached(*args: Any, **kwargs: Any) -> None:
        raise ValueError("reached the harness preflight")

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("started work before refusing the lane tmp directory")

    monkeypatch.setattr(START, "check_mcp_entry", reached)
    for name in ("probe_versions", "ensure_checkout", "start_hub", "start_agents"):
        monkeypatch.setattr(START, name, unexpected)

    def unreadable(command: Sequence[str]) -> Any:
        raise START.IssueReadError("the forge read is not part of this test")

    monkeypatch.setattr(START, "forge_json", unreadable)

    code = START.main(
        [
            "--run-dir", str(run_dir), "--repository", "https://github.com/o/r.git",
            "--account", "bot", "--issue", "1",
            "--alice-harness", "codex", "--charlie-harness", "codex",
        ]
    )  # fmt: skip

    assert code == 1
    error = capsys.readouterr().err
    assert f"lane tmp directory {lane_tmp} is {len(str(lane_tmp))} bytes" in error
    assert "at most 72" in error
    assert not run_dir.exists()


def lane_values(tmp_path: Path, lane_root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Settings for an all-Codex lane, so the Linux Claude length check does not apply."""

    return settings(
        "--run-dir", str(tmp_path / "run"), "--lane-tmp-root", str(lane_root),
        "--alice-harness", "codex", "--bob-harness", "codex", "--charlie-harness", "codex",
    )  # fmt: skip


def test_lane_tmp_root_is_shared_by_the_check_and_the_launch_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#796: one helper builds the path the check sees and the launcher receives."""

    lane_root = (tmp_path / "lanes").resolve()
    lane_root.mkdir()
    values, policy = lane_values(tmp_path, lane_root)
    run_dir = Path(values["run_dir"])
    run = START.Run(values, policy, run_dir, tmp_path / "checkout", "run")
    run.versions = {"codex": "0.999.0"}
    run.run_id = "20261206_abcdef01"
    checked: list[Path] = []

    def problem(harness: str, lane_tmp: Path | None, *args: Any, **kwargs: Any) -> None:
        assert lane_tmp is not None
        checked.append(lane_tmp)
        return None

    monkeypatch.setattr(START.launcher_defaults, "claude_lane_tmp_problem", problem)
    START.check_lane_tmp(values, run.run_id)

    assert checked == [lane_root / run.run_id / agent for agent in START.AGENTS]
    for agent in START.AGENTS:
        words = START.launch_words(run, agent, interactive=False)
        lane_tmp = Path(words[words.index("--lane-tmp-dir") + 1])
        cache = Path(words[words.index("--uv-cache-dir") + 1])
        assert lane_tmp == lane_root / run.run_id / agent
        # Only the lane tmp directory moves; the uv cache stays in the run.
        assert cache == run_dir / "tmp" / agent / "uv-cache"


def test_two_runs_with_the_same_root_and_lane_name_get_different_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#796: the run id in the path keeps two runs (and their agents) apart."""

    lane_root = (tmp_path / "lanes").resolve()
    lane_root.mkdir()
    values, policy = lane_values(tmp_path, lane_root)
    monkeypatch.setattr(START.launcher_defaults, "claude_lane_tmp_problem", lambda *a, **k: None)
    run_dir = Path(values["run_dir"])

    runs = []
    for run_id in ("20261206_aaaaaaaa", "20261207_bbbbbbbb"):
        run = START.Run(values, policy, run_dir, tmp_path / "checkout", "run")
        run.run_id = run_id
        START.prepare_lane_tmp(run)
        runs.append(run)

    first, second = runs
    assert first.run_id != second.run_id
    for run in runs:
        for agent in START.AGENTS:
            lane_tmp = lane_root / run.run_id / agent
            assert lane_tmp.is_dir()
            if os.name != "nt":
                assert lane_tmp.stat().st_mode & 0o777 == 0o700


def test_a_preexisting_lane_tmp_run_directory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#796: a directory this run did not create is never reused for lane sockets."""

    lane_root = (tmp_path / "lanes").resolve()
    lane_root.mkdir()
    values, policy = lane_values(tmp_path, lane_root)
    monkeypatch.setattr(START.launcher_defaults, "claude_lane_tmp_problem", lambda *a, **k: None)
    run = START.Run(values, policy, Path(values["run_dir"]), tmp_path / "checkout", "run")
    run.run_id = "20261206_abcdef01"
    (lane_root / run.run_id).mkdir()

    with pytest.raises(ValueError, match="already exists and is not this run's"):
        START.prepare_lane_tmp(run)


def test_a_preexisting_lane_tmp_run_directory_is_refused_before_agents_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#796: the refusal runs after submit but before any launcher starts."""

    lane_root = (tmp_path / "lanes").resolve()
    lane_root.mkdir()
    run_id = "20261206_abcdef01"
    (lane_root / run_id).mkdir()
    values, policy = settings(
        "--run-dir", str(tmp_path / "run"), "--lane-tmp-root", str(lane_root),
        "--repository", "https://github.com/o/r.git", "--account", "bot", "--issue", "7",
        "--alice-harness", "codex", "--bob-harness", "codex", "--charlie-harness", "codex",
    )  # fmt: skip
    monkeypatch.setattr(START.launcher_defaults, "claude_lane_tmp_problem", lambda *a, **k: None)
    monkeypatch.setattr(START, "preflight_issue", lambda values: None)
    monkeypatch.setattr(START, "check_mcp_entry", lambda *args, **kwargs: None)
    monkeypatch.setattr(START, "probe_versions", lambda values: {"codex": "0.999.0"})
    monkeypatch.setattr(START, "ensure_checkout", lambda values, checkout: None)
    monkeypatch.setattr(START, "start_hub", lambda run: {})
    monkeypatch.setattr(START, "refuse_live_run", lambda status: None)
    monkeypatch.setattr(
        START,
        "robomate",
        lambda checkout, *words, **kwargs: subprocess.CompletedProcess(
            words, 0, stdout="worktree\n", stderr=""
        ),
    )

    def submit(run: Any, status: Any) -> None:
        run.run_id = run_id

    monkeypatch.setattr(START, "submit", submit)
    state = tmp_path / "state"
    monkeypatch.setattr(
        START,
        "hub_status",
        lambda checkout, **kwargs: {
            "state_dir": str(state),
            "workflow": {"run_id": run_id, "status": "active"},
        },
    )
    monkeypatch.setattr(START, "persist_denise_settings", lambda run, *a, **k: None)
    monkeypatch.setattr(START, "check_sandbox_overrides", lambda run: None)
    monkeypatch.setattr(START, "start_agents", lambda run: pytest.fail("started agents"))
    monkeypatch.setattr(START, "supervise", lambda run: pytest.fail("supervised agents"))
    monkeypatch.setattr(START, "stop_hub", lambda run: None)

    with pytest.raises(ValueError, match="already exists and is not this run's"):
        START.start(values, policy)


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory ownership")
def test_a_lane_tmp_root_owned_by_another_user_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#796: a shared root is refused when another user owns it."""

    lane_root = (tmp_path / "lanes").resolve()
    lane_root.mkdir()
    values, policy = lane_values(tmp_path, lane_root)
    monkeypatch.setattr(START.launcher_defaults, "claude_lane_tmp_problem", lambda *a, **k: None)
    run = START.Run(values, policy, Path(values["run_dir"]), tmp_path / "checkout", "run")
    run.run_id = "20261206_abcdef01"
    owner = START.current_uid()
    monkeypatch.setattr(START, "current_uid", lambda: owner + 1)

    with pytest.raises(ValueError, match=f"owned by uid {owner}, not this user's uid"):
        START.prepare_lane_tmp(run)
    assert not (lane_root / run.run_id).exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory ownership")
def test_a_foreign_lane_tmp_root_is_reported_before_anything_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#796: the root ownership check runs before the run directory or a hub exists."""

    lane_root = (tmp_path / "lanes").resolve()
    lane_root.mkdir()
    owner = START.current_uid()
    monkeypatch.setattr(START, "current_uid", lambda: owner + 1)

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("started work before refusing the lane tmp root")

    monkeypatch.setattr(START, "check_mcp_entry", unexpected)
    for name in ("probe_versions", "ensure_checkout", "start_hub", "start_agents"):
        monkeypatch.setattr(START, name, unexpected)

    def unreadable(command: Sequence[str]) -> Any:
        raise START.IssueReadError("the forge read is not part of this test")

    monkeypatch.setattr(START, "forge_json", unreadable)
    run_dir = tmp_path / "run"

    code = START.main(
        [
            "--run-dir", str(run_dir), "--lane-tmp-root", str(lane_root),
            "--repository", "https://github.com/o/r.git", "--account", "bot", "--issue", "1",
            "--alice-harness", "codex", "--bob-harness", "codex",
            "--charlie-harness", "codex",
        ]
    )  # fmt: skip

    assert code == 1
    error = capsys.readouterr().err
    assert f"lane_tmp_root {lane_root} is owned by uid {owner}" in error
    assert "choose a root this user owns" in error
    assert not run_dir.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_settings_refuse_a_symlinked_lane_tmp_root_before_resolving_it(tmp_path: Path) -> None:
    """#905: a link present at settings time is refused for the TOML and CLI routes."""

    real = (tmp_path / "real-lanes").resolve()
    real.mkdir()
    lane_root = tmp_path / "lanes"
    lane_root.symlink_to(real, target_is_directory=True)

    with pytest.raises(ValueError, match="is a symbolic link; name the real directory"):
        lane_values(tmp_path, lane_root)

    config = write(
        tmp_path / "run.toml",
        f"run_dir = {json.dumps(str(tmp_path / 'run'))}\n"
        f"lane_tmp_root = {json.dumps(str(lane_root))}\n"
        'alice_harness = "codex"\nbob_harness = "codex"\ncharlie_harness = "codex"\n',
    )
    with pytest.raises(ValueError, match="is a symbolic link; name the real directory"):
        settings("--config", str(config))

    # The command line replaces the file's root, so the real directory still starts.
    values, _ = settings("--config", str(config), "--lane-tmp-root", str(real))
    assert values["lane_tmp_root"] == str(real)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_a_symlinked_lane_tmp_root_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#905: a link planted at the configured root cannot redirect the ownership check."""

    real = (tmp_path / "real-lanes").resolve()
    real.mkdir()
    lane_root = tmp_path / "lanes"
    values, policy = lane_values(tmp_path, lane_root)
    # The link appears after the settings resolved the not-yet-existing path.
    lane_root.symlink_to(real, target_is_directory=True)
    monkeypatch.setattr(START.launcher_defaults, "claude_lane_tmp_problem", lambda *a, **k: None)
    run = START.Run(values, policy, Path(values["run_dir"]), tmp_path / "checkout", "run")
    run.run_id = "20261206_abcdef01"

    with pytest.raises(ValueError, match="is a symbolic link; name the real directory"):
        START.prepare_lane_tmp(run)
    assert not (real / run.run_id).exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_a_real_lane_tmp_root_still_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#905: only a symlinked root is refused; a real directory is still usable."""

    lane_root = (tmp_path / "lanes").resolve()
    lane_root.mkdir()
    values, policy = lane_values(tmp_path, lane_root)
    monkeypatch.setattr(START.launcher_defaults, "claude_lane_tmp_problem", lambda *a, **k: None)
    run = START.Run(values, policy, Path(values["run_dir"]), tmp_path / "checkout", "run")
    run.run_id = "20261206_abcdef01"

    START.prepare_lane_tmp(run)

    for agent in START.AGENTS:
        assert (lane_root / run.run_id / agent).is_dir()


def test_check_lane_tmp_root_reuses_the_no_follow_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#905: every metadata read for the root is no-follow; stat() is never used."""

    root = tmp_path / "lanes"
    root.mkdir()
    real_stat = os.stat
    followed: list[bool] = []

    def watched(path: Any, *, dir_fd: int | None = None, follow_symlinks: bool = True) -> Any:
        followed.append(follow_symlinks)
        return real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "stat", watched)
    try:
        START.check_lane_tmp_root(root)
    finally:
        monkeypatch.setattr(os, "stat", real_stat)

    assert followed == [False]


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_a_lane_tmp_root_under_a_symlinked_parent_is_not_checked(tmp_path: Path) -> None:
    """#905 triage: intermediate components are not checked, only the root itself."""

    real = tmp_path / "real"
    (real / "lanes").mkdir(parents=True)
    (tmp_path / "link").symlink_to(real, target_is_directory=True)

    START.check_lane_tmp_root(tmp_path / "link" / "lanes")

    # Settings passes it too and resolves the parent on the way to the run.
    values, _ = lane_values(tmp_path, tmp_path / "link" / "lanes")
    assert Path(values["lane_tmp_root"]) == (real / "lanes").resolve()


# -- what a start derives -----------------------------------------------------------


def test_an_issue_statement_carries_the_counter_rules_and_the_account(tmp_path: Path) -> None:
    values, _ = settings("--issue", "42", "--account", "the-bot", "--reservations", "#409")

    text = START.compose_statement(values, origin="git@github.com:octo/repo.git", forge="github")

    assert text.startswith(
        "Address issue `octo/repo#42` and deliver its pull request according to the run policy "
        "(merge by default). Then close out. "
        "The run's reservations issue is (octo/repo#409); read it only if a counter is needed. "
    )
    assert START.COUNTER_CLOSE_OUT in text
    assert text.endswith("\n\nForge comment identity account: `the-bot`.")


def test_a_work_file_statement_keeps_the_work_and_names_no_reservations(tmp_path: Path) -> None:
    work = write(tmp_path / "work.md", "  Rewrite the guide.\n\nKeep it short.\n")
    values, _ = settings("--work-file", str(work), "--account", "the-bot")

    text = START.compose_statement(values, origin="https://gitlab.example/g/p.git", forge="gitlab")

    assert text.startswith(
        "Rewrite the guide.\n\nKeep it short.\n\nWhen the work is ready, deliver its merge request"
    )
    assert START.NO_RESERVATIONS in text
    assert "`the-bot`" in text


def test_each_agent_starts_headless_with_its_harness_model_effort_and_bounds(
    tmp_path: Path,
) -> None:
    values, policy = settings(
        "--run-dir", str(tmp_path / "run"), "--bob-model", "m-b", "--bob-effort", "max",
        "--charlie-model", "gpt-c", "--pytest-workers", "3", "--max-resumes", "2",
        "--resume-total-s", "90", "--workspace-setup", "prepare environment",
    )  # fmt: skip
    run_dir = Path(values["run_dir"])
    run = START.Run(values, policy, run_dir, run_dir / "run", "run")
    run.versions = {"claude-code": "2.1.999", "codex": "0.999.0"}

    for agent, role in START.AGENTS.items():
        words = START.launch_words(run, agent, interactive=False)
        harness = START.harness_of(values, agent)

        def option(flag: str, words: list[str] = words) -> str:
            return words[words.index(flag) + 1]

        assert words[1:4] == [str(ROOT / "scripts/agent-launcher.py"), "start", agent]
        assert option("--role") == role
        assert option("--harness") == harness
        assert option("--hub") == str(run.checkout)
        assert option("--harness-version") == run.versions[harness]
        cache = run_dir / "tmp" / agent / "uv-cache"
        assert option("--uv-cache-dir") == str(cache)
        assert option("--lane-tmp-dir") == str(cache.parent)
        assert cache.parent.is_dir()
        if os.name != "nt":
            assert cache.parent.stat().st_mode & 0o777 == 0o700
        assert "--workspace-setup=prepare environment" in words
        assert option("--pytest-workers") == "3"
        assert option("--max-resumes") == "2"
        assert option("--resume-total-s") == "90"
        assert "--interactive" not in words
        model, effort = values[f"{agent}_model"], values[f"{agent}_effort"]
        assert (option("--model") if model else None) == (model or None)
        assert (option("--effort") if effort else None) == (effort or None)
        interactive = START.launch_words(run, agent, interactive=True)
        assert interactive[-1] == "--interactive" and "--max-resumes" not in interactive
        assert "--launcher-log" not in words
        assert interactive[interactive.index("--launcher-log") + 1] == str(
            run.logs_dir / f"{agent}.log"
        )
        assert run.logs_dir.is_dir()


def test_fast_exit_toml_keys_reach_the_launcher(tmp_path: Path) -> None:
    """#1160: warn_fast_exits and max_fast_exits load from run TOML and reach the launcher."""

    config = write(tmp_path / "run.toml", "warn_fast_exits = 3\nmax_fast_exits = 7\n")
    values, policy = settings("--config", str(config))
    assert values["warn_fast_exits"] == 3
    assert values["max_fast_exits"] == 7
    run_dir = Path(values["run_dir"])
    run = START.Run(values, policy, run_dir, run_dir / "run", "run")
    run.versions = {"claude-code": "2.1.999", "codex": "0.999.0"}
    words = START.launch_words(run, "bob", interactive=False)
    assert "--warn-fast-exits" in words and "--max-fast-exits" in words
    assert words[words.index("--warn-fast-exits") + 1] == "3"
    assert words[words.index("--max-fast-exits") + 1] == "7"

    defaults, _ = settings()
    assert defaults["warn_fast_exits"] == START.launcher_defaults.DEFAULT_WARN_FAST_EXITS == 2
    assert defaults["max_fast_exits"] == START.launcher_defaults.DEFAULT_MAX_FAST_EXITS == 0
    overridden, _ = settings("--warn-fast-exits", "4", "--max-fast-exits", "9")
    assert overridden["warn_fast_exits"] == 4 and overridden["max_fast_exits"] == 9


def test_workspace_setup_defaults_to_auto_and_none_disables(tmp_path: Path) -> None:
    """#682: unset, "" and "auto" resolve to the default; "none" stays off."""

    assert settings()[0]["workspace_setup"] == "auto"
    assert settings("--workspace-setup", "")[0]["workspace_setup"] == "auto"
    blank = write(tmp_path / "blank.toml", 'workspace_setup = ""\n')
    assert settings("--config", str(blank))[0]["workspace_setup"] == "auto"
    plain = write(tmp_path / "plain.toml", 'account = "bot"\n')
    assert settings("--config", str(plain))[0]["workspace_setup"] == "auto"
    assert settings("--workspace-setup", "none")[0]["workspace_setup"] == "none"
    disabled = write(tmp_path / "disabled.toml", 'workspace_setup = "none"\n')
    assert settings("--config", str(disabled))[0]["workspace_setup"] == "none"


@pytest.mark.parametrize(
    ("setting", "expected"), [("auto", "auto"), ("", "auto"), ("none", "none")]
)
def test_launch_words_always_name_the_workspace_setup(
    tmp_path: Path, setting: str, expected: str
) -> None:
    """One word: PowerShell drops an empty argument, and the launcher's default is auto."""

    values, policy = settings("--run-dir", str(tmp_path / "run"), "--workspace-setup", setting)
    run_dir = Path(values["run_dir"])
    run = START.Run(values, policy, run_dir, run_dir / "run", "run")
    run.versions = {"claude-code": "2.1.999", "codex": "0.999.0"}

    words = START.launch_words(run, "bob", interactive=False)

    assert f"--workspace-setup={expected}" in words


def test_a_printed_interactive_command_keeps_workspace_setup_one_word(tmp_path: Path) -> None:
    """PowerShell 5.1 drops an empty native argument, so the printed flag must be one word."""

    values, policy = settings("--run-dir", str(tmp_path / "run"), "--workspace-setup", "none")
    run_dir = Path(values["run_dir"])
    run = START.Run(values, policy, run_dir, run_dir / "run", "run")
    run.versions = {"claude-code": "2.1.999", "codex": "0.999.0"}

    line = START.command_line(START.launch_words(run, "bob", interactive=True))

    assert any(word.strip("'\"") == "--workspace-setup=none" for word in line.split())


# -- generated launch scripts (#1025) ---------------------------------------------------


def launch_run(tmp_path: Path, *, launch_scripts: str = "powershell") -> Any:
    values, policy = settings(
        "--run-dir", str(tmp_path / "run"), "--account", "bot", "--issue", "7",
        "--repository", "unused", "--launch-scripts", launch_scripts,
    )  # fmt: skip
    run_dir = Path(values["run_dir"])
    checkout = run_dir / "checkout"
    checkout.mkdir(parents=True, exist_ok=True)
    run = START.Run(values, policy, run_dir, checkout, "checkout")
    run.run_id = "20261202_12345678"
    run.versions = {"claude-code": "2.1.999", "codex": "0.999.0"}
    return run


def powershell_array_words(text: str) -> list[str]:
    body = text.split("$command = @(\n", 1)[1].split("\n)\n", 1)[0]
    words: list[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        assert stripped.startswith("'") and stripped.endswith("'"), line
        words.append(stripped[1:-1].replace("''", "'"))
    return words


def bash_array_words(text: str) -> list[str]:
    body = text.split("command=(\n", 1)[1].split("\n)\n", 1)[0]
    words: list[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parsed = shlex.split(stripped, posix=True)
        assert len(parsed) == 1, line
        words.append(parsed[0])
    return words


def write_probe_child(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    return write(
        path,
        "import json, os, sys\n"
        "record = {\n"
        "    'argv': sys.argv[1:],\n"
        "    'cwd': os.getcwd(),\n"
        "    'pwd': os.environ.get('PWD'),\n"
        "    'path': os.environ.get('PATH'),\n"
        "    'hub': os.environ.get('ROBOMATE_HUB_URL'),\n"
        "    'tokens': sorted(k for k in os.environ if k.startswith('ROBOMATE_TOKEN')),\n"
        "    'venv': os.environ.get('VIRTUAL_ENV'),\n"
        "    'depth': os.environ.get('UV_RUN_RECURSION_DEPTH'),\n"
        "}\n"
        "print(json.dumps(record), flush=True)\n",
    )


def git_bash_for_script() -> str:
    """A real Git Bash/MSYS bash on Windows, never System32's WSL launcher."""

    if os.name != "nt":
        return "bash"
    git = shutil.which("git")
    if git:
        for parent in Path(git).parents[:3]:
            for relative in ("usr/bin/bash.exe", "bin/bash.exe"):
                candidate = parent / relative
                if candidate.is_file():
                    return str(candidate)
    found = shutil.which("bash")
    if found and not {"system32", "syswow64", "sysnative"}.intersection(
        part.casefold() for part in Path(found).parts
    ):
        return found
    pytest.skip("Git Bash is unavailable")


def normalized_path_entries(value: str) -> list[str]:
    return [os.path.normcase(os.path.normpath(entry)) for entry in value.split(os.pathsep) if entry]


def run_generated_script(
    script: Path, extra: Sequence[str], env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    if script.suffix == ".ps1":
        wrapper = script.with_suffix(".cmd")
        if os.name == "nt":
            command = subprocess.list2cmdline([str(wrapper), *extra])
            return subprocess.run(
                command,
                shell=True,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=LIVENESS_S,
                check=False,
            )
    target = script.as_posix() if os.name == "nt" else str(script)
    return subprocess.run(
        [git_bash_for_script(), target, *extra],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=LIVENESS_S,
        check=False,
    )


def test_launch_scripts_config_and_flavour_selection(tmp_path: Path) -> None:
    defaults = tmp_path / "defaults.toml"
    assert START.main(["--generate-default-config", str(defaults)]) == 0
    assert 'launch_scripts = "powershell"' in defaults.read_text(encoding="utf-8")
    assert settings()[0]["launch_scripts"] == "powershell"
    config = write(tmp_path / "run.toml", 'launch_scripts = "bash"\n')
    assert settings("--config", str(config))[0]["launch_scripts"] == "bash"
    assert settings("--launch-scripts", "bash")[0]["launch_scripts"] == "bash"
    with pytest.raises(ValueError, match="launch_scripts must be powershell or bash"):
        settings("--launch-scripts", "fish")

    assert (
        START.launch_script_flavour({"launch_scripts": "powershell"}, windows=True) == "powershell"
    )
    assert START.launch_script_flavour({"launch_scripts": "bash"}, windows=True) == "bash"
    assert START.launch_script_flavour({}, windows=True) == "powershell"
    # POSIX always writes .sh, whatever the configured Windows flavour.
    assert START.launch_script_flavour({"launch_scripts": "powershell"}, windows=False) == "bash"


def test_generated_bash_script_round_trips_argv_and_handles_windows_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(START, "host_is_windows", lambda: False)
    run = launch_run(tmp_path, launch_scripts="bash")
    words = [
        "C:\\Program Files\\Python\\python.exe",
        "C:\\work dir\\it's.py",
        "--model",
        "a b's value",
        "--prompt-file=C:\\prompt dir\\p.md",
        "--plain=a\\b",
    ]
    path = START.write_launch_script(run, "alice", words, "start alice (orchestrator)")
    assert path.name == "alice.sh"
    content = path.read_text(encoding="utf-8")
    expected = [
        "C:\\Program Files\\Python\\python.exe",
        "C:\\work dir\\it's.py",
        "--model",
        "a b's value",
        "--prompt-file=C:\\prompt dir\\p.md",
        "--plain=a\\b",
    ]
    assert bash_array_words(content) == expected
    assert content.rstrip().endswith('exec "${command[@]}" "$@"')

    # On Windows the bash flavour uses forward-slash paths Git Bash accepts.
    monkeypatch.setattr(START, "host_is_windows", lambda: True)
    run_win = launch_run(tmp_path / "win", launch_scripts="bash")
    win_path = START.write_launch_script(run_win, "alice", words, "start alice")
    assert win_path.name == "alice.sh"
    assert not (run_win.launch_dir / "alice.ps1").exists()
    win_content = win_path.read_text(encoding="utf-8")
    assert "'C:/Program Files/Python/python.exe'" in win_content
    assert "'C:/work dir/it'\\''s.py'" in win_content
    assert "'--prompt-file=C:/prompt dir/p.md'" in win_content
    assert "'--plain=a\\b'" in win_content
    assert 'cygpath -up "$__robomate_path"' in win_content
    assert 'export PATH="$__robomate_posix_path"' in win_content
    win_path_value = START.operator_environment(run_win.checkout)["PATH"]
    assert "export PATH=" + START.bash_quote(win_path_value) not in win_content
    assert (
        "__robomate_posix_path=" + START.bash_quote(START.windows_path_to_posix(win_path_value))
        in win_content
    )
    assert (
        START.windows_path_to_posix('C:\\Users\\a b;"D:\\Tools";\\\\server\\share\\x;/usr/bin')
        == "/c/Users/a b:/d/Tools://server/share/x:/usr/bin"
    )
    assert START.launch_script_invocation(run_win, "alice") == f"bash '{win_path.as_posix()}'"
    assert (run_win.launch_dir / "README.txt").read_text(encoding="utf-8") == (
        "alice.sh - start alice\n"
    )


def test_windows_powershell_script_is_editable_ps1_with_cmd_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(START, "host_is_windows", lambda: True)
    run = launch_run(tmp_path, launch_scripts="powershell")
    words = [
        "C:\\Program Files\\Python\\python.exe",
        "C:\\work dir\\it's.py",
        "--model",
        "a b's value",
        "--interactive",
    ]
    path = START.write_launch_script(run, "bob", words, "start bob (implementer)")
    assert path.name == "bob.ps1"
    text = path.read_text(encoding="utf-8-sig")
    assert powershell_array_words(text) == words
    assert "$__robomate_args += $args" in text
    assert "& $__robomate_exe @__robomate_args" in text
    assert "exit $__robomate_code" in text
    wrapper = run.launch_dir / "bob.cmd"
    assert wrapper.read_bytes() == START.cmd_wrapper_script("bob.ps1")
    cmd = wrapper.read_text(encoding="ascii")
    assert cmd.splitlines() == [
        "@echo off",
        'powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0bob.ps1" %*',
        "exit /b %ERRORLEVEL%",
    ]
    assert START.launch_script_invocation(run, "bob") == f"& '{wrapper}'"
    assert (run.launch_dir / "README.txt").read_text(encoding="utf-8") == (
        "bob.ps1 (or bob.cmd) - start bob (implementer)\n"
    )


@pytest.mark.parametrize(
    "launch_scripts",
    ["powershell", "bash"] if os.name == "nt" else ["powershell"],
)
def test_generated_script_sets_start_run_cwd_environment_and_passes_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launch_scripts: str
) -> None:
    run = launch_run(tmp_path, launch_scripts=launch_scripts)
    child = write_probe_child(tmp_path / "arg dir ' quoted" / "probe child.py")
    tool_bin = tmp_path / "tool bin with spaces"
    tool_bin.mkdir()
    monkeypatch.setenv("PATH", str(tool_bin) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("ROBOMATE_HUB_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("ROBOMATE_TOKEN_LEAK", "secret-token-value")
    monkeypatch.setenv("ROBOMATE_TOKEN_FILE", "/secret/token-file")
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "fake-venv"))
    monkeypatch.setenv("UV_RUN_RECURSION_DEPTH", "1")
    monkeypatch.setenv("UNRELATED_SECRET", "very-secret-value")
    expected = START.operator_environment(run.checkout)

    path = START.write_launch_script(
        run,
        "probe",
        [sys.executable, str(child), "arg with spaces", "it's"],
        "probe cwd and env",
    )
    for generated in run.launch_dir.iterdir():
        data = generated.read_bytes()
        for secret in (b"secret-token-value", b"/secret/token-file", b"very-secret-value"):
            assert secret not in data, generated
    launch_log = (run.logs_dir / "start-run.log").read_text(encoding="utf-8")
    assert path.name in launch_log and "probe child.py" in launch_log
    assert "arg with spaces" in launch_log
    assert "secret-token-value" not in launch_log and "very-secret-value" not in launch_log

    env = dict(os.environ) | {
        "ROBOMATE_HUB_URL": "http://127.0.0.1:10",
        "ROBOMATE_TOKEN_OTHER": "leaked-token",
        "ROBOMATE_TOKEN_LEAK": "leaked-token-2",
        "VIRTUAL_ENV": "/other-venv",
        "UV_RUN_RECURSION_DEPTH": "2",
    }
    done = run_generated_script(path, ["extra one", "two words"], env)
    assert done.returncode == 0, done.stderr
    record = json.loads(done.stdout)
    assert record["argv"] == ["arg with spaces", "it's", "extra one", "two words"]
    assert Path(record["cwd"]).resolve() == run.checkout.resolve()
    assert record["pwd"] == expected["PWD"]
    actual_path = normalized_path_entries(record["path"])
    expected_path = normalized_path_entries(expected["PATH"])
    if os.name == "nt":
        assert len(actual_path) == len(expected_path)
        missing = set(expected_path) - set(actual_path)
        extra = set(actual_path) - set(expected_path)
        # MSYS2 canonicalizes Git for Windows' /bin to /usr/bin.
        assert all(path.endswith(os.path.join("program files", "git", "bin")) for path in missing)
        assert all(
            path.endswith(os.path.join("program files", "git", "usr", "bin")) for path in extra
        )
    else:
        assert actual_path == expected_path
    assert os.path.normcase(os.path.normpath(str(tool_bin))) in actual_path
    assert record["hub"] is None
    assert record["tokens"] == []
    assert record["venv"] is None and record["depth"] is None

    # The generated script returns the command's exit code.
    failing = START.write_launch_script(
        run, "exit-code", [sys.executable, "-c", "import sys; sys.exit(7)"], "exit code probe"
    )
    result = run_generated_script(failing, [], env)
    assert result.returncode == 7


@pytest.mark.parametrize(
    "launch_scripts",
    ["powershell", "bash"] if os.name == "nt" else ["powershell"],
)
def test_edited_script_line_takes_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launch_scripts: str
) -> None:
    run = launch_run(tmp_path, launch_scripts=launch_scripts)
    child = write_probe_child(tmp_path / "probe.py")
    path = START.write_launch_script(
        run,
        "edited",
        [
            sys.executable,
            str(child),
            "--keep",
            "--remove-me",
            "--replace",
            "old value",
        ],
        "edit test",
    )
    encoding = "utf-8-sig" if path.suffix == ".ps1" else "utf-8"
    text = path.read_text(encoding=encoding)
    text = text.replace("    '--remove-me'\n", "    # '--remove-me'\n")
    text = text.replace("    'old value'\n", "    'new value'\n")
    path.write_bytes(text.encode(encoding))
    assert run.launch_dir.joinpath("README.txt").is_file()
    done = run_generated_script(path, ["--extra"], dict(os.environ))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["argv"] == ["--keep", "--replace", "new value", "--extra"]


def test_regenerating_an_edited_script_keeps_a_backup_and_updates_readme(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = launch_run(tmp_path)
    path = START.write_launch_script(run, "alice", ["python", "--one"], "start alice")
    START.write_launch_script(run, "bob", ["python", "--two"], "start bob")
    edited = path.read_bytes() + b"# operator edit\n"
    path.write_bytes(edited)
    capsys.readouterr()

    START.write_launch_script(run, "alice", ["python", "--one"], "start alice")
    out = capsys.readouterr().out
    backup = path.with_name(path.name + ".bak")
    assert backup.is_file() and backup.read_bytes() == edited
    assert path.read_bytes() != edited
    assert f"kept edited {path.name} as {backup.name}" in out
    readme = (run.launch_dir / "README.txt").read_text(encoding="utf-8").splitlines()
    assert len(readme) == 2
    assert any(
        line.startswith(f"{path.name} ") and line.endswith("- start alice") for line in readme
    )
    assert any(line.startswith("bob.") and line.endswith("- start bob") for line in readme)

    # Regenerating unchanged content is silent and leaves the backup alone.
    first_backup = backup.read_bytes()
    START.write_launch_script(run, "alice", ["python", "--one"], "start alice")
    assert backup.read_bytes() == first_backup
    assert "kept edited" not in capsys.readouterr().out


# -- the issue preflight ---------------------------------------------------------------


def issue_values(
    *,
    issue: int = 849,
    allow: bool = False,
    repository: str = "https://github.com/RoboNater/robomate.git",
    run_dir: str = "/runs/p1029-i849",
    forge: str = "",
) -> dict[str, Any]:
    return dict(START.DEFAULTS) | {
        "repository": repository,
        "run_dir": run_dir,
        "account": "RoboNater",
        "issue": issue,
        "forge": forge,
        "allow_closed_issue": allow,
    }


def github_issue(
    *,
    number: int = 849,
    state: str = "OPEN",
    title: str = "Do the work",
    pull_requests: tuple[tuple[int, str, str], ...] = (),
    has_next: bool = False,
    end_cursor: str | None = None,
) -> dict[str, Any]:
    return {
        "data": {
            "repository": {
                "issue": {
                    "number": number,
                    "state": state,
                    "title": title,
                    "closedByPullRequestsReferences": {
                        "pageInfo": {
                            "hasNextPage": has_next,
                            "endCursor": end_cursor or ("cursor-1" if has_next else None),
                        },
                        "nodes": [
                            {"number": pr, "state": pr_state, "url": url}
                            for pr, pr_state, url in pull_requests
                        ],
                    },
                }
            }
        }
    }


def github_reader(payload: dict[str, Any]) -> Callable[[Sequence[str]], Any]:
    def read(command: Sequence[str]) -> Any:
        assert list(command[:3]) == ["gh", "api", "graphql"], command
        return payload

    return read


def test_a_closed_issue_is_refused_and_the_override_lets_it_through(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = github_issue(
        state="CLOSED",
        title="Already delivered",
        pull_requests=((830, "MERGED", "https://github.com/RoboNater/robomate/pull/830"),),
    )

    with pytest.raises(ValueError) as refused:
        START.preflight_issue(issue_values(), read_json=github_reader(payload))

    message = str(refused.value)
    assert "issue #849 is closed" in message
    assert "merged change request #830" in message
    assert "--allow-closed-issue" in message
    assert "issue #849: Already delivered (closed)" in capsys.readouterr().out

    START.preflight_issue(issue_values(allow=True), read_json=github_reader(payload))
    assert "continuing because --allow-closed-issue was given" in capsys.readouterr().out


def test_an_open_issue_a_merged_pr_closes_is_refused_then_the_override_warns(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = github_issue(
        pull_requests=((831, "MERGED", "https://github.com/RoboNater/robomate/pull/831"),)
    )

    with pytest.raises(ValueError, match="still open but merged change request"):
        START.preflight_issue(issue_values(), read_json=github_reader(payload))

    START.preflight_issue(issue_values(allow=True), read_json=github_reader(payload))
    out = capsys.readouterr().out
    assert "warning: issue #849 is still open" in out
    assert "continuing because --allow-closed-issue was given" in out


@pytest.mark.parametrize(
    "pull_requests",
    [
        (),
        ((832, "OPEN", "https://github.com/RoboNater/robomate/pull/832"),),
        ((833, "CLOSED", "https://github.com/RoboNater/robomate/pull/833"),),
    ],
)
def test_an_open_issue_without_a_merged_closing_pr_starts_as_before(
    pull_requests: tuple[tuple[int, str, str], ...],
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = github_issue(title="Still to do", pull_requests=pull_requests)

    START.preflight_issue(issue_values(), read_json=github_reader(payload))

    assert "issue #849: Still to do (open)" in capsys.readouterr().out


def test_the_github_read_names_the_issue_and_its_closing_pull_requests() -> None:
    seen: list[Sequence[str]] = []

    def read(command: Sequence[str]) -> Any:
        seen.append(command)
        return github_issue(title="Do the work")

    state = START.read_issue_state(issue_values(), read_json=read)

    assert state == START.IssueState(849, "Do the work", closed=False)
    command = list(seen[0])
    assert command[:3] == ["gh", "api", "graphql"]
    query = command[command.index("-f") + 1]
    assert "closedByPullRequestsReferences" in query
    assert "pageInfo{hasNextPage endCursor}" in query
    assert "after:$cursor" in query
    for field in ("owner=RoboNater", "name=robomate", "number=849"):
        assert field in command


def test_the_github_read_follows_a_next_page_to_a_merged_closing_pr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#903: a merged PR beyond the first page is still seen and refused."""

    pages = [
        github_issue(
            pull_requests=tuple(
                (
                    700 + index,
                    "OPEN",
                    f"https://github.com/RoboNater/robomate/pull/{700 + index}",
                )
                for index in range(20)
            ),
            has_next=True,
            end_cursor="cursor-2",
        ),
        github_issue(
            pull_requests=((77, "MERGED", "https://github.com/RoboNater/robomate/pull/77"),)
        ),
    ]
    commands: list[list[str]] = []

    def read(command: Sequence[str]) -> Any:
        commands.append(list(command))
        return pages[len(commands) - 1]

    with pytest.raises(ValueError, match="merged change request #77"):
        START.preflight_issue(issue_values(), read_json=read)

    assert len(commands) == 2
    assert "cursor=cursor-2" not in commands[0]
    assert "cursor=cursor-2" in commands[1]
    assert "issue #849: Do the work (open)" in capsys.readouterr().out


def test_a_merged_closing_pr_on_the_first_page_stops_the_read() -> None:
    """#903: once a merged closing PR is found, later pages are not requested."""

    commands: list[list[str]] = []

    def read(command: Sequence[str]) -> Any:
        commands.append(list(command))
        return github_issue(
            pull_requests=((78, "MERGED", "https://github.com/RoboNater/robomate/pull/78"),),
            has_next=True,
            end_cursor="cursor-2",
        )

    state = START.read_issue_state(issue_values(), read_json=read)

    assert state.merged_pull_requests == (
        START.MergedPullRequest(78, "https://github.com/RoboNater/robomate/pull/78"),
    )
    assert len(commands) == 1


def test_a_closed_issue_stops_before_a_second_page_that_would_fail() -> None:
    """#903 r1-1: a closed issue decides from page 1; later pages are not read."""

    commands: list[list[str]] = []

    def read(command: Sequence[str]) -> Any:
        commands.append(list(command))
        if len(commands) > 1:
            raise START.IssueReadError("gh api graphql timed out")
        return github_issue(
            state="CLOSED",
            title="Already delivered",
            pull_requests=tuple(
                (
                    700 + index,
                    "OPEN",
                    f"https://github.com/RoboNater/robomate/pull/{700 + index}",
                )
                for index in range(20)
            ),
            has_next=True,
            end_cursor="cursor-2",
        )

    with pytest.raises(ValueError, match="issue #849 is closed"):
        START.preflight_issue(issue_values(), read_json=read)

    assert len(commands) == 1


def test_closing_references_past_the_page_limit_warn_instead_of_starting_silently(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#903: an unread tail of closing references is reported, not ignored silently."""

    monkeypatch.setattr(START, "_GITHUB_CLOSING_PAGE_LIMIT", 2)
    page = github_issue(
        pull_requests=((601, "OPEN", "https://github.com/RoboNater/robomate/pull/601"),),
        has_next=True,
        end_cursor="more",
    )
    calls = 0

    def read(command: Sequence[str]) -> Any:
        nonlocal calls
        calls += 1
        return page

    START.preflight_issue(issue_values(), read_json=read)

    out = capsys.readouterr().out
    assert calls == 2
    assert "closing references for issue #849 incomplete: checked the first 2" in out
    assert "a merged change request may be missed" in out


@pytest.mark.parametrize(
    ("page_info", "detail"),
    [
        (None, "closing references without pageInfo"),
        ({"hasNextPage": "yes", "endCursor": "cursor-2"}, "pageInfo without hasNextPage"),
        ({"hasNextPage": True, "endCursor": None}, "hasNextPage without an endCursor"),
    ],
)
def test_a_malformed_closing_page_info_warns_and_continues(
    page_info: dict[str, Any] | None,
    detail: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#903 r1-2: pageInfo that cannot drive pagination is unreadable, not empty."""

    payload = github_issue()
    refs = payload["data"]["repository"]["issue"]["closedByPullRequestsReferences"]
    if page_info is None:
        del refs["pageInfo"]
    else:
        refs["pageInfo"] = page_info

    with pytest.raises(START.IssueReadError, match=detail):
        START.read_issue_state(issue_values(), read_json=github_reader(payload))

    START.preflight_issue(issue_values(), read_json=github_reader(payload))
    out = capsys.readouterr().out
    assert "warning: could not check issue #849 before starting" in out
    assert detail in out and "continuing" in out


def test_forge_json_decodes_one_document_or_paginated_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#903: `glab api --paginate` prints one array per page, back to back."""

    outputs = iter(['{"issue": 1}', '[{"iid": 1}][{"iid": 2}]', ""])
    seen: list[list[str]] = []

    def fake_run(command: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(list(command))
        return subprocess.CompletedProcess(command, 0, next(outputs), "")

    monkeypatch.setattr(shutil, "which", lambda name: f"/tools/{name}")
    monkeypatch.setattr(START.subprocess, "run", fake_run)

    assert START.forge_json(["glab", "api", "one"]) == {"issue": 1}
    assert START.forge_json(["glab", "api", "two"]) == [{"iid": 1}, {"iid": 2}]
    with pytest.raises(START.IssueReadError, match="returned no JSON"):
        START.forge_json(["glab", "api", "three"])
    assert seen[0][0] == "/tools/glab"


@pytest.mark.parametrize("program", ["gh", "glab"])
def test_forge_json_resolves_command_with_shutil_which(
    program: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []

    def fake_run(command: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(list(command))
        return subprocess.CompletedProcess(command, 0, "{}", "")

    monkeypatch.setattr(shutil, "which", lambda name: f"/tools/{name}")
    monkeypatch.setattr(START.subprocess, "run", fake_run)
    assert START.forge_json([program, "api", "user"]) == {}
    assert seen == [[f"/tools/{program}", "api", "user"]]


def test_forge_json_reports_missing_executable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing executable keeps the old IssueReadError without starting a child."""

    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no forge query should run when shutil.which finds nothing")

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(START.subprocess, "run", fail)
    with pytest.raises(START.IssueReadError, match="could not run gh"):
        START.forge_json(["gh", "api", "graphql"])


@pytest.mark.parametrize("program", ["gh", "glab"])
def test_forge_json_uses_the_cmd_shim_resolved_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, program: str
) -> None:
    """#1051: a .cmd shim on PATH is started by its resolved path."""

    bin_dir = tmp_path / "bin"
    shim = install_forge_shim(bin_dir, program, RECORD_ARGS + "print('{\"ok\": true}')\n")
    log = tmp_path / "shim.json"
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("FORGE_SHIM_LOG", str(log))
    real_run = subprocess.run
    seen: list[list[str]] = []

    def spy(command: Sequence[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(list(command))
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(START.subprocess, "run", spy)
    assert START.forge_json([program, "api", "user"]) == {"ok": True}
    assert json.loads(log.read_text(encoding="utf-8")) == ["api", "user"]
    assert [Path(command[0]).resolve() for command in seen] == [shim.resolve()]


def test_a_read_failure_warns_and_continues(capsys: pytest.CaptureFixture[str]) -> None:
    def unreadable(command: Sequence[str]) -> Any:
        raise START.IssueReadError("gh is not logged in")

    START.preflight_issue(issue_values(), read_json=unreadable)

    out = capsys.readouterr().out
    assert "warning: could not check issue #849 before starting" in out
    assert "gh is not logged in" in out and "continuing" in out


def test_a_missing_forge_cli_warns_and_continues(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError("gh")

    monkeypatch.setattr(START.subprocess, "run", missing)

    START.preflight_issue(issue_values())

    out = capsys.readouterr().out
    assert "warning: could not check issue #849" in out and "continuing" in out


def test_a_failed_forge_command_warns_with_its_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def failed(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args[0], 1, "", "HTTP 401: Bad credentials")

    monkeypatch.setattr(shutil, "which", lambda name: f"/tools/{name}")
    monkeypatch.setattr(START.subprocess, "run", failed)

    START.preflight_issue(issue_values())

    out = capsys.readouterr().out
    assert "HTTP 401: Bad credentials" in out and "continuing" in out


def test_a_local_origin_with_an_explicit_github_forge_only_warns(
    capsys: pytest.CaptureFixture[str],
) -> None:
    START.preflight_issue(
        issue_values(repository="/srv/origin.git", forge="github"),
        read_json=github_reader(github_issue()),
    )

    out = capsys.readouterr().out
    assert "warning: could not check issue #849" in out
    assert "is not a GitHub repository URL" in out and "continuing" in out


def test_a_lane_naming_a_different_issue_warns(capsys: pytest.CaptureFixture[str]) -> None:
    START.preflight_issue(
        issue_values(run_dir="/runs/p1029-i502"),
        read_json=github_reader(github_issue()),
    )

    out = capsys.readouterr().out
    assert "warning: run_dir 'p1029-i502' names issue #502" in out
    assert "this run's issue is #849" in out


def test_the_gitlab_read_uses_glab_and_follows_a_merged_closing_mr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    commands: list[list[str]] = []

    def read(command: Sequence[str]) -> Any:
        commands.append(list(command))
        endpoint = command[2]
        if "closed_by" in endpoint:
            return [
                {
                    "iid": 44,
                    "state": "merged",
                    "web_url": "https://gitlab.example/group/project/-/merge_requests/44",
                }
            ]
        return {"iid": 12, "state": "opened", "title": "GitLab work"}

    with pytest.raises(ValueError, match="merged change request #44"):
        START.preflight_issue(
            issue_values(
                issue=12,
                repository="https://gitlab.example/group/project.git",
                forge="gitlab",
            ),
            read_json=read,
        )

    assert "issue #12: GitLab work (open)" in capsys.readouterr().out
    assert commands[0][:2] == ["glab", "api"]
    assert commands[0][2] == "projects/group%2Fproject/issues/12"
    assert commands[1][2] == "projects/group%2Fproject/issues/12/closed_by?per_page=100"
    assert "--paginate" in commands[1]
    assert "--hostname=gitlab.example" in commands[0]


def test_the_gitlab_read_decodes_every_paginated_closing_merge_request_page(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#903: glab api --paginate prints one array per page; a merged MR on page 2 counts."""

    def page(*rows: str) -> str:
        return "[" + ",".join(rows) + "]"

    issued = '{"iid":12,"state":"opened","title":"GitLab work"}'
    closing = page(
        '{"iid":44,"state":"opened","web_url":'
        '"https://gitlab.example/group/project/-/merge_requests/44"}'
    ) + page(
        '{"iid":45,"state":"merged","web_url":'
        '"https://gitlab.example/group/project/-/merge_requests/45"}'
    )
    seen: list[list[str]] = []

    def fake_run(command: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(list(command))
        body = closing if "closed_by" in command[2] else issued
        return subprocess.CompletedProcess(command, 0, body, "")

    monkeypatch.setattr(shutil, "which", lambda name: f"/tools/{name}")
    monkeypatch.setattr(START.subprocess, "run", fake_run)

    with pytest.raises(ValueError, match="merged change request #45"):
        START.preflight_issue(
            issue_values(
                issue=12,
                repository="https://gitlab.example/group/project.git",
                forge="gitlab",
            )
        )

    assert "--paginate" in seen[1]
    assert "issue #12: GitLab work (open)" in capsys.readouterr().out


def test_start_refuses_a_closed_issue_before_creating_the_run_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = github_issue(state="CLOSED", title="Already delivered")
    monkeypatch.setattr(START, "forge_json", lambda command: payload)

    code = START.main(
        [
            "--repository",
            "https://github.com/RoboNater/robomate.git",
            "--run-dir",
            str(tmp_path / "run"),
            "--account",
            "RoboNater",
            "--issue",
            "849",
        ]
    )

    captured = capsys.readouterr()
    assert code == 1
    assert "issue #849: Already delivered (closed)" in captured.out
    assert "refusing to start a run" in captured.err
    assert not (tmp_path / "run").exists()


# -- subprocess text decoding ----------------------------------------------------------


def test_start_agents_names_utf8_decoding_for_a_non_ascii_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#871: a real UTF-8 child log is unaffected by the parent's cp1252 locale."""

    child = tmp_path / "child.py"
    child.write_text(
        "import sys\nsys.stdout.buffer.write('quote\\u201d\\n'.encode('utf-8'))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        START,
        "launch_words",
        lambda run, agent, *, interactive: [sys.executable, str(child)],
    )
    monkeypatch.setattr(START, "operator_environment", lambda checkout: dict(os.environ))
    # Model a Windows cp1252 parent even when this test runs on a UTF-8 host.
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: "cp1252")
    run = START.Run(dict(START.DEFAULTS), {}, tmp_path / "run", tmp_path, "test")

    START.start_agents(run)
    try:
        for process in run.agents.values():
            assert process.wait(timeout=LIVENESS_S) == 0
    finally:
        for stream in run.logs:
            stream.close()

    for agent in START.AGENTS:
        assert (run.logs_dir / f"{agent}.log").read_bytes() == "quote\u201d\n".encode("utf-8")
        assert run.agents[agent].encoding == "utf-8"
        assert run.agents[agent].errors == "replace"


# -- end to end ----------------------------------------------------------------------


def git(*words: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", *words], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def smoke(tmp_path: Path) -> dict[str, Any]:
    """The isolated smoke environment (#145) with a local origin and harness shims."""

    source = tmp_path / "source"
    source.mkdir()
    git("init", "-q", "-b", "main", cwd=source)
    git(
        "-c", "user.name=t", "-c", "user.email=t@example.com",
        "commit", "-q", "--allow-empty", "-m", "start", cwd=source,
    )  # fmt: skip
    origin = tmp_path / "origin.git"
    git("clone", "-q", "--bare", str(source), str(origin))
    shims = tmp_path / "bin"
    HARNESS.install(shims)
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in (
            "ROBOMATE_HUB_URL",
            "HUB_STATE_DIR",
            "PYTEST_XDIST_AUTO_NUM_WORKERS",
            "CLAUDE_CONFIG_DIR",
        )
        and not key.startswith(("ROBOMATE_TOKEN", "HUB_"))
    } | {
        "PATH": str(shims) + os.pathsep + os.environ.get("PATH", ""),
        "XDG_STATE_HOME": str(tmp_path / "xdg-state"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"),
        "LOCALAPPDATA": str(tmp_path / "localappdata"),
        "APPDATA": str(tmp_path / "appdata"),
        "ROBOMATE_OPERATOR_TOKEN_FILE": str(tmp_path / "operator-token"),
        "ROBOMATE_BASE_PORT": str(reserve_port_block()),
        "MOCK_HARNESS_LOG": str(tmp_path / "harness.jsonl"),
        # Hang bounds for the stand-ins, not budgets.
        "MOCK_HARNESS_DEADLINE_S": str(4 * LIVENESS_S),
        "PYTHONIOENCODING": "utf-8",
    }
    # Child launchers are real processes, with a local origin. Stub forge delivery
    # for that origin and sandbox availability on the CI host. The scripted run
    # lives under pytest's own (possibly long) temporary root, so the start-run
    # and launcher lane tmp check is neutralised here (#769); its limit and real
    # socket are covered by their own tests.
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    write(
        hooks / "sitecustomize.py",
        "import os, subprocess, sys\n"
        "_run = subprocess.run\n"
        "def run(args, *a, **kw):\n"
        "    if isinstance(args, list) and args and str(args[0]).endswith("
        "'verify-sandboxes.sh'):\n"
        "        return subprocess.CompletedProcess(args, 0, '', '')\n"
        "    if os.environ.get('MOCK_TRACE_START_RUN_DOWN') and sys.argv[0].endswith("
        "'start-run.py') and isinstance(args, list) and args[1:] == ['-m', 'robomate', 'down']:\n"
        "        print('test trace: start-run called robomate down', flush=True)\n"
        "    return _run(args, *a, **kw)\n"
        "subprocess.run = run\n"
        "if sys.argv[0].endswith(('start-run.py', 'agent-launcher.py')):\n"
        "    import launcher_common\n"
        "    launcher_common.claude_lane_tmp_problem = lambda *a, **k: None\n"
        "if sys.argv[1:2] == ['up']:\n"
        "    from agent_hub import app\n"
        "    from agent_hub.merge_gate import CiStatus, GateReport, Mergeable, PrState\n"
        "    class ScriptedForge:\n"
        "        async def check(self, url, head):\n"
        "            pr_only = os.environ.get('MOCK_DELIVER_PR')\n"
        "            state = PrState.OPEN if pr_only else PrState.MERGED\n"
        "            merged = None if state == PrState.OPEN else 'a' * 40\n"
        "            return GateReport(url, state, head, head, True, CiStatus.PASS, []"
        ", 'main', head, head, False, Mergeable.CLEAN, 'clean', merged_sha=merged)\n"
        "    app.select_gate = lambda *_: ScriptedForge()\n",
    )
    env["PYTHONPATH"] = os.pathsep.join(
        (str(hooks), str(ROOT / "internal"), env.get("PYTHONPATH", ""))
    ).rstrip(os.pathsep)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    write(
        codex_home / "config.toml",
        '[mcp_servers.robomate]\ncommand = "uv"\ntool_timeout_sec = 1900\n'
        '[mcp_servers.robomate.env]\nHUB_MCP_TIMEOUT_S = "1900"\n',
    )
    home = tmp_path / "home"
    home.mkdir()
    write(
        home / ".claude.json",
        '{"mcpServers":{"robomate":{"type":"stdio","timeout":1900000,'
        '"env":{"HUB_MCP_TIMEOUT_S":"1900"}}}}',
    )
    env.update({"HOME": str(home), "USERPROFILE": str(home), "CODEX_HOME": str(codex_home)})
    config = write(
        tmp_path / "run.toml",
        f"repository = {json.dumps(str(origin))}\n"
        f"run_parent_dir = {json.dumps(str(tmp_path / 'runs'))}\n"
        'run_dir = "scripted"\naccount = "example-bot"\nforge = "github"\n'
        'alice_model = "claude-opus-5-5"\nalice_effort = "high"\n'
        'bob_model = "claude-sonnet-5-5"\nbob_effort = "max"\n'
        'charlie_model = "gpt-5.6-sol"\ncharlie_effort = "medium"\n'
        "pytest_workers = 3\nmax_resumes = 0\n\n[policy]\nmax_review_rounds = 2\n",
    )
    return {"root": tmp_path, "env": env, "config": config, "origin": origin}


def agent_rows(database: Path) -> dict[str, dict[str, Any]]:
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    try:
        return {row["name"]: dict(row) for row in connection.execute("SELECT * FROM agent")}
    finally:
        connection.close()


@pytest.mark.parametrize("selection", ["issue", "work_file", "pr"])
def test_one_start_runs_the_team_headless_to_a_done_run(
    smoke: dict[str, Any], selection: str
) -> None:
    root: Path = smoke["root"]
    work = write(root / "statement.md", "Scripted work: change nothing.\n")
    select = ["--work-file", str(work)] if selection == "work_file" else ["--issue", "7"]
    environment = smoke["env"].copy()
    if selection == "pr":
        select += ["--policy", "deliver=pr"]
        environment["MOCK_DELIVER_PR"] = "1"
    if selection == "work_file":
        # A clone that already exists is reused. Its repository layer lowers
        # stall_after_min, which makes this run's stall_action_after_min valid (r1-1).
        clone = root / "runs" / "scripted" / "scripted"
        git("clone", "-q", "--", str(smoke["origin"].resolve()), str(clone))
        layer = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=clone))
        (layer / "robomate").mkdir()
        write(layer / "robomate" / "config.toml", "stall_after_min = 5\n")
        select += ["--policy", "stall_action_after_min=10"]

    done = subprocess.run(
        [sys.executable, str(ROOT / "scripts/start-run.py"), "--config", str(smoke["config"]),
         *select],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        # A hang bound for a hub start and three agents, not a budget.
        timeout=5 * LIVENESS_S,
    )  # fmt: skip

    run_dir = root / "runs" / "scripted"
    logs = "\n".join(
        f"--- {path.name} ---\n{path.read_text(encoding='utf-8', errors='replace')[-3000:]}"
        for path in sorted((run_dir / "logs").glob("*.log"))
    )
    assert done.returncode == 0, f"{done.stdout}\n{done.stderr}\n{logs}"
    assert "workflow done" in done.stdout
    assert "hub scripted stopped" in done.stdout
    checkout = run_dir / "scripted"
    state = run_dir / "scripted.robomate" / "scripted" / "state"

    # The hub this start began is stopped.
    status = subprocess.run(
        [sys.executable, "-m", "robomate", "status", "--json"],
        cwd=checkout,
        env=smoke["env"],
        capture_output=True,
        text=True,
        timeout=2 * LIVENESS_S,
    )
    assert status.returncode == 1 and json.loads(status.stdout)["running"] is False

    # Each agent was launched once, headless, in its own worktree, with its settings.
    launched = [
        json.loads(line)
        for line in (root / "harness.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    by_agent = {Path(record["cwd"]).name: record for record in launched}
    assert sorted(by_agent) == ["alice", "bob", "charlie"] and len(launched) == 3
    values = tomllib.loads(smoke["config"].read_text(encoding="utf-8"))
    versions = {"claude-code": "2.1.999", "codex": "0.999.0"}
    for agent, record in by_agent.items():
        harness = "codex" if agent == "charlie" else "claude-code"
        argv = record["argv"]
        if agent != "alice":
            assert record["prompt"].startswith(f"Join robomate as {agent}, {START.AGENTS[agent]}.")
            assert (
                "Every reply must contain a tool call until await_assignment returns release: true"
                in record["prompt"]
            )
            assert "If you wait for CI or other work, wait in the foreground" in record["prompt"]
            assert "Wait for CI" + " and other work in the foreground" not in record["prompt"]
            assert (
                "Do not end your turn until await_assignment returns release: true"
                in record["prompt"]
            )
        assert record["harness"] == harness
        assert argv[argv.index("--model") + 1] == values[f"{agent}_model"]
        if harness == "codex":
            assert argv[:2] == ["exec", "-C"] and argv[-1] == "-"
            # #790: Codex prints JSONL events so the agent log is parseable.
            assert "--json" in argv
            assert f"model_reasoning_effort={values['charlie_effort']}" in argv
        else:
            assert argv[-2] == "-p"
            # #770: Claude Code prints one JSON event per line as it happens.
            assert argv[argv.index("--output-format") + 1] == "stream-json"
            assert "--verbose" in argv
            join_line = f"Join robomate as {agent}, {START.AGENTS[agent]}."
            if agent == "alice":
                assert argv[-1].startswith(join_line)
                assert "get_state" in argv[-1] and "start_workflow()" in argv[-1]
                assert "operator abandonment procedure" in argv[-1]
                assert "report the missing tools in your final message and end the turn" in argv[-1]
            else:
                assert argv[-1] == record["prompt"]
            assert argv[argv.index("--effort") + 1] == values[f"{agent}_effort"]
            assert argv[argv.index("--permission-prompts") + 1] == "none"
        assert not any(
            "--mcp-config" in word or ("prompt" in word.lower() and word != "--permission-prompts")
            for word in argv
        )
        assert record["env"]["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "3"
        # The harness works in its own worktree with no launcher venv (#486).
        assert record["env"]["PWD"] == str(Path(record["cwd"]).resolve())
        assert record["env"]["VIRTUAL_ENV"] is None
        if os.environ.get("VIRTUAL_ENV"):
            venv_bin = (
                Path(os.environ["VIRTUAL_ENV"]) / ("Scripts" if os.name == "nt" else "bin")
            ).resolve()
            entries = [Path(entry).resolve() for entry in record["env"]["PATH"].split(os.pathsep)]
            assert venv_bin not in entries
        cache = Path(record["env"]["UV_CACHE_DIR"])
        assert cache.resolve() == (run_dir / "tmp" / agent / "uv-cache").resolve()
        if os.name != "nt":
            assert cache.stat().st_mode & 0o777 == 0o700
        assert record["bridge_env"]["HUB_HARNESS_VERSION"] == versions[harness]
        # The stricter Codex stand-in forwards no ROBOMATE_*/HUB_* variable
        # unless a -c override names it: the hub-id pin must reach the bridge,
        # or a missing -c would leave join with no hub (#511).
        pinned = record["bridge_env"]["ROBOMATE_HUB_ID"]
        assert isinstance(pinned, str) and pinned

    # The hub recorded each agent's launcher identity with source env (#402).
    agents = agent_rows(state / "hub.db")
    for agent in START.AGENTS:
        row = agents[agent]
        harness = "codex" if agent == "charlie" else "claude-code"
        assert row["harness"] == harness and row["harness_source"] == "env"
        assert row["harness_version"] == versions[harness]
        assert row["provider"] == ("openai" if agent == "charlie" else "anthropic")
        assert (row["model"], row["model_source"]) == (values[f"{agent}_model"], "env")
        assert (row["effort"], row["effort_source"]) == (values[f"{agent}_effort"], "env")

    # The submitted statement: the work, the counter rules and the account.
    connection = sqlite3.connect(state / "hub.db")
    try:
        goal, policy, status_value = connection.execute(
            "SELECT goal, policy_json, status FROM workflow"
        ).fetchone()
    finally:
        connection.close()
    assert status_value == "done"
    expected_start = (
        "Address issue `#7` and deliver its pull request according to the run policy "
        "(merge by default)."
        if selection != "work_file"
        else "Scripted work: change nothing.\n\nWhen the work is ready, deliver its pull request"
    )
    assert goal.startswith(expected_start)
    assert goal.endswith("Forge comment identity account: `example-bot`.")
    stored = json.loads(policy)
    assert stored["max_review_rounds"] == 2
    assert stored["deliver"] == ("pr" if selection == "pr" else "merge")
    if selection == "work_file":
        assert "reusing checkout" in done.stdout
        assert (stored["stall_after_min"], stored["stall_action_after_min"]) == (5, 10)

    # Closeout reports were collected in the hub and exported (#215).
    run_id = next(path.name for path in (state / "runs").iterdir())
    closeout_dir = state / "runs" / run_id / "closeout"
    entries = json.loads((closeout_dir / "index.json").read_text(encoding="utf-8"))["authors"]
    assert {entry["author"]: entry["status"] for entry in entries} == {
        agent: "submitted" for agent in START.AGENTS
    }
    for entry in entries:
        assert (closeout_dir / entry["filename"]).is_file()
    # Each worker's only launch both submitted and reached its release wait.
    for worker in ("bob", "charlie"):
        output = (run_dir / "logs" / f"{worker}.log").read_text(encoding="utf-8")
        assert f"mock-harness: {worker} released" in output

    # #770: Claude Code's stream-json events reach the agent's log as they happen.
    for agent in ("alice", "bob"):
        output = (run_dir / "logs" / f"{agent}.log").read_text(encoding="utf-8")
        assert '"subtype": "init"' in output, output[-2000:]

    # Persisted Denise settings carry source, effective values and the log directory (#623).
    denise_settings = json.loads(
        (state / "runs" / run_id / "denise" / "settings.json").read_text(encoding="utf-8")
    )
    assert denise_settings["settings_from"] == "bob"
    assert denise_settings["harness"] == "claude-code"
    assert denise_settings["model"] == values["bob_model"]
    assert denise_settings["effort"] == values["bob_effort"]
    assert denise_settings["clean_login"] is False
    assert denise_settings["status"] == "ready"
    assert Path(denise_settings["logs_dir"]).resolve() == (run_dir / "logs").resolve()

    # The consultation command is printed once all agents have joined and again in the report.
    lines = done.stdout.splitlines()
    joined_idx = next(i for i, line in enumerate(lines) if "all agents joined" in line)
    consult_indices = [
        i for i, line in enumerate(lines) if "consult Denise about this run with: " in line
    ]
    assert len(consult_indices) == 2
    assert consult_indices[0] > joined_idx and consult_indices[1] > consult_indices[0]
    first_command = lines[consult_indices[0]].split("consult Denise about this run with: ", 1)[1]
    assert "--harness" not in first_command and "--run" not in first_command

    # Nothing rendered: the run directory holds the checkout, the hub's directory,
    # the agents' logs and their uv caches, and no config, prompt or script.
    assert sorted(path.name for path in run_dir.iterdir()) == [
        "logs",
        "scripted",
        "scripted.robomate",
        "tmp",
    ]
    assert sorted(path.name for path in (run_dir / "logs").iterdir()) == [
        "alice.log",
        "alice.log.lock",
        "bob.log",
        "bob.log.lock",
        "charlie.log",
        "charlie.log.lock",
        "hub.log",
    ]
    assert sorted(path.name for path in (run_dir / "tmp").iterdir()) == ["alice", "bob", "charlie"]


def test_a_short_lane_tmp_root_moves_each_agents_tmp_and_is_recorded(
    smoke: dict[str, Any],
    short_lane_tmp: Path,
) -> None:
    """#796: an over-long default lane tmp moves to <root>/<run_id>/<agent> when opted in."""

    root: Path = smoke["root"]
    lane_root = short_lane_tmp
    run_name = "scripted-" + "x" * 50
    text = (
        smoke["config"]
        .read_text(encoding="utf-8")
        .replace(
            'run_dir = "scripted"',
            f'run_dir = {json.dumps(run_name)}\nhub_name = "scripted"\n'
            f"lane_tmp_root = {json.dumps(str(lane_root))}",
        )
    )
    config = write(root / "lane-run.toml", text)
    done = subprocess.run(
        [sys.executable, str(ROOT / "scripts/start-run.py"), "--config", str(config),
         "--issue", "7"],
        cwd=root,
        env=smoke["env"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5 * LIVENESS_S,
    )  # fmt: skip

    run_dir = root / "runs" / run_name
    checkout = run_dir / "scripted"
    state = run_dir / "scripted.robomate" / "scripted" / "state"
    logs = "\n".join(
        f"--- {path.name} ---\n{path.read_text(encoding='utf-8', errors='replace')[-3000:]}"
        for path in sorted((run_dir / "logs").glob("*.log"))
    )
    assert done.returncode == 0, f"{done.stdout}\n{done.stderr}\n{logs}"
    assert "workflow done" in done.stdout

    connection = sqlite3.connect(state / "hub.db")
    try:
        (run_id,) = connection.execute("SELECT run_id FROM workflow").fetchone()
    finally:
        connection.close()

    # The default path really was over Claude Code's limit, so the root is doing the work.
    for agent in START.AGENTS:
        assert len(os.fsencode(str(run_dir / "tmp" / agent))) > 72

    launched = [
        json.loads(line)
        for line in (root / "harness.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    by_agent = {Path(record["cwd"]).name: record for record in launched}
    assert sorted(by_agent) == sorted(START.AGENTS)
    lane_dirs = set()
    for agent, record in by_agent.items():
        lane_tmp = Path(record["env"]["TMPDIR"])
        assert lane_tmp == lane_root / run_id / agent
        assert lane_tmp.is_dir()
        lane_dirs.add(lane_tmp)
        if os.name != "nt":
            assert lane_tmp.stat().st_mode & 0o777 == 0o700
            assert len(os.fsencode(str(lane_tmp))) <= 72
        # The uv cache stays under the run directory.
        assert Path(record["env"]["UV_CACHE_DIR"]) == run_dir / "tmp" / agent / "uv-cache"
    assert len(lane_dirs) == len(START.AGENTS)

    # Each launcher's launch row records the directory resume reuses.
    for agent in START.AGENTS:
        rows = [
            json.loads(line)
            for line in (state / "sessions" / f"{agent}.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        start = next(row for row in rows if row["event"] == "start")
        assert start["lane_tmp_dir"] == str(lane_root / run_id / agent)

    assert f"lane tmp directories: {lane_root / run_id}" in done.stdout
    assert checkout.is_dir()


def test_a_hand_resumed_launcher_keeps_the_hub_up_after_the_original_ones_exit(
    smoke: dict[str, Any],
) -> None:
    """Item 4 (a) of #491: the hub outlives the launchers this start began.

    Every launcher the command started exits while the run is unfinished; the
    operator then resumes all three by hand under new launchers, and the hub
    stays up until the run is done, so the hand recovery is never cut off.
    """

    root: Path = smoke["root"]
    hooks = root / "hooks"
    shutil.copyfile(
        Path(__file__).with_name("start_run_diagnostics.py"), hooks / "start_run_diagnostics.py"
    )
    # The existing sitecustomize reaches the isolated hub and the real MCP
    # bridge subprocesses. Keep these observers scoped to this smoke test.
    with (hooks / "sitecustomize.py").open("a", encoding="utf-8") as hook:
        hook.write(
            "from pathlib import Path\n"
            "if sys.argv[1:2] == ['up']:\n"
            "    from start_run_diagnostics import observe_hub\n"
            "    observe_hub(Path(__file__).parent)\n"
            "if sys.argv[1:2] == ['mcp']:\n"
            "    from start_run_diagnostics import observe_bob_bridge\n"
            "    observe_bob_bridge(Path(__file__).parent)\n"
        )
    # Keep the mock Codex stand-in out of the environment: it forwards only the
    # HUB_* variables its `-c` flags name, and the short loss grace below needs
    # every live bridge to receive its heartbeat setting.
    config = write(
        root / "resume-run.toml",
        smoke["config"]
        .read_text(encoding="utf-8")
        .replace("pytest_workers = 3", 'pytest_workers = 3\ncharlie_harness = "claude"'),
    )
    barrier = root / "join-barrier"
    env = smoke["env"] | {
        "MOCK_HARNESS_EXIT_AFTER_JOIN": str(barrier),
        # stop_hub prints "hub ... stopped" even if its child already exited.
        "MOCK_TRACE_START_RUN_DOWN": "1",
        "HUB_HEARTBEAT_S": "1",
        "HUB_LOST_AFTER_S": "8",
        "HUB_SWEEP_INTERVAL_S": "1",
    }
    output = root / "start-run.out"
    run_dir = root / "runs" / "scripted"
    checkout = run_dir / "scripted"
    # The hand-resumed bridges inherit this environment and must heartbeat
    # inside the hub's short loss grace, or they are declared lost mid-work.
    resume_env = smoke["env"] | {"HUB_HEARTBEAT_S": "1"}
    resume_logs = {agent: root / f"{agent}-resume.log" for agent in START.AGENTS}
    logs: list[Any] = []
    resumes: dict[str, subprocess.Popen[str]] = {}
    started: subprocess.Popen[str] | None = None
    try:
        with output.open("w", encoding="utf-8") as stream:
            started = subprocess.Popen(
                [sys.executable, str(ROOT / "scripts/start-run.py"), "--config", str(config),
                 "--issue", "7"],
                cwd=root,
                env=env,
                stdout=stream,
                stderr=subprocess.STDOUT,
                text=True,
            )  # fmt: skip
        # Every original launcher joins and waits, so the command sees a full
        # team before any of them exits.
        wait_until_sync(
            lambda: (
                all((barrier / agent).is_file() for agent in START.AGENTS)
                or started.poll() is not None
            ),
            "the original launchers join",
            timeout_s=3 * LIVENESS_S,
        )
        assert started.poll() is None
        (barrier / "go").write_text("go\n", encoding="utf-8")

        # After their exits the command keeps the hub up for the hand recovery.
        wait_until_sync(
            lambda: (
                "waiting until the run is done" in output.read_text(encoding="utf-8")
                or started.poll() is not None
            ),
            "start-run keeps the hub after its launchers exit",
            # A hub start, three joins and exits, then the wait: a hang bound.
            timeout_s=3 * LIVENESS_S,
        )
        assert started.poll() is None

        for agent, path in resume_logs.items():
            log = path.open("w", encoding="utf-8")
            logs.append(log)
            resumes[agent] = subprocess.Popen(
                [sys.executable, str(ROOT / "scripts/agent-launcher.py"), "resume",
                 agent, "--hub", str(checkout), "--max-resumes", "0",
                 "--predecessor-poll-s", "0.5"],
                cwd=checkout,
                env=resume_env,
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
            )  # fmt: skip

        # The command did not stop the hub under the hand-resumed launchers.
        status = subprocess.run(
            [sys.executable, "-m", "robomate", "status", "--json"],
            cwd=checkout,
            env=smoke["env"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2 * LIVENESS_S,
        )
        assert status.returncode == 0, status.stdout + status.stderr
        assert json.loads(status.stdout).get("hub_id")
        assert started.poll() is None

        for agent, resume in resumes.items():
            code = resume.wait(timeout=5 * LIVENESS_S)
            assert code == 0, f"{agent}'s hand-resumed launcher exited with {code}"
        # #791: each hand resume appended to the run's agent log while start-run
        # was still up: the first launch, then manual_resume, then its output.
        for agent, harness, marker in (
            ("alice", "claude-code", '"subtype": "init"'),
            ("bob", "claude-code", '"subtype": "init"'),
            ("charlie", "claude-code", '"subtype": "init"'),
        ):
            text = (run_dir / "logs" / f"{agent}.log").read_text(encoding="utf-8")
            manual = text.index(f"agent-launcher: manual_resume ({harness})")
            assert marker in text[:manual], f"{agent}: no first launch before manual_resume"
            assert marker in text[manual:], f"{agent}: no resumed output in the run log"
        started.wait(timeout=5 * LIVENESS_S)
        printed = output.read_text(encoding="utf-8")
        assert "workflow done" in printed
        assert "hub scripted stopped" in printed
    except (Exception, pytest.fail.Exception) as failure:
        # Capture the exits and log tails before cleanup can kill a process.
        exits = {agent: process.poll() for agent, process in resumes.items()}
        if started is not None:
            exits["start-run"] = started.poll()
        diagnostics = [f"Process exit codes before cleanup (None means running): {exits}"]
        hub_state = run_dir / "scripted.robomate" / "scripted" / "state"
        try:
            diagnostics.append(failure_details(hooks, hub_state / "hub.db"))
        except Exception as exc:
            diagnostics.append(f"Heartbeat diagnostics unavailable: {exc!r}")
        for path in (
            output,
            run_dir / "logs/hub.log",
            hub_state / "logs/hub.log",
            *resume_logs.values(),
        ):
            try:
                tail = path.read_text(encoding="utf-8", errors="replace")[-5000:]
            except OSError as exc:
                tail = f"(log unavailable: {exc.strerror})"
            diagnostics.append(f"--- {path.relative_to(root)} (tail) ---\n{tail or '(empty log)'}")
        failure.add_note("\n".join(diagnostics))
        raise
    finally:
        for process in [started, *resumes.values()]:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
        for log in logs:
            log.close()


@pytest.mark.skipif(os.name == "nt", reason="SIGTERM is TerminateProcess on Windows")
def test_without_auto_start_it_prints_the_starts_and_sigterm_stops_its_hub(
    smoke: dict[str, Any],
) -> None:
    root: Path = smoke["root"]
    output = root / "start-run.out"
    with output.open("w", encoding="utf-8") as stream:
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts/start-run.py"), "--config", str(smoke["config"]),
             "--issue", "7", "--no-auto-start"],
            cwd=root,
            env=smoke["env"],
            stdout=stream,
            stderr=subprocess.STDOUT,
        )  # fmt: skip
    try:
        wait_until_sync(
            lambda: (
                "waiting until the run is done" in output.read_text(encoding="utf-8")
                or process.poll() is not None
            ),
            "start-run waits for the run",
            # A hub start on a starved runner, then a submit: a hang bound.
            timeout_s=3 * LIVENESS_S,
        )
        assert process.poll() is None, output.read_text(encoding="utf-8")
        process.send_signal(signal.SIGTERM)
        code = process.wait(timeout=3 * LIVENESS_S)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    printed = output.read_text(encoding="utf-8")
    assert code == 130, printed
    launch_dir = root / "runs" / "scripted" / "launch"
    for agent, role in START.AGENTS.items():
        script = launch_dir / f"{agent}.sh"
        assert script.is_file()
        assert f"bash '{script}'" in printed
        content = script.read_text(encoding="utf-8")
        assert f"\n    '{agent}'\n" in content
        assert f"\n    '--role'\n    '{role}'\n" in content
        assert content.rstrip().endswith('exec "${command[@]}" "$@"')
        assert "'--interactive'" in content
    readme = (launch_dir / "README.txt").read_text(encoding="utf-8")
    assert len(readme.splitlines()) == 3
    for agent in START.AGENTS:
        assert f"{agent}.sh - start {agent} ({START.AGENTS[agent]})" in readme
    assert "hub scripted stopped" in printed
    # Nothing was launched, and the hub this command started is down.
    assert not (root / "harness.jsonl").exists()
    status = subprocess.run(
        [sys.executable, "-m", "robomate", "status", "--json"],
        cwd=root / "runs" / "scripted" / "scripted",
        env=smoke["env"],
        capture_output=True,
        text=True,
        timeout=2 * LIVENESS_S,
    )
    assert status.returncode == 1 and json.loads(status.stdout)["running"] is False


@pytest.mark.parametrize("clean_login", [False, True])
def test_final_report_passes_clean_login_from_cli_and_saved_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clean_login: bool,
) -> None:
    values, policy = settings(*(["--denise-clean-login"] if clean_login else []))
    saved = tmp_path / "run.toml"
    START.write_config(saved, values, policy)
    restored, _ = settings("--config", str(saved))
    assert restored["denise_clean_login"] is clean_login
    run = START.Run(restored, {}, tmp_path, tmp_path / "checkout", "test")
    monkeypatch.setattr(
        START,
        "hub_status",
        lambda _: {
            "workflow": {"status": "done", "run_id": "20261109_abcdef12"},
        },
    )
    assert START.report(run)
    output = capsys.readouterr().out
    assert "consult Denise" in output
    assert ("--clean-login" in output) is clean_login
    # Every agent's saved conversation is one runnable ask command away (#491).
    # Build the expected form with the report's own quoting: Windows renders the
    # whole command as a PowerShell call with every word quoted.
    for agent in START.AGENTS:
        expected = START.launcher_hint(run, agent, "ask")
        assert expected.startswith("uv run --locked --project ") or expected.startswith(
            "& 'uv' 'run' '--locked' '--project' "
        )
        assert f"ask {agent} about this run with: {expected}" in output
        assert str(run.checkout) in expected


def test_report_skip_names_the_inherited_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    harness = "devin"
    values, policy = settings("--bob-harness", harness)
    run = START.Run(values, policy, tmp_path, tmp_path / "checkout", "test", run_id="test-run")
    monkeypatch.setattr(START, "hub_status", lambda _: None)
    START.report(run)
    output = capsys.readouterr().out
    assert f"Denise skipped: inherited harness {harness} is not yet supported" in output
    assert "--denise-harness" in output
    assert "consult Denise" not in output


def test_doctor_only_harness_does_not_need_team_mcp(
    smoke: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    values, policy = settings(
        "--config", str(smoke["config"]), "--issue", "7", "--charlie-harness", "claude",
        "--denise-harness", "codex",
    )  # fmt: skip
    checked: list[tuple[str, str | None]] = []

    def stop_after_preflight(_: dict[str, Any]) -> None:
        raise RuntimeError("preflight finished")

    def record(harness: str, mode: str | None = None) -> None:
        checked.append((harness, mode))

    # The run dir is pytest's own (possibly long) temporary root; this test
    # verifies the MCP preflight order, not the lane tmp check (#769).
    monkeypatch.setattr(START, "check_lane_tmp", lambda values: None)
    monkeypatch.setattr(START, "check_mcp_entry", record)
    monkeypatch.setattr(START, "probe_versions", stop_after_preflight)
    with pytest.raises(RuntimeError, match="preflight finished"):
        START.start(values, policy)
    assert checked == [("claude-code", "print")]


def test_no_auto_start_preflight_keeps_the_presence_only_check(
    smoke: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#771 r1-3a: printed interactive commands must not need a long-hold budget."""
    values, policy = settings("--config", str(smoke["config"]), "--issue", "7", "--no-auto-start")
    checked: list[tuple[str, str | None]] = []

    def stop_after_preflight(_: dict[str, Any]) -> None:
        raise RuntimeError("preflight finished")

    def record(harness: str, mode: str | None = None) -> None:
        checked.append((harness, mode))

    # The run dir is pytest's own (possibly long) temporary root; this test
    # verifies the presence-only preflight, not the lane tmp check (#769).
    monkeypatch.setattr(START, "check_lane_tmp", lambda values: None)
    monkeypatch.setattr(START, "check_mcp_entry", record)
    monkeypatch.setattr(START, "probe_versions", stop_after_preflight)
    with pytest.raises(RuntimeError, match="preflight finished"):
        START.start(values, policy)
    assert checked == [("claude-code", None), ("codex", None)]


@pytest.mark.parametrize("harness", ["claude", "codex", "opencode", "antigravity"])
@pytest.mark.parametrize("shell_style", ["native", "git-bash"] if os.name == "nt" else ["native"])
def test_reported_doctor_command_runs_in_the_native_shell_with_the_hub_down(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    harness: str,
    shell_style: str,
) -> None:
    run_id = "20261109_abcdef12"
    checkout = tmp_path / "hub owner's checkout"
    checkout.mkdir()
    git("init", "-q", cwd=checkout)
    state = checkout / ".robomate"
    run_dir = state / "runs" / run_id
    run_dir.mkdir(parents=True)
    hub = {"hub_id": "offline", "checkout": str(checkout), "url": "http://127.0.0.1:9"}
    write(state / "hub.json", json.dumps(hub))
    write(run_dir / "manifest.json", json.dumps({"run_id": run_id, "hub": hub}))
    sessions = state / "sessions"
    sessions.mkdir()
    team_log = write(sessions / "alice.jsonl", "team session\n")
    fake = write(
        tmp_path / "fake doctor harness.py",
        "import json, os, sys\n"
        "words = sys.argv[1:]\n"
        "if words == ['--version']:\n"
        "    print(os.environ.get('FAKE_OPENCODE_VERSION', '1.19.5'))\n"
        "elif words[-3:] == ['mcp', 'list', '--json']:\n"
        "    enabled = 'mcp_servers.robomate.enabled=false' not in words\n"
        "    print(json.dumps([{'name': 'robomate', 'enabled': enabled}]))\n"
        "elif words[:2] == ['debug', 'config']:\n"
        "    print(os.environ['OPENCODE_CONFIG_CONTENT'])\n"
        "else:\n"
        "    with open(os.environ['FAKE_DOCTOR_LOG'], 'w', encoding='utf-8') as log:\n"
        "        json.dump({'argv': words, 'cwd': os.getcwd()}, log)\n",
    )
    bin_dir = tmp_path / "fake bin"
    bin_dir.mkdir()
    executable = "agy" if harness == "antigravity" else harness
    if os.name == "nt":
        # The windows job exercises native PowerShell and the .cmd harness shim.
        shim = bin_dir / f"{executable}.cmd"
        shim.write_bytes(f'@"{sys.executable}" "{fake}" %*\r\n'.encode())
    else:
        shim = write(
            bin_dir / executable,
            f'#!/bin/sh\nexec {shlex.join([sys.executable, str(fake)])} "$@"\n',
        )
        shim.chmod(0o700)
    launch_log = tmp_path / "launch.json"
    env = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "FAKE_DOCTOR_LOG": str(launch_log),
        "PYTHONIOENCODING": "utf-8",
    }
    # Inheritance is the field case that previously skipped OpenCode entirely.
    values, policy = settings(
        "--bob-harness", harness, "--bob-model", "test model", "--bob-effort", "high"
    )
    if shell_style == "git-bash":
        monkeypatch.setenv("MSYSTEM", "MINGW64")
    else:
        monkeypatch.delenv("MSYSTEM", raising=False)
    run = START.Run(values, policy, tmp_path, checkout, "offline", run_id=run_id, state_dir=state)
    settings_path = START.persist_denise_settings(run, state)
    assert settings_path == run_dir / "denise" / "settings.json"
    saved_settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved_settings["settings_from"] == "bob"
    assert saved_settings["model"] == "test model"
    assert Path(saved_settings["logs_dir"]).resolve() == (tmp_path / "logs").resolve()
    monkeypatch.setattr(START, "hub_status", lambda _: None)
    START.report(run)
    output = capsys.readouterr().out
    (command,) = [
        line.split("consult Denise about this run with: ", 1)[1]
        for line in output.splitlines()
        if "consult Denise about this run with: " in line
    ]
    # Single run with saved settings needs no --run, --harness, --model or --effort flags.
    for omitted in ("--run", "--harness", "--model", "--effort", "--clean-login"):
        assert omitted not in command
    if shell_style == "git-bash":
        recovery = importlib.import_module("agent_recovery")
        shell = [recovery.bash_executable(), "-c", command]
    elif os.name == "nt":
        shell = ["pwsh", "-NoProfile", "-Command", command + "\nexit $LASTEXITCODE"]
    else:
        shell = ["bash", "-c", command]
    result = subprocess.run(
        shell, env=env, capture_output=True, encoding="utf-8", timeout=LIVENESS_S
    )
    assert result.returncode == 0, result.stdout + result.stderr
    launch = json.loads(launch_log.read_bytes())
    words = launch["argv"]
    assert Path(launch["cwd"]).resolve() == (run_dir / "denise" / "workspace").resolve()
    assert words[words.index("--model") + 1] == "test model"
    if harness == "claude":
        assert words[words.index("--effort") + 1] == "high"
        assert words[-2] == "--" and "--strict-mcp-config" in words
    elif harness == "codex":
        assert "model_reasoning_effort=high" in words
        assert "mcp_servers.robomate.enabled=false" in words
    elif harness == "opencode":
        assert "omits effort 'high'" in result.stdout and "default effort" in result.stdout
        assert "--variant" not in words and "--effort" not in command
        assert words[-2] == "--prompt"
    else:
        assert words[words.index("--effort") + 1] == "high"
        assert words[-2] == "--prompt-interactive"
    assert words[-1].startswith("Read ") and "startup.md" in words[-1]
    assert sorted(sessions.iterdir()) == [team_log]
    assert team_log.read_bytes() == b"team session\n"
    (report,) = (run_dir / "denise" / "reports").iterdir()
    assert str(report) in result.stdout


def test_denise_hint_adds_run_flag_only_when_other_runs_exist_and_prints_after_join(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = tmp_path / "state"
    run_id = "20261125_bbbbbbbb"
    (state / "runs" / run_id).mkdir(parents=True)
    write(state / "runs" / run_id / "manifest.json", json.dumps({"run_id": run_id}))
    values, policy = settings(
        "--charlie-harness",
        "claude",
        "--charlie-model",
        "claude-opus-5-5",
        "--charlie-effort",
        "medium",
        "--denise-settings-from",
        "charlie",
        "--denise-clean-login",
        "--denise-no-warning-on-shared-credentials",
    )
    run = START.Run(
        values, policy, tmp_path, tmp_path / "checkout", "test", run_id=run_id, state_dir=state
    )
    settings_path = START.persist_denise_settings(run, state)
    assert settings_path is not None and settings_path.is_file()
    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved["settings_from"] == "charlie"
    assert (saved["harness"], saved["model"], saved["effort"]) == (
        "claude-code",
        "claude-opus-5-5",
        "medium",
    )
    assert saved["clean_login"] is True
    assert saved["no_warning_on_shared_credentials"] is True

    # Single run -> no --run flag.
    START.print_denise_hint(run)
    single_out = capsys.readouterr().out
    assert "consult Denise about this run with: " in single_out
    assert "--run" not in single_out and "--harness" not in single_out

    # Another run exists -> --run <run_id> is added, still no harness/model/effort flags.
    other = "20261124_aaaaaaaa"
    (state / "runs" / other).mkdir(parents=True)
    write(state / "runs" / other / "manifest.json", json.dumps({"run_id": other}))
    START.print_denise_hint(run)
    multi_out = capsys.readouterr().out
    assert f"--run {run_id}" in multi_out or f"'--run' '{run_id}'" in multi_out
    assert "--harness" not in multi_out and "--clean-login" not in multi_out

    # Supervise prints consultation command immediately after "all agents joined".
    class FinishedProcess:
        def poll(self) -> int:
            return 0

    run.agents = {name: FinishedProcess() for name in START.AGENTS}
    joined_status = {
        "orchestrator": {"name": "alice", "session": "s1"},
        "agents": [
            {"name": "bob", "activity": {"instance": "i-bob"}},
            {"name": "charlie", "activity": {"instance": "i-charlie"}},
        ],
    }
    monkeypatch.setattr(START, "hub_status", lambda _, **kw: joined_status)
    monkeypatch.setattr(START, "wait_for_done", lambda _: None)
    assert START.supervise(run) == 0
    lines = capsys.readouterr().out.splitlines()
    joined_line = next(i for i, text in enumerate(lines) if "all agents joined" in text)
    consult_line = next(
        i for i, text in enumerate(lines) if "consult Denise about this run with: " in text
    )
    assert consult_line == joined_line + 1


def test_missing_mcp_entry_refuses_before_clone(smoke: dict[str, Any]) -> None:
    root = smoke["root"]
    (Path(smoke["env"]["CODEX_HOME"]) / "config.toml").write_text("", encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/start-run.py"),
            "--config",
            str(smoke["config"]),
            "--issue",
            "7",
        ],
        cwd=root,
        env=smoke["env"],
        capture_output=True,
        text=True,
        timeout=LIVENESS_S,
    )
    assert result.returncode == 1
    assert "codex" in result.stderr and "[mcp_servers.robomate]" in result.stderr
    assert "user-level" in result.stderr
    assert not (root / "runs").exists()
    assert not (root / "xdg-state").exists()


@pytest.mark.parametrize(
    ("harness", "relative", "contents"),
    [
        ("claude-code", ".claude.json", '{"mcpServers":{"robomate":{}}}'),
        ("opencode", ".config/opencode/opencode.jsonc", '{// comment\n"mcp":{"robomate":{},},}'),
        ("antigravity", ".gemini/config/mcp_config.json", '{"mcpServers":{"robomate":{}}}'),
        ("codex", ".codex/config.toml", "[mcp_servers.robomate]\ncommand = 'uv'\n"),
    ],
)
def test_user_level_mcp_presence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str, relative: str, contents: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")
    START.check_mcp_entry(harness)
    path.unlink()
    with pytest.raises(ValueError, match="user-level"):
        START.check_mcp_entry(harness)


def test_uncheckable_harness_warns(capsys: pytest.CaptureFixture[str]) -> None:
    START.check_mcp_entry("cline")
    assert "warning" in capsys.readouterr().err


def test_devin_mcp_entry_is_checked_like_the_other_harnesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Devin loads the user entry robomate installs, so its absence refuses (#663)."""

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("APPDATA", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    with pytest.raises(ValueError, match="robomate install devin"):
        START.check_mcp_entry("devin", mode="cli")
    config = tmp_path / ".config" / "devin" / "mcp_config.json"
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps({"mcpServers": {"robomate": {"command": sys.executable, "args": []}}}),
        encoding="utf-8",
    )
    START.check_mcp_entry("devin", mode="cli")
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "suffix", ["", os.pathsep, os.pathsep + "relative"], ids=["absolute", "trailing", "relative"]
)
def test_portable_mcp_preflight_checks_the_harness_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], suffix: str
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[mcp_servers.robomate]\ncommand = "robomate"\n', encoding="utf-8"
    )
    venv = tmp_path / "launcher venv"
    venv_bin = venv / ("Scripts" if os.name == "nt" else "bin")
    operator_bin = tmp_path / "operator bin"
    venv_bin.mkdir(parents=True)
    operator_bin.mkdir()
    name = "robomate.exe" if os.name == "nt" else "robomate"
    injected = venv_bin / name
    injected.touch()
    injected.chmod(0o700)
    # A launcher-cwd executable is irrelevant to a harness running elsewhere.
    local = Path.cwd() / name
    local.touch()
    local.chmod(0o700)
    monkeypatch.setenv("VIRTUAL_ENV", str(venv))
    monkeypatch.setenv("UV_RUN_RECURSION_DEPTH", "2")
    monkeypatch.setenv(
        "PATH", os.pathsep.join(map(str, (venv_bin, venv_bin, operator_bin))) + suffix
    )

    START.check_mcp_entry("codex")
    warning = capsys.readouterr().err
    assert "cannot tell" in warning
    expected = "missing from absolute entries on" if suffix else "missing from"
    assert f"{expected} the harness PATH" in warning
    if suffix:
        assert "relative entries resolve in the worktree" in warning
    assert "put the intended robomate tool installation first" in warning

    bridge = operator_bin / name
    bridge.touch()
    bridge.chmod(0o700)
    START.check_mcp_entry("codex")
    assert f"{expected} the harness PATH" not in capsys.readouterr().err


def test_headless_long_hold_entry_must_advertise_its_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#771: a headless long-hold launch fails fast instead of falling back to 100 s."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    path = tmp_path / ".claude.json"
    config = {"mcpServers": {"robomate": {"type": "stdio", "timeout": 1900000, "env": {}}}}

    def write(budget: str | None) -> None:
        config["mcpServers"]["robomate"]["env"] = (
            {} if budget is None else {"HUB_MCP_TIMEOUT_S": budget}
        )
        path.write_text(json.dumps(config), encoding="utf-8")

    write(None)
    with pytest.raises(ValueError, match="HUB_MCP_TIMEOUT_S"):
        START.check_mcp_entry("claude-code", mode="print")
    write("900")
    with pytest.raises(ValueError, match="at least 1795"):
        START.check_mcp_entry("claude-code", mode="print")
    write("1900")
    START.check_mcp_entry("claude-code", mode="print")
    config["mcpServers"]["robomate"]["timeout"] = 1800000
    write("1900")
    with pytest.raises(ValueError, match="exceeds timeout"):
        START.check_mcp_entry("claude-code", mode="print")
    config["mcpServers"]["robomate"]["timeout"] = 1700000
    write("1700")
    with pytest.raises(ValueError, match="timeout must allow at least 1795"):
        START.check_mcp_entry("claude-code", mode="print")
    # An interactive launch keeps the 100 s hold and needs no long-hold budget.
    write(None)
    START.check_mcp_entry("claude-code", mode="interactive")
    # A presence-only caller keeps the registration-only check.
    START.check_mcp_entry("claude-code")


def test_headless_codex_entry_must_advertise_its_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    config = tmp_path / "config.toml"
    config.write_text("[mcp_servers.robomate]\ncommand = 'uv'\n", encoding="utf-8")
    # Interactive Codex keeps its long profile but is not refused by preflight.
    START.check_mcp_entry("codex", mode="interactive")
    with pytest.raises(ValueError, match="at least 1815"):
        START.check_mcp_entry("codex", mode="headless")
    config.write_text(
        "[mcp_servers.robomate]\ncommand = 'uv'\ntool_timeout_sec = 1900\n"
        '[mcp_servers.robomate.env]\nHUB_MCP_TIMEOUT_S = "1900"\n',
        encoding="utf-8",
    )
    START.check_mcp_entry("codex", mode="headless")


def test_non_numeric_and_malformed_budgets_do_not_satisfy_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#771 r1-5: a nan or an unusable sibling layout is not a usable budget."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    path = tmp_path / ".config" / "opencode" / "opencode.json"
    path.parent.mkdir(parents=True)
    config: dict[str, Any] = {
        "mcp": {
            "servers": "not an object",
            "robomate": {"timeout": 1900000, "environment": {"HUB_MCP_TIMEOUT_S": "nan"}},
        }
    }
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="HUB_MCP_TIMEOUT_S"):
        START.check_mcp_entry("opencode", mode="headless")
    config["mcp"]["robomate"]["environment"]["HUB_MCP_TIMEOUT_S"] = "1900"
    path.write_text(json.dumps(config), encoding="utf-8")
    START.check_mcp_entry("opencode", mode="headless")


def test_codex_nested_settings_alone_are_not_a_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[mcp_servers.robomate.tools.join]\napproval_mode = "approve"\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="mcp_servers.robomate"):
        START.check_mcp_entry("codex")


def test_claude_config_dir_overrides_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    custom = tmp_path / "claude"
    custom.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom))
    (custom / ".claude.json").write_text('{"mcpServers":{"robomate":{}}}', encoding="utf-8")
    START.check_mcp_entry("claude-code")
    (custom / ".claude.json").unlink()
    (home / ".claude.json").write_text('{"mcpServers":{"robomate":{}}}', encoding="utf-8")
    with pytest.raises(ValueError, match="claude"):
        START.check_mcp_entry("claude-code")


def test_opencode_checks_both_configs_and_warns_on_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    directory = tmp_path / "opencode"
    directory.mkdir()
    (directory / "opencode.json").write_text("{", encoding="utf-8")
    other = directory / "opencode.jsonc"
    other.write_text('{"mcp":{"robomate":{}}}', encoding="utf-8")
    from robomate import mcp_config_files

    parsed: list[str] = []
    parse = mcp_config_files.jsonc_object

    def recording_parse(text: str) -> object:
        parsed.append(text)
        return parse(text)

    monkeypatch.setattr(mcp_config_files, "jsonc_object", recording_parse)
    START.check_mcp_entry("opencode")
    assert len(parsed) == 2
    assert "warning" in capsys.readouterr().err
    (directory / "opencode.json").unlink()
    other.write_text('{"mcp":{"robomate":false}}', encoding="utf-8")
    with pytest.raises(ValueError, match="mcp.robomate"):
        START.check_mcp_entry("opencode")


def test_run_finished_covers_done_and_released_runs() -> None:
    """#491 item 4 (a): a done run or a fully released live run ends the wait."""

    released = [{"name": name, "status": "released"} for name in START.AGENTS]
    idle = [{"name": name, "status": "idle"} for name in START.AGENTS]
    assert START.run_finished({"workflow": {"status": "done"}, "agents": idle})
    assert START.run_finished({"workflow": {"status": "active"}, "agents": released})
    assert not START.run_finished({"workflow": {"status": "active"}, "agents": idle})
    # A queued run has not touched the agents: their rows can be stale releases.
    assert not START.run_finished({"workflow": {"status": "queued"}, "agents": released})
    assert not START.run_finished({"workflow": {"status": "active"}, "agents": []})
    assert not START.run_finished(None)


@pytest.mark.parametrize(
    ("on_done", "at_start", "at_stop", "warned"),
    [
        # on_done: standby keeps the worker rows joined after done (#734).
        ("standby", ("lost", "lost"), ("idle", "busy"), True),
        # The done transition releases every worker under on_done: release.
        ("standby", ("idle", "busy"), ("released", "released"), False),
        ("release", ("idle", "busy"), ("released", "released"), False),
        # A lost row no longer depends on the hub, so the stop strands nothing.
        ("standby", ("idle", "busy"), ("lost", "lost"), False),
    ],
)
def test_no_auto_start_standby_warning_before_stopping_hub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    on_done: str,
    at_start: tuple[str, str],
    at_stop: tuple[str, str],
    warned: bool,
) -> None:
    """#734: the warning reads the final status, just before it stops the hub.

    The status read just after submit differs from the one at stop, so a warning
    built from stale startup state fails: the joined-worker case would stay
    silent and the released/lost cases would warn.
    """

    run_dir = tmp_path / "scripted run"
    run_id = "20261206_12345678"
    values, policy = settings(
        "--repository", "unused", "--run-dir", str(run_dir),
        "--hub-name", "scripted", "--account", "test", "--issue", "734",
        "--no-auto-start", "--policy", f"on_done={on_done}",
    )  # fmt: skip

    def status(workers: tuple[str, str], workflow_status: str) -> dict[str, Any]:
        return {
            "workflow": {
                "id": 1,
                "run_id": run_id,
                "status": workflow_status,
                "headline": "Scripted work",
            },
            "agents": [
                {"name": "alice", "standing_role": "orchestrator", "status": "idle"},
                {"name": "bob", "standing_role": "implementer", "status": workers[0]},
                {"name": "charlie", "standing_role": "reviewer", "status": workers[1]},
            ],
        }

    reads = iter([status(at_start, "active"), status(at_stop, "done")])
    monkeypatch.setattr(START, "hub_status", lambda _: next(reads, status(at_stop, "done")))
    monkeypatch.setattr(START, "check_mcp_entry", lambda *a, **k: None)
    monkeypatch.setattr(START, "check_lane_tmp", lambda _: None)
    monkeypatch.setattr(
        START,
        "probe_versions",
        lambda _: {"claude-code": "2.1.999", "codex": "0.999.0"},
    )
    monkeypatch.setattr(
        START, "ensure_checkout", lambda _, path: path.mkdir(parents=True, exist_ok=True)
    )
    monkeypatch.setattr(START, "persist_denise_settings", lambda _: None)
    monkeypatch.setattr(START, "check_sandbox_overrides", lambda _: None)
    monkeypatch.setattr(START, "print_denise_hint", lambda *a, **k: None)
    monkeypatch.setattr(START, "stop_agents", lambda _: None)

    class Hub:
        returncode = 0

        def poll(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def start_hub(run: Any) -> dict[str, Any]:
        run.hub = Hub()
        return {}

    monkeypatch.setattr(START, "start_hub", start_hub)
    monkeypatch.setattr(START, "submit", lambda run, _: setattr(run, "run_id", run_id))

    downs: list[str] = []

    def robomate(checkout: Path, *words: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if words[:1] == ("down",):
            downs.append("down")
        return subprocess.CompletedProcess([str(checkout), *words], 0, "worktree\n", "")

    monkeypatch.setattr(START, "robomate", robomate)

    assert START.start(values, policy) == 0
    printed = capsys.readouterr().out
    assert downs == ["down"], printed
    assert ("still joined" in printed) is warned, printed
    if warned:
        # The warning precedes the stop it describes.
        assert printed.index("still joined") < printed.index("hub scripted stopped")


@pytest.mark.parametrize(
    ("mode", "status", "launcher_exit", "review_exit", "skip", "expected"),
    [
        ("off", "done", 0, 0, None, 0),
        ("auto", "done", 0, 0, None, 0),
        ("auto", "done", 0, 1, None, 0),
        ("auto", "done", 0, 2, None, 0),
        ("auto", "abandoned", 7, 124, None, 7),
        ("auto", "done", 0, 0, "interrupt", 130),
        ("auto", "done", 0, 0, "interrupt after restart", 130),
        ("auto", "done", 0, 0, "reused the hub", 0),
        ("auto", "active", 0, 0, "another workflow", 1),
        ("auto", "escalated", 0, 0, "workflow is escalated", 1),
        ("interactive", "done", 0, 0, None, 0),
        ("interactive", "done", 0, 1, None, 0),
        ("interactive", "abandoned", 7, 124, None, 7),
        ("interactive", "done", 0, 0, "interrupt", 130),
        ("interactive", "done", 0, 0, "reused the hub", 0),
        ("interactive", "active", 0, 0, "another workflow", 1),
        ("interactive", "escalated", 0, 0, "workflow is escalated", 1),
    ],
)
def test_post_run_follows_shutdown_and_preserves_run_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    mode: str,
    status: str,
    launcher_exit: int,
    review_exit: int,
    skip: str | None,
    expected: int,
) -> None:
    # Run the real start-run lifecycle with a stub hub and launchers. The fake
    # reviewer runs as a child so its received arguments and environment are observable.
    run_dir = tmp_path / "scripted run"
    checkout = run_dir / "scripted"
    run_id = "20261202_12345678"
    review = write(
        tmp_path / "agent-launcher.py",
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "marker = Path('shutdown')\n"
        "review = sys.argv[1] != 'ask'\n"
        "record = {'argv': sys.argv[1:], 'cwd': str(Path.cwd()), 'pwd': os.environ['PWD'], "
        "'selection': os.environ.get('ROBOMATE_HUB_URL'), 'shutdown': marker.read_text()}\n"
        "name = 'review.json' if review else 'followup.json'\n"
        "Path(name).write_text(json.dumps(record), encoding='utf-8')\n"
        "if not review:\n"
        "    print('Follow-up opened')\n"
        "    sys.exit(int(os.environ.get('TEST_FOLLOWUP_EXIT', '0')))\n"
        "code = int(os.environ['TEST_REVIEW_EXIT'])\n"
        "if code == 2:\n"
        "    print('launcher holds its lock', file=sys.stderr)\n"
        "else:\n"
        "    print('Report: review/report.md')\n"
        "if code == 0:\n"
        "    print('WARNING: post-run review had 2 permission denials.')\n"
        "sys.exit(code)\n",
    )
    config = write(
        tmp_path / "run.toml",
        f"post_run_mode = {json.dumps(mode)}\n"
        'post_run_agent = "fresh"\npost_run_harness = "opencode"\n'
        "post_run_allow_unsandboxed = true\n"
        'post_run_model = "test-model"\npost_run_effort = "high"\n'
        'post_run_prompt_file = "prompt with spaces.md"\npost_run_lessons_issue = "#3"\n'
        'post_run_nits_issue = "#4"\npost_run_live_validation_issue = "#805"\n'
        "post_run_timeout_s = 42.5\npost_run_launcher_wait_s = 1.999999\n",
    )
    values, policy = settings(
        "--config", str(config), "--repository", "unused", "--run-dir", str(run_dir),
        "--hub-name", "scripted", "--account", "test", "--issue", "807",
    )  # fmt: skip
    monkeypatch.setenv("ROBOMATE_HUB_URL", "https://example.invalid")
    monkeypatch.setenv("TEST_REVIEW_EXIT", str(review_exit))
    monkeypatch.setattr(START, "SCRIPTS", review.parent)
    monkeypatch.setattr(START, "check_mcp_entry", lambda *a, **k: None)
    monkeypatch.setattr(START, "check_lane_tmp", lambda _: None)
    monkeypatch.setattr(START, "probe_versions", lambda _: {})
    monkeypatch.setattr(START, "ensure_checkout", lambda _, path: path.mkdir())
    monkeypatch.setattr(START, "robomate", lambda *a: subprocess.CompletedProcess(a, 0, "stub"))
    monkeypatch.setattr(START, "submit", lambda run, _: setattr(run, "run_id", run_id))
    monkeypatch.setattr(START, "persist_denise_settings", lambda _: None)
    monkeypatch.setattr(START, "check_sandbox_overrides", lambda _: None)
    monkeypatch.setattr(START, "start_agents", lambda _: None)
    monkeypatch.setattr(START, "print_denise_hint", lambda *a, **k: None)

    def start_hub(run: Any) -> dict[str, Any]:
        if skip != "reused the hub":
            run.hub = object()
        return {}

    def supervise(run: Any) -> int:
        if skip in ("interrupt", "interrupt after restart"):
            run.followed_restart = skip == "interrupt after restart"
            raise KeyboardInterrupt
        return launcher_exit

    def stop_hub(run: Any) -> None:
        marker = run.checkout / "shutdown"
        assert marker.read_text(encoding="utf-8") == "agents stopped"
        if not run.followed_restart:
            marker.write_text("hub stopped", encoding="utf-8")

    monkeypatch.setattr(START, "start_hub", start_hub)
    monkeypatch.setattr(START, "supervise", supervise)
    monkeypatch.setattr(
        START, "stop_agents", lambda _: write(checkout / "shutdown", "agents stopped")
    )
    monkeypatch.setattr(START, "stop_hub", stop_hub)
    workflow = {"run_id": "next" if status == "active" else run_id, "status": status}
    monkeypatch.setattr(START, "hub_status", lambda _: {"workflow": workflow})

    assert START.start(values, policy) == expected
    out, err = capfd.readouterr()
    marker = checkout / "review.json"
    if mode == "off" or skip in ("interrupt", "interrupt after restart"):
        assert not marker.exists()
        assert "post-run" not in out
        if skip == "interrupt after restart":
            assert "leaving the restarted hub running" in out
            assert "stopping the agents and the hub" not in out
        return
    if skip:
        assert not marker.exists()
        assert skip in out
        assert "post-run will wait" not in out
    else:
        record = json.loads(marker.read_text(encoding="utf-8"))
        assert record == {
            "argv": [
                "post-run", "--hub", str(checkout), "--run", run_id, "--allow-unsandboxed",
                "--agent=fresh", "--harness=opencode", "--model=test-model", "--effort=high",
                f"--prompt-file={tmp_path / 'prompt with spaces.md'}", "--lessons-issue=#3",
                "--nits-issue=#4", "--live-validation-issue=#805", "--timeout-s=42.5",
                "--launcher-wait-s=1.999999",
            ],
            "cwd": str(checkout),
            "pwd": str(checkout),
            "selection": None,
            "shutdown": "hub stopped",
        }  # fmt: skip
        assert "post-run will wait up to 1.999999 s for the agent launchers to exit" in out
        if review_exit == 2:
            assert "launcher holds its lock" in err
        else:
            assert "Report: review/report.md" in out
        if review_exit == 0:
            assert "WARNING: post-run review had 2 permission denials." in out
        if review_exit:
            assert f"post-run exited with {review_exit}" in out
    followup = checkout / "followup.json"
    if mode == "interactive" and not skip and review_exit == 0:
        opened = json.loads(followup.read_text(encoding="utf-8"))
        assert opened == {
            "argv": ["ask", "post-run", "--hub", str(checkout), "--run", run_id],
            "cwd": str(checkout),
            "pwd": str(checkout),
            "selection": None,
            "shutdown": "hub stopped",
        }
        assert "opening the post-run review follow-up" in out
        assert "Follow-up opened" in out
        primary_suffix = ".ps1" if os.name == "nt" else ".sh"
        followup_script = run_dir / "launch" / f"follow-up{primary_suffix}"
        assert followup_script.is_file()
        content = followup_script.read_text(encoding="utf-8-sig")
        assert "'ask'" in content and "'post-run'" in content and f"'{checkout}'" in content
        assert f"'{run_id}'" in content
    else:
        assert not followup.exists()
    if skip or review_exit:
        assert "retry post-run with " in out
        primary_suffix = ".ps1" if os.name == "nt" else ".sh"
        post_script = run_dir / "launch" / f"post-run{primary_suffix}"
        assert post_script.is_file()
        printed_script = post_script.with_suffix(".cmd") if os.name == "nt" else post_script
        assert "retry post-run with " in out and str(printed_script) in out
        content = post_script.read_text(encoding="utf-8-sig")
        assert "'--timeout-s=42.5'" in content
        assert "'--launcher-wait-s=1.999999'" in content
        assert "'--allow-unsandboxed'" in content
        assert f"'{checkout}'" in content
        assert run_id in content
    else:
        assert "retry post-run" not in out


def test_post_run_launcher_wait_zero_is_passed_without_a_wait_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_dir = tmp_path / "scripted run"
    checkout = run_dir / "scripted"
    run_id = "20261202_12345678"
    values, policy = settings(
        "--post-run-mode", "auto", "--post-run-launcher-wait-s", "0",
        "--repository", "unused", "--run-dir", str(run_dir),
        "--hub-name", "scripted", "--account", "test", "--issue", "1024",
    )  # fmt: skip
    run = START.Run(values, policy, run_dir, checkout, "scripted")
    run.run_id = run_id
    run.hub = object()
    run.status = {"workflow": {"run_id": run_id, "status": "done"}}
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(START.subprocess, "run", fake_run)
    START.review_after_shutdown(run)

    assert len(calls) == 1
    assert calls[0][-1] == "--launcher-wait-s=0.0"
    out = capsys.readouterr().out
    assert "starting post-run review" in out
    assert "post-run will wait" not in out


def test_interactive_post_run_ctrl_c_at_the_follow_up_prints_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#913: Ctrl-C at the interactive prompt keeps the report and names the reopen command."""

    run_dir = tmp_path / "scripted run"
    checkout = run_dir / "scripted"
    checkout.mkdir(parents=True)
    run_id = "20261202_12345678"
    values, policy = settings(
        "--post-run-mode", "interactive", "--post-run-agent", "fresh",
        "--post-run-harness", "codex", "--repository", "unused",
        "--run-dir", str(run_dir), "--hub-name", "scripted", "--account", "test",
        "--issue", "913",
    )  # fmt: skip
    run = START.Run(values, policy, run_dir, checkout, "scripted")
    run.run_id = run_id
    run.hub = object()
    run.status = {"workflow": {"run_id": run_id, "status": "done"}}
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if argv[2] == "post-run":
            return subprocess.CompletedProcess(argv, 0)
        raise KeyboardInterrupt

    monkeypatch.setattr(START.subprocess, "run", fake_run)
    START.review_after_shutdown(run)

    assert len(calls) == 2
    assert calls[0][2] == "post-run"
    assert calls[1][:3] == [sys.executable, str(START.SCRIPTS / "agent-launcher.py"), "ask"]
    assert calls[1][3:] == ["post-run", "--hub", str(checkout), "--run", run_id]
    out = capsys.readouterr().out
    assert "follow-up interrupted" in out
    assert "reopen the follow-up with " in out
    primary_suffix = ".ps1" if os.name == "nt" else ".sh"
    followup_script = run_dir / "launch" / f"follow-up{primary_suffix}"
    assert followup_script.is_file()
    printed_script = followup_script.with_suffix(".cmd") if os.name == "nt" else followup_script
    assert "reopen the follow-up with " in out and str(printed_script) in out
    content = followup_script.read_text(encoding="utf-8-sig")
    assert "'ask'" in content and "'post-run'" in content
    assert f"'{checkout}'" in content and f"'{run_id}'" in content


def test_wait_for_done_ends_when_a_reused_hub_stays_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """r1-2 on #491: a reused hub stopped externally must not hang the wait."""

    values, _ = settings()
    run = START.Run(values, {}, tmp_path, tmp_path / "checkout", "test")
    reads: list[int] = []

    def status(_: Path) -> None:
        reads.append(1)
        # Keep a regression from looping forever with the sleep patched out.
        assert len(reads) <= START.UNREADABLE_LIMIT, "wait_for_done kept reading"
        return None

    monkeypatch.setattr(START, "hub_status", status)
    monkeypatch.setattr(START.time, "sleep", lambda _: None)
    START.wait_for_done(run)
    assert len(reads) == START.UNREADABLE_LIMIT
    assert "did not answer" in capsys.readouterr().out


def test_wait_for_done_keeps_its_last_status_for_the_stop_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """r1-1 on #734: an interrupted wait leaves stop_hub the newest row status."""

    values, _ = settings()
    run = START.Run(values, {}, tmp_path, tmp_path / "checkout", "test")
    status = {
        "workflow": {"status": "active"},
        "agents": [{"name": "bob", "standing_role": "implementer", "status": "busy"}],
    }
    reads: list[int] = []

    def read(_: Path) -> dict[str, Any]:
        reads.append(1)
        if len(reads) > 1:
            raise KeyboardInterrupt
        return status

    monkeypatch.setattr(START, "hub_status", read)
    monkeypatch.setattr(START.time, "sleep", lambda _: None)
    with pytest.raises(KeyboardInterrupt):
        START.wait_for_done(run)
    assert run.status == status


def test_supervise_keeps_the_join_status_for_the_stop_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """r2-1 on #734: the join loop stores its last read for an interrupted stop."""

    values, _ = settings()
    run = START.Run(values, {}, tmp_path, tmp_path / "checkout", "test")

    class FinishedProcess:
        def poll(self) -> int:
            return 0

    run.agents = {name: FinishedProcess() for name in START.AGENTS}
    joined = {
        "orchestrator": {"name": "alice", "session": "s1"},
        "agents": [
            {"name": "bob", "activity": {"instance": "i-bob"}},
            {"name": "charlie", "activity": {"instance": "i-charlie"}},
        ],
    }
    monkeypatch.setattr(START, "hub_status", lambda _, **kw: joined)
    monkeypatch.setattr(START, "print_denise_hint", lambda *a, **k: None)
    monkeypatch.setattr(START, "wait_for_done", lambda _: None)
    assert START.supervise(run) == 0
    assert run.status == joined


def test_supervise_stops_remaining_launchers_when_start_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    values, _ = settings()
    run = START.Run(values, {}, tmp_path, tmp_path / "checkout", "test")

    class Process:
        def __init__(self, code: int | None) -> None:
            self.code = code
            self.stopped = False
            self.calls = 0

        def poll(self) -> int | None:
            self.calls += 1
            assert self.calls <= 1, "startup did not stop promptly"
            return self.code

    run.agents = {name: Process(1 if name == "bob" else None) for name in START.AGENTS}
    monkeypatch.setattr(START, "hub_status", lambda _, **kw: {"agents": [], "orchestrator": None})
    monkeypatch.setattr(
        START, "stop_agents", lambda _: setattr(run.agents["alice"], "stopped", True)
    )
    assert START.supervise(run) == 1
    assert run.agents["alice"].stopped
    output = capsys.readouterr().out
    assert "bob" in output and "bob.log" in output and "exited with 1" in output


def test_supervise_reports_agents_missing_at_join_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    values, _ = settings("--join-window-s", "1")
    run = START.Run(values, {}, tmp_path, tmp_path / "checkout", "test")

    class Process:
        calls = 0

        def poll(self) -> None:
            self.calls += 1
            assert self.calls <= 1, "startup incorrectly reached normal supervision"
            return None

    run.agents = {name: Process() for name in START.AGENTS}
    monkeypatch.setattr(START, "hub_status", lambda _, **kw: {"agents": [], "orchestrator": None})
    monkeypatch.setattr(START, "stop_agents", lambda _: None)
    times = iter([0.0, 0.0, 1.0])
    monkeypatch.setattr(START.time, "monotonic", lambda: next(times))
    assert START.supervise(run) == 1
    output = capsys.readouterr().out
    for agent in START.AGENTS:
        assert agent in output and f"{agent}.log" in output
    assert "did not join" in output


def test_start_stops_hub_when_harness_exits_without_joining(smoke: dict[str, Any]) -> None:
    root: Path = smoke["root"]
    shim = root / "bin" / ("codex.cmd" if os.name == "nt" else "codex")
    if os.name == "nt":
        shim.write_text(
            '@if "%1"=="--version" (echo codex 0.999.0 & exit /b 0)\r\n@exit /b 1\r\n',
            encoding="utf-8",
        )
    else:
        shim.write_text(
            '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "codex 0.999.0"; exit 0; fi\nexit 1\n',
            encoding="utf-8",
        )
    done = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/start-run.py"),
            "--config",
            str(smoke["config"]),
            "--issue",
            "7",
            "--join-window-s",
            str(LIVENESS_S),
        ],
        cwd=root,
        env=smoke["env"],
        capture_output=True,
        text=True,
        timeout=5 * LIVENESS_S,
    )
    assert done.returncode != 0
    assert "charlie" in done.stdout and "charlie.log" in done.stdout
    assert "hub scripted stopped" in done.stdout
    status = subprocess.run(
        [sys.executable, "-m", "robomate", "status", "--json"],
        cwd=root / "runs" / "scripted" / "scripted",
        env=smoke["env"],
        capture_output=True,
        text=True,
        timeout=2 * LIVENESS_S,
    )
    assert status.returncode == 1 and json.loads(status.stdout)["running"] is False


def test_supervise_does_not_count_agent_rows_from_previous_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    values, _ = settings("--join-window-s", "1")
    run = START.Run(values, {}, tmp_path, tmp_path / "checkout", "test")

    class Process:
        calls = 0

        def poll(self) -> None:
            self.calls += 1
            assert self.calls <= 1, "startup incorrectly reached normal supervision"
            return None

    run.agents = {name: Process() for name in START.AGENTS}
    old = [{"name": name, "activity": {"instance": f"old-{name}"}} for name in START.AGENTS]
    run.status = {"agents": old}
    monkeypatch.setattr(START, "hub_status", lambda _, **kw: {"agents": old})
    monkeypatch.setattr(START, "stop_agents", lambda _: None)
    times = iter([0.0, 0.0, 1.0])
    monkeypatch.setattr(START.time, "monotonic", lambda: next(times))
    assert START.supervise(run) == 1
    assert "did not join" in capsys.readouterr().out


def test_supervise_does_not_count_orchestrator_from_previous_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    values, _ = settings("--join-window-s", "1")
    run = START.Run(values, {}, tmp_path, tmp_path / "checkout", "test")

    class Process:
        calls = 0

        def poll(self) -> None:
            self.calls += 1
            assert self.calls <= 1, "startup incorrectly reached normal supervision"
            return None

    run.agents = {name: Process() for name in START.AGENTS}
    old_orchestrator = {"name": "alice", "session": "old-session"}
    run.status = {"orchestrator": old_orchestrator, "agents": []}
    rows = [{"name": name, "activity": {"instance": f"new-{name}"}} for name in ("bob", "charlie")]
    monkeypatch.setattr(
        START, "hub_status", lambda _, **kw: {"agents": rows, "orchestrator": old_orchestrator}
    )
    monkeypatch.setattr(START, "stop_agents", lambda _: None)
    times = iter([0.0, 0.0, 1.0])
    monkeypatch.setattr(START.time, "monotonic", lambda: next(times))
    assert START.supervise(run) == 1
    output = capsys.readouterr().out
    assert "alice did not join" in output and "alice.log" in output
    assert "all agents joined" not in output


def test_opencode_v2_mcp_preflight_and_version_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import run_common  # type: ignore[import-not-found]

    assert run_common.parse_harness_version("opencode", "opencode v2.4.1") == "2.4.1"
    assert run_common.parse_harness_version("opencode", "1.19.5") == "1.19.5"

    cfg_dir = tmp_path / "opencode"
    cfg_dir.mkdir()
    (cfg_dir / "opencode.jsonc").write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "robomate": {
                            "type": "local",
                            "command": ["robomate", "mcp", "--harness", "opencode"],
                            "disabled": False,
                            "codemode": False,
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    START.check_mcp_entry("opencode")


def test_allow_unsandboxed_config_cli_validation_and_hints(tmp_path: Path) -> None:
    """#554: per-agent allow_unsandboxed config, CLI, validation, launch_words, resume_hint."""

    # Default is empty and never silently applies to any agent.
    default_values, _ = settings()
    assert default_values["allow_unsandboxed"] == []

    # Config file round-trip and CLI override (repeatable, normalized, deduplicated).
    cfg = write(tmp_path / "run.toml", 'allow_unsandboxed = ["charlie"]\n')
    from_file, _ = settings("--config", str(cfg))
    assert from_file["allow_unsandboxed"] == ["charlie"]
    from_cli, _ = settings(
        "--config",
        str(cfg),
        "--allow-unsandboxed",
        "Bob",
        "--allow-unsandboxed",
        "charlie",
        "--allow-unsandboxed",
        "bob",
    )
    assert from_cli["allow_unsandboxed"] == ["bob", "charlie"]

    saved = tmp_path / "merged.toml"
    assert (
        START.main(
            [
                "--config",
                str(cfg),
                "--allow-unsandboxed",
                "charlie",
                "--generate-config",
                str(saved),
            ]
        )
        == 0
    )
    reloaded, _ = START.load_config(saved)
    assert reloaded["allow_unsandboxed"] == ["charlie"]

    # Invalid types and non-agent / wildcard names are refused.
    bad_str = write(tmp_path / "bad_str.toml", 'allow_unsandboxed = "charlie"\n')
    with pytest.raises(ValueError, match="list of agent names"):
        settings("--config", str(bad_str))
    bad_int = write(tmp_path / "bad_int.toml", "allow_unsandboxed = [1]\n")
    with pytest.raises(ValueError, match="list of agent names"):
        settings("--config", str(bad_int))
    for bogus in ("all", "*", "dave", ""):
        with pytest.raises(ValueError, match="invalid allow_unsandboxed agent"):
            settings("--allow-unsandboxed", bogus)

    # launch_words and resume_hint carry --allow-unsandboxed ONLY for the named agent(s).
    values, policy = settings("--run-dir", str(tmp_path / "run"), "--allow-unsandboxed", "charlie")
    run_dir = Path(values["run_dir"])
    run = START.Run(values, policy, run_dir, run_dir / "run", "run")
    run.versions = {"claude-code": "2.1.999", "codex": "0.999.0"}
    for agent in START.AGENTS:
        headless = START.launch_words(run, agent, interactive=False)
        interactive = START.launch_words(run, agent, interactive=True)
        hint = START.resume_hint(run, agent)
        ask = START.launcher_hint(run, agent, "ask")
        expected = agent == "charlie"
        assert ("--allow-unsandboxed" in headless) is expected
        assert ("--allow-unsandboxed" in interactive) is expected
        assert interactive[-1] == "--interactive"
        assert ("--allow-unsandboxed" in hint) is expected
        assert "--allow-unsandboxed" not in ask


def test_the_run_log_appends_whole_lines_alongside_start_runs_writer(
    tmp_path: Path,
) -> None:
    """#791: start-run's redirected launcher and a hand resume share one log safely.

    The child writes through the real ``log_append`` stream wrapper that
    ``start-run.py`` arms with ``ROBOMATE_RUN_LOG_FILE``; the parent appends
    through the real ``LockedLog`` the hand resume's ``RunLog`` uses. Long
    lines cross TextIOWrapper's buffer boundary.
    """

    values, policy = settings("--run-dir", str(tmp_path / "run"))
    run_dir = Path(values["run_dir"])
    run = START.Run(values, policy, run_dir, run_dir / "run", "run")
    path = run_dir / "logs" / "bob.log"
    path.parent.mkdir(parents=True)
    stream = run.log_file("bob")
    script = tmp_path / "start-run-writer.py"
    script.write_text(
        "import log_append\n"
        "log_append.install_stdout_locking()\n"
        "for index in range(200):\n"
        "    print('start %04d ' % index + 'x' * (20000 if index % 20 == 0 else 80))\n",
        encoding="utf-8",
    )
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            (str(ROOT / "internal"), os.environ.get("PYTHONPATH", ""))
        ).rstrip(os.pathsep),
        APPEND.RUN_LOG_ENV: str(path),
    }
    child = subprocess.Popen(
        [sys.executable, str(script)],
        env=environment,
        stdout=stream,
        stderr=subprocess.STDOUT,
    )
    log = APPEND.LockedLog(path)
    try:
        for index in range(200):
            log.append_line(f"resume {index:04d} " + "x" * (20000 if index % 20 == 1 else 80))
    finally:
        log.close()
        stream.close()
        assert child.wait() == 0

    lines = path.read_text(encoding="utf-8").splitlines()
    damaged = [
        line
        for line in lines
        if not (line.startswith(("start ", "resume ")) and set(line.rsplit(" ", 1)[-1]) == {"x"})
    ]
    if len(lines) != 400 or damaged:
        detail = (
            f"first damaged line ({len(damaged[0])} bytes): {damaged[0][:120]!r}"
            if damaged
            else "no damaged lines"
        )
        raise AssertionError(f"{len(lines)} lines (expected 400); {detail}")


def test_resume_hint_falls_back_to_log_file_only_when_no_log_dir_is_recorded(
    tmp_path: Path,
) -> None:
    """#791: the run's recorded log directory is preferred; --log-file is the fallback."""

    values, policy = settings("--run-dir", str(tmp_path / "run"))
    run_dir = Path(values["run_dir"])
    run = START.Run(values, policy, run_dir, run_dir / "run", "run", run_id="r-1")

    hint = START.resume_hint(run, "bob")
    assert "--log-file" in hint
    assert str(run.logs_dir / "bob.log") in hint

    run.state_dir = tmp_path / "state"
    denise = run.state_dir / "runs" / "r-1" / "denise"
    denise.mkdir(parents=True)
    (denise / "settings.json").write_text(
        json.dumps({"logs_dir": str(run.logs_dir)}), encoding="utf-8"
    )
    assert "--log-file" not in START.resume_hint(run, "bob")


def test_start_run_sandbox_override_warns_at_startup_and_in_final_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#554: startup check and final report both warn loudly with agent name and failure."""

    failure = "Sandbox check failed: nested user namespace"
    monkeypatch.setattr(START.sys, "platform", "linux")
    monkeypatch.setattr(
        START.subprocess,
        "run",
        lambda argv, *a, **kw: subprocess.CompletedProcess(argv, 1, "", failure),
    )
    values, policy = settings("--run-dir", str(tmp_path / "run"), "--allow-unsandboxed", "charlie")
    run = START.Run(values, policy, tmp_path / "run", tmp_path / "run" / "run", "run")

    START.check_sandbox_overrides(run)
    startup_out = capsys.readouterr().out
    assert "charlie" in startup_out and failure in startup_out
    assert "will not run with proper sandboxing" in startup_out
    assert "may not work at all" in startup_out
    assert "docs/user-guide.md#linux-sandbox-grants" in startup_out
    assert "install-bwrap-apparmor.sh" in startup_out

    monkeypatch.setattr(
        START,
        "hub_status",
        lambda _: {"workflow": {"id": "wf-1", "status": "done", "run_id": "r-1"}},
    )
    assert START.report(run)
    report_out = capsys.readouterr().out
    assert "charlie" in report_out and failure in report_out
    assert "will not run with proper sandboxing" in report_out
    assert "may not work at all" in report_out

    # Final report also surfaces overrides recorded in session logs (e.g. from hand resume).
    state = tmp_path / "state"
    sessions = state / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "bob.jsonl").write_text(
        json.dumps(
            {
                "event": "manual_resume",
                "agent": "bob",
                "harness": "claude-code",
                "run_id": "r-1",
                "workflow_id": "wf-1",
                "sandbox_check": "overridden",
                "sandbox_check_failure": failure,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    clean_values, clean_policy = settings("--run-dir", str(tmp_path / "run2"))
    resumed_run = START.Run(
        clean_values,
        clean_policy,
        tmp_path / "run2",
        tmp_path / "run2" / "run2",
        "run2",
        run_id="r-1",
        state_dir=state,
    )
    assert START.report(resumed_run)
    resumed_out = capsys.readouterr().out
    assert "bob" in resumed_out and "failIfUnavailable: true" in resumed_out
    assert "will not run with proper sandboxing" in resumed_out


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sandbox preflight is Linux-only")
def test_start_run_smoke_allow_unsandboxed_per_agent_and_refuses_others(
    smoke: dict[str, Any],
) -> None:
    """#554 end-to-end: override applies only to named agent; others still refuse."""

    root: Path = smoke["root"]
    hooks = root / "hooks"
    site = (hooks / "sitecustomize.py").read_text(encoding="utf-8")
    failure = "Sandbox check failed: nested user namespace"
    patched = site.replace(
        "        return subprocess.CompletedProcess(args, 0, '', '')\n",
        "        fail_modes = set(os.environ.get('MOCK_FAIL_SANDBOX_MODES', '').split())\n"
        "        mode = args[1] if len(args) > 1 else ''\n"
        "        if mode in fail_modes:\n"
        f"            return subprocess.CompletedProcess(args, 1, '', {failure!r})\n"
        "        return subprocess.CompletedProcess(args, 0, 'Sandbox checks passed.\\n', '')\n",
    )
    assert patched != site
    write(hooks / "sitecustomize.py", patched)

    # 1. Fail only --codex (charlie), pass --claude (alice, bob), override only charlie.
    env_codex_fail = smoke["env"] | {"MOCK_FAIL_SANDBOX_MODES": "--codex"}
    done = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/start-run.py"),
            "--config",
            str(smoke["config"]),
            "--issue",
            "7",
            "--allow-unsandboxed",
            "charlie",
        ],
        cwd=root,
        env=env_codex_fail,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5 * LIVENESS_S,
    )
    run_dir = root / "runs" / "scripted"
    assert done.returncode == 0, f"{done.stdout}\n{done.stderr}"
    # Startup warning before "all agents joined" and repeated in final report after "workflow done".
    joined_pos = done.stdout.index("all agents joined")
    done_pos = done.stdout.index("workflow done")
    startup_part = done.stdout[:joined_pos]
    report_part = done.stdout[done_pos:]
    for section in (startup_part, report_part):
        assert "charlie" in section and failure in section
        assert "will not run with proper sandboxing" in section
        assert "may not work at all" in section
        assert "install-bwrap-apparmor.sh" in section
    # charlie's launcher log has the warning; its session-log start row records override+failure.
    charlie_log = (run_dir / "logs" / "charlie.log").read_text(encoding="utf-8", errors="replace")
    assert "charlie" in charlie_log and "will not run with proper sandboxing" in charlie_log
    sessions = run_dir / "scripted.robomate" / "scripted" / "state" / "sessions"
    charlie_starts = [
        json.loads(line)
        for line in (sessions / "charlie.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("event") == "start"
    ]
    assert charlie_starts[-1]["sandbox_check"] == "overridden"
    assert charlie_starts[-1]["sandbox_check_failure"] == failure
    for other in ("alice", "bob"):
        other_starts = [
            json.loads(line)
            for line in (sessions / f"{other}.jsonl").read_text(encoding="utf-8").splitlines()
            if json.loads(line).get("event") == "start"
        ]
        assert other_starts[-1]["sandbox_check"] == "passed"
        assert "sandbox_check_failure" not in other_starts[-1]

    # 2. Fail BOTH --claude and --codex with override only for charlie: alice/bob still refused.
    env_all_fail = smoke["env"] | {"MOCK_FAIL_SANDBOX_MODES": "--claude --codex"}
    refused = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/start-run.py"),
            "--config",
            str(smoke["config"]),
            "--run-dir",
            "refused-others",
            "--issue",
            "7",
            "--allow-unsandboxed",
            "charlie",
        ],
        cwd=root,
        env=env_all_fail,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5 * LIVENESS_S,
    )
    assert refused.returncode == 2, f"{refused.stdout}\n{refused.stderr}"
    refused_dir = root / "runs" / "refused-others"
    alice_log = (refused_dir / "logs" / "alice.log").read_text(encoding="utf-8", errors="replace")
    bob_log = (refused_dir / "logs" / "bob.log").read_text(encoding="utf-8", errors="replace")
    assert "sandbox preflight failed:" in alice_log or "sandbox preflight failed:" in bob_log
    assert "docs/user-guide.md#linux-sandbox-grants" in (alice_log + bob_log)


def test_supervise_reports_hub_exit_without_stopping_live_launchers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    values, _ = settings()
    run = START.Run(values, {}, tmp_path, tmp_path / "checkout", "test")

    class Hub:
        returncode = 0

        def poll(self) -> int:
            return 0

    class Launcher:
        live = True

        def poll(self) -> int | None:
            return None if self.live else 0

    launcher = Launcher()
    run.hub = Hub()
    run.agents = {"bob": launcher}
    monkeypatch.setattr(START, "stop_agents", lambda _: pytest.fail("launcher stopped"))
    monkeypatch.setattr(START, "hub_status", lambda *a, **kw: {"agents": [{"name": "bob"}]})
    monkeypatch.setattr(START, "print_denise_hint", lambda _: None)
    monkeypatch.setattr(START, "wait_for_done", lambda _: None)

    def finish(_: float) -> None:
        output = capsys.readouterr().out
        assert "the hub exited with 0" in output
        assert "launchers still running: bob" in output
        assert "robomate up" in output and str(run.checkout) in output and "Ctrl-C" in output
        assert launcher.live
        launcher.live = False

    monkeypatch.setattr(START.time, "sleep", finish)
    assert START.supervise(run) == 0


def test_down_without_launchers_ends_start_run(smoke: dict[str, Any]) -> None:
    root: Path = smoke["root"]
    output = root / "down-start-run.out"
    checkout = root / "runs" / "scripted" / "scripted"
    with output.open("w", encoding="utf-8") as stream:
        process = subprocess.Popen(
            [sys.executable, str(ROOT / 'scripts/start-run.py'), '--config', str(smoke['config']),
             '--issue', '7', '--no-auto-start'],
            cwd=root, env=smoke['env'], stdout=stream, stderr=subprocess.STDOUT,
        )  # fmt: skip
    try:
        wait_until_sync(
            lambda: (
                "waiting until the run is done" in output.read_text(encoding="utf-8")
                or process.poll() is not None
            ),
            "start-run waits without launchers",
            timeout_s=3 * LIVENESS_S,
        )
        assert process.poll() is None, output.read_text(encoding="utf-8")
        down = subprocess.run(
            [sys.executable, "-m", "robomate", "down"],
            cwd=checkout,
            env=smoke["env"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3 * LIVENESS_S,
        )
        assert down.returncode == 0, down.stdout + down.stderr
        process.wait(timeout=3 * LIVENESS_S)
        assert "the hub exited with" in output.read_text(encoding="utf-8")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_start_run_waits_for_a_restarted_hub_without_stopping_it(smoke: dict[str, Any]) -> None:
    root: Path = smoke["root"]
    checkout = root / "runs" / "scripted" / "scripted"
    output = root / "restart-start-run.out"
    barrier = root / "join-barrier"
    env = smoke["env"] | {
        "MOCK_HARNESS_EXIT_AFTER_JOIN": str(barrier),
        "MOCK_TRACE_START_RUN_DOWN": "1",
    }

    def cli(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "robomate", *args],
            cwd=checkout,
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=LIVENESS_S,
            check=check,
        )

    def printed() -> str:
        return output.read_text(encoding="utf-8", errors="replace")

    with output.open("w", encoding="utf-8") as stream:
        started = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts/start-run.py"), "--config", str(smoke["config"]),
             "--issue", "7"],
            cwd=root, env=env, stdout=stream, stderr=subprocess.STDOUT,
        )  # fmt: skip
    restarted = None
    try:
        wait_until_sync(
            lambda: (
                all((barrier / agent).is_file() for agent in START.AGENTS)
                or started.poll() is not None
            ),
            "the original launchers are held at the join barrier",
            timeout_s=3 * LIVENESS_S,
        )
        assert started.poll() is None, printed()
        original = json.loads(cli("status", "--json").stdout)
        cli("down")
        wait_until_sync(
            lambda: "launchers still running:" in printed(),
            "start-run observes the original hub process exit",
        )

        restart_output = root / "restart-hub.out"
        with restart_output.open("w", encoding="utf-8") as stream:
            restarted = subprocess.Popen(
                [sys.executable, "-m", "robomate", "up"],
                cwd=checkout,
                env=env,
                stdout=stream,
                stderr=subprocess.STDOUT,
            )
        wait_until_sync(
            lambda: (
                " running at " in restart_output.read_text(encoding="utf-8")
                or restarted.poll() is not None
            ),
            "the operator's restart is serving",
        )
        assert restarted.poll() is None, restart_output.read_text(encoding="utf-8")
        replacement = json.loads(cli("status", "--json").stdout)
        assert replacement["hub_id"] == original["hub_id"]
        assert replacement["workflow"]["run_id"] == original["workflow"]["run_id"]
        assert replacement["workflow"]["status"] == "active"

        write(barrier / "go", "go\n")
        message = "waiting for the run on the restarted hub (Ctrl-C leaves it running)"
        wait_until_sync(
            lambda: message in printed() or started.poll() is not None,
            "start-run follows the restarted hub after its launchers exit",
        )
        assert message in printed(), printed()
        assert "Ctrl-C stops the hub this command started" not in printed()
        for agent in START.AGENTS:
            assert f"{agent}'s launcher exited with" in printed()
        assert started.poll() is None, printed()

        cli("abandon", "--reason", "End the isolated test run")
        assert started.wait(timeout=LIVENESS_S) == 1, printed()  # abandoned, not done
        assert "workflow abandoned" in printed()
        assert "test trace: start-run called robomate down" not in printed()
        assert "hub scripted stopped" not in printed()
        assert restarted.poll() is None
        assert json.loads(cli("status", "--json").stdout)["workflow"]["status"] == "abandoned"
    finally:
        try:
            if barrier.is_dir():
                write(barrier / "go", "go\n")
            if checkout.is_dir():
                cli("down", check=False)
        finally:
            for process in (started, restarted):
                if process is not None:
                    try:
                        process.wait(timeout=LIVENESS_S)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
