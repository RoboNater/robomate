#!/usr/bin/env python3
"""Start a scripted robomate run from one config file (M2, #268).

One command starts a fresh checkout's hub, creates agent worktrees, submits
the work and starts all three supervised harnesses. The run proceeds without
further input. It renders no team config, prompt or start script: it runs the
M2 commands (``robomate up``, ``robomate workspace``, ``robomate submit``,
``scripts/agent-launcher.py start``) in order. The same Python runs under Bash
and PowerShell::

    uv run --locked --project <robomate> python <robomate>/scripts/start-run.py \\
        --config run-config.toml --issue 42
    uv run --locked --project <robomate> python <robomate>/scripts/start-run.py \\
        --config run-config.toml --work-file statement.md
    uv run --locked --project <robomate> python <robomate>/scripts/start-run.py \\
        --generate-default-config run-config.toml
    uv run --locked --project <robomate> python <robomate>/scripts/start-run.py \\
        --config run-config.toml --issue 42 --generate-config next-run.toml

TOML keys use underscores and CLI options hyphens; the command line overrides
the file, and either ``issue`` or ``work_file`` selects the work. For an issue
it reads the issue's state from the forge before anything starts, prints its
number and title, and refuses a closed issue or one a merged change request
already closes unless ``--allow-closed-issue`` is given; an unreadable forge
only warns.
The ``[policy]`` keys and
``--policy k=v``, go to ``robomate submit --policy`` over the configuration
layers. The repository is cloned to ``<run_dir>/<hub_name>``; the hub keeps its
state, token and worktrees beside it, in ``<hub_name>.robomate/``. The command
stays in the foreground until the run is done (or its agents are released),
even after every launcher it started has exited, then stops the hub if it
started it; a launcher the operator resumed by hand therefore keeps its hub.
Headless agent output and interactive launcher diagnostics go to
``<run_dir>/logs/<agent>.log``. Set ``post_run_mode`` to
``auto`` for an offline review after shutdown, or ``interactive`` to run that
review and then open its conversation for a follow-up in the same terminal.
``post_run_launcher_wait_s`` (default 120) bounds how long the review waits for
the team launchers to release their locks; 0 refuses at once. With
``auto_start = false`` the command writes editable interactive launch scripts
under ``<run_dir>/launch/`` and prints one short invocation per agent; post-run
retry and interactive follow-up scripts use the same directory. On Windows
``launch_scripts`` chooses ``powershell`` (default, ``.ps1`` plus a ``.cmd``
wrapper) or ``bash`` (``.sh``); POSIX always writes ``.sh``.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
sys.path.insert(0, str(ROOT / "internal"))
import launcher_common as launcher_defaults  # noqa: E402
import log_append  # noqa: E402
from agent_hub_common.agent_dirs import agent_dir_mode  # noqa: E402
from denise import (  # noqa: E402
    joined_settings_path,
    load_joined_settings,
    resolve_settings,
    write_joined_settings,
)
from mcp_preflight import check as check_mcp_entry  # noqa: E402
from run_common import launch_mode, probe_harness_version  # noqa: E402

#: The standard team: names and standing roles are fixed; harness, model and effort are set.
AGENTS = {"alice": "orchestrator", "bob": "implementer", "charlie": "reviewer"}
#: The case-insensitive harness spellings accepted in a run configuration.
HARNESS_NAMES = {
    "claude": "claude-code",
    "claude-code": "claude-code",
    "codex": "codex",
    "opencode": "opencode",
    "antigravity": "antigravity",
    "agy": "antigravity",
    "devin": "devin",
}
DEFAULTS: dict[str, str | int | float | bool | list[str]] = {
    "repository": "",
    "run_parent_dir": "~/working",
    "run_dir": "",
    "lane_tmp_root": "",
    "hub_name": "",
    "hub_port": 0,
    "issue": 0,
    "work_file": "",
    "account": "",
    "reservations": "",
    "forge": "",
    "allow_closed_issue": False,
    "alice_harness": "claude",
    "alice_model": "",
    "alice_effort": "",
    "bob_harness": "claude",
    "bob_model": "",
    "bob_effort": "",
    "charlie_harness": "codex",
    "charlie_model": "",
    "charlie_effort": "",
    "denise_settings_from": "bob",
    "denise_harness": "",
    "denise_model": "",
    "denise_effort": "",
    "denise_clean_login": False,
    "denise_no_warning_on_shared_credentials": False,
    "auto_start": True,
    "launch_scripts": "powershell",
    "allow_unsandboxed": [],
    "pytest_workers": 0,
    "workspace_setup": launcher_defaults.WORKSPACE_SETUP_AUTO,
    "max_resumes": -1,
    "resume_delay_s": launcher_defaults.DEFAULT_RESUME_DELAY_S,
    "resume_max_delay_s": launcher_defaults.DEFAULT_RESUME_MAX_DELAY_S,
    "resume_total_s": launcher_defaults.DEFAULT_RESUME_TOTAL_S,
    "resume_series_reset_s": launcher_defaults.DEFAULT_RESUME_SERIES_RESET_S,
    "warn_fast_exits": launcher_defaults.DEFAULT_WARN_FAST_EXITS,
    "max_fast_exits": launcher_defaults.DEFAULT_MAX_FAST_EXITS,
    "join_window_s": 120.0,
    "post_run_mode": "off",
    "post_run_agent": "charlie",
    "post_run_harness": "",
    "post_run_model": "",
    "post_run_effort": "",
    "post_run_allow_unsandboxed": False,
    "post_run_prompt_file": "",
    "post_run_lessons_issue": "",
    "post_run_nits_issue": "",
    "post_run_live_validation_issue": "",
    "post_run_timeout_s": 0.0,
    "post_run_launcher_wait_s": 120.0,
}
FLOAT_KEYS = ("resume_delay_s", "resume_max_delay_s", "resume_total_s", "resume_series_reset_s")
SECONDS_KEYS = (
    *FLOAT_KEYS,
    "join_window_s",
    "post_run_timeout_s",
    "post_run_launcher_wait_s",
)
PATH_KEYS = ("run_parent_dir", "lane_tmp_root", "work_file", "post_run_prompt_file")
#: Generated launch-script flavours accepted by ``launch_scripts``.
LAUNCH_SCRIPT_FLAVOURS = ("powershell", "bash")
_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")
#: Legacy top-level policy keys; this reads them into ``[policy]``.
POLICY_SHORTHANDS = ("stall_after_min", "stall_action_after_min")
COMMENTS = {
    "repository": "Clone URL or local path of the target repository.",
    "run_dir": "The run's directory; relative to run_parent_dir unless absolute.",
    "lane_tmp_root": "Opt-in short root for lane tmp directories, <root>/<run_id>/<agent>; "
    "empty keeps <run_dir>/tmp/<agent>. Only the lane tmp directory moves; UV_CACHE_DIR "
    "stays in run_dir.",
    "hub_name": "Hub name (it appears in branch names); empty derives it from run_dir.",
    "hub_port": "0 lets robomate up take the first free port from 8420.",
    "issue": "Select the work with issue = N or work_file = PATH, not both.",
    "account": "The forge account the agents name in their comments.",
    "reservations": "Optional shared-counter reservations issue (N, #N or OWNER/REPO#N).",
    "forge": "github or gitlab; empty lets robomate up detect it from the origin.",
    "allow_closed_issue": "Start even when the issue is closed or a merged change request "
    "closes it.",
    "alice_harness": "claude, codex, opencode, antigravity or devin; <agent>_model and "
    "<agent>_effort hold only the starting model/effort (mid-run switches use "
    "agent-launcher.py resume <agent> --model/--effort).",
    "denise_settings_from": "Denise inherits from alice, bob (default) or charlie, or none.",
    "denise_harness": "Doctor harness override: claude, codex, opencode or antigravity.",
    "denise_model": "Doctor model override. Inherits from the source when the harness matches.",
    "denise_effort": "Doctor effort override. OpenCode requires version 2.x and a model.",
    "denise_clean_login": "Use a separate per-run login for Claude Code or Codex. "
    "Skip OpenCode 2.x login sharing. AntiGravity uses the OS keyring.",
    "denise_no_warning_on_shared_credentials": "Share OpenCode 2.x login without prompting.",
    "auto_start": "false writes editable interactive launch scripts under <run_dir>/launch/ "
    "instead of starting the agents.",
    "launch_scripts": "Windows launch-script flavour: powershell (default; .ps1 with a .cmd "
    "wrapper) or bash (.sh for MSYS2/Git Bash). POSIX always writes .sh.",
    "allow_unsandboxed": "Linux only: agent names (alice, bob, charlie) allowed to continue if "
    "sandbox preflight fails. Named agents run without proper sandboxing and may not work at all.",
    "pytest_workers": "Workers per pytest -n auto run; 0 uses the CPU count.",
    "workspace_setup": "Shell command to prepare each agent worktree before launch: auto "
    "syncs a uv project, none disables setup.",
    "max_resumes": "Launcher resume bounds; max_resumes = -1 is unlimited.",
    "warn_fast_exits": "Fast-exit loop warning threshold in consecutive fast nonzero exits "
    "with no hub-visible progress; 0 disables the warning (default 2).",
    "max_fast_exits": "Stop automatic resumes after this many consecutive fast nonzero exits "
    "with no hub-visible progress; 0 (default) keeps retrying.",
    "join_window_s": "Maximum seconds for the team to join before startup fails.",
    "post_run_mode": (
        "off (default), auto (offline review after shutdown) or interactive (review, then its "
        "follow-up in this terminal)."
    ),
    "post_run_agent": "Saved conversation: charlie, alice or bob. Use fresh for a new review.",
    "post_run_harness": "Fresh reviewer harness (claude, codex or opencode with opt-in).",
    "post_run_model": "Optional model override for the fresh reviewer.",
    "post_run_effort": "Optional effort override for the fresh reviewer.",
    "post_run_allow_unsandboxed": (
        "Allow OpenCode or native Windows Claude Code without an OS sandbox."
    ),
    "post_run_prompt_file": "Optional path to a UTF-8 review prompt template.",
    "post_run_lessons_issue": "Optional issue reference for the lessons check.",
    "post_run_nits_issue": "Optional issue reference for the nits check.",
    "post_run_live_validation_issue": "Optional issue reference for the live validation check.",
    "post_run_timeout_s": "Review time limit in seconds. 0 uses the launcher's default.",
    "post_run_launcher_wait_s": (
        "Seconds post-run waits for the agent launchers to exit before refusing; "
        "0 refuses immediately."
    ),
}
POLICY_COMMENT = """\
# Workflow policy for this run, over the hub, repository and user
# configuration layers (robomate submit --policy k=v). For example:
# merge_method = "squash"
# deliver = "merge"  # "pr" leaves the approved change request open
# max_review_rounds = 3
# allow_no_ci = "auto"
# reviewer_harness_differs = true
# stall_after_min = 20
# stall_action_after_min = 30  # default stall_after_min + 10; 0 disables
"""
#: The counter and close-out text included in every scripted statement (#34).
COUNTER_CLOSE_OUT = (
    "Only if the run uses a shared counter, the implementer bob claims a unique value "
    "in the run's reservations issue before writing code that uses it, using the "
    "shared-body procedure and advancing the next value, and the reviewer charlie "
    "verifies the claim in review. After merge, the implementer bob closes out only "
    "that claim as shipped per the reservation bob proposed in the PR and charlie "
    "accepted in review; release it if abandoned. "
    "If no counter is used, no reservations close-out task is needed. "
    "Ordinary runs require no roadmap decision comment or completion edit; "
    "the Closes reference closes the issue and triage maintains the plan."
)
NO_RESERVATIONS = (
    "No reservations issue was supplied. If the work needs a shared counter, ask the "
    "operator to identify its authoritative shared issue before using a value; a hub "
    "log alone is not a reservation."
)
#: Hang bounds, not budgets: a healthy hub answers within seconds.
HUB_START_TIMEOUT_S = 180.0
HUB_STOP_TIMEOUT_S = 60.0
CLI_TIMEOUT_S = 180.0
AGENT_STOP_TIMEOUT_S = 30.0
#: Consecutive unanswered status reads that end the wait for a hub it did not start.
UNREADABLE_LIMIT = 3
POLL_S = 0.5
_POLICY_KEY = re.compile(r"[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*")


class Interrupted(Exception):
    """SIGTERM or Ctrl-C: stop the agents and the hub this command started."""


def say(message: str) -> None:
    print(f"start-run: {message}", flush=True)


# -- settings -----------------------------------------------------------------------


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="start-run.py",
        description="Start a scripted run: hub, worktrees, submitted work and three agents.",
        allow_abbrev=False,
    )
    result.add_argument("--config", type=Path, help="TOML run config file")
    mode = result.add_mutually_exclusive_group()
    mode.add_argument(
        "--generate-default-config", type=Path, metavar="PATH", help="write the defaults and stop"
    )
    mode.add_argument(
        "--generate-config",
        type=Path,
        metavar="PATH",
        help="write the merged defaults, config and CLI values instead of starting",
    )
    result.add_argument(
        "--policy",
        action="append",
        default=[],
        metavar="k=v",
        help="override a [policy] key for this run (repeatable; TOML values)",
    )
    work = result.add_mutually_exclusive_group()
    for key, default in DEFAULTS.items():
        flag = "--" + key.replace("_", "-")
        group = work if key in ("issue", "work_file") else result
        if isinstance(default, bool):
            group.add_argument(
                flag, action=argparse.BooleanOptionalAction, default=None, help=COMMENTS.get(key)
            )
        elif isinstance(default, list):
            group.add_argument(
                flag, action="append", default=None, metavar="AGENT", help=COMMENTS.get(key)
            )
        else:
            kind = float if key in SECONDS_KEYS else int if isinstance(default, int) else str
            group.add_argument(flag, type=kind, default=None, help=COMMENTS.get(key))
    for key in POLICY_SHORTHANDS:
        result.add_argument(
            "--" + key.replace("_", "-"), type=float, default=None, help=f"[policy] {key}"
        )
    return result


def canonical_path(value: str, base: Path) -> str:
    return str((base / Path(value).expanduser()).resolve())


def policy_table(model: type[Any], key: str) -> type[Any] | None:
    """The model of the policy field ``key`` when that field is itself a table."""

    from pydantic import BaseModel

    field = model.model_fields.get(key)
    annotation = getattr(field, "annotation", None)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return None


def check_tables(
    table: Mapping[str, Any], model: type[Any] | None = None, prefix: str = ""
) -> None:
    """Refuse a table where the policy model has none, even an empty one that flattens to nothing.

    Flattening keeps only leaves, so ``[policy.typo]`` or ``max_review_rounds = {}``
    would otherwise vanish before the policy model could refuse it.
    """

    from agent_hub_common import RolePolicy, WorkflowPolicy

    model = model or WorkflowPolicy
    for key, value in table.items():
        if not isinstance(value, dict):
            continue
        name = f"{prefix}{key}"
        nested = policy_table(model, key)
        if nested is None:
            # The hub also takes role_policy's keys bare at the top level.
            bare = model is WorkflowPolicy and key in RolePolicy.model_fields
            if key in model.model_fields or bare:
                raise ValueError(f"policy {name} is a value, not a table")
            raise ValueError(f"unknown policy table {name}")
        check_tables(value, nested, f"{name}.")


def flatten(table: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    """``[policy]`` as the dotted keys ``robomate submit --policy`` takes."""

    if not prefix:
        check_tables(table)
    flat: dict[str, Any] = {}
    for key, value in table.items():
        name = f"{prefix}{key}"
        if not _POLICY_KEY.fullmatch(name):
            raise ValueError(f"invalid policy key {name!r}")
        if isinstance(value, dict):
            flat |= flatten(value, f"{name}.")
        else:
            flat[name] = value
    return flat


def parse_policy_override(spec: str) -> dict[str, Any]:
    """One ``--policy k=v``, typed as ``robomate submit`` types it (TOML, else a string).

    A table value (``role_policy={reviewer_harness_differs=false}``) becomes
    dotted keys, checked like a ``[policy]`` table.
    """

    from robomate.cli import _parse_policy_override

    key, value = _parse_policy_override(spec)
    if not _POLICY_KEY.fullmatch(key):
        raise ValueError(f"invalid policy key {key!r}")
    if not isinstance(value, dict):
        return {key: value}
    nested: dict[str, Any] = value
    for part in reversed(key.split(".")):
        nested = {part: nested}
    return flatten(nested)


def load_config(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """The file's run settings and its ``[policy]`` keys; unknown keys are refused."""

    config = path.expanduser().resolve()
    with config.open("rb") as stream:
        loaded = tomllib.load(stream)
    if "roadmap" in loaded:
        raise ValueError("roadmap was renamed to reservations in the run config")
    raw_policy = loaded.pop("policy", {})
    if not isinstance(raw_policy, dict):
        raise ValueError("policy must be a table: [policy]")
    policy = flatten(raw_policy)
    for key in POLICY_SHORTHANDS:
        if key in loaded:
            if key in policy:
                raise ValueError(f"{key} is set both at the top level and in [policy]; keep one")
            policy[key] = loaded.pop(key)
    if unknown := loaded.keys() - DEFAULTS.keys():
        raise ValueError(f"unknown config keys: {', '.join(sorted(unknown))}")
    values: dict[str, Any] = {}
    for key, value in loaded.items():
        expected = DEFAULTS[key]
        if key in SECONDS_KEYS:
            if type(value) not in (int, float):
                raise ValueError(f"{key} must be a number of seconds")
            value = float(value)
        elif isinstance(expected, list):
            if not isinstance(value, list) or any(type(item) is not str for item in value):
                raise ValueError(f"{key} must be a list of agent names")
            value = list(value)
        elif type(value) is not type(expected):
            raise ValueError(f"{key} must be a {type(expected).__name__}")
        if key in PATH_KEYS and value:
            if key == "lane_tmp_root":
                # Resolution waits for settings(), which first refuses a link
                # that is still there when the merged value is chosen (#905);
                # the command line may replace this value.
                value = str(config.parent / Path(value).expanduser())
            else:
                value = canonical_path(value, config.parent)
        if key == "repository" and value and (config.parent / value).is_dir():
            value = canonical_path(value, config.parent)
        # An absolute run_dir is portable even when the config is moved.
        if key == "run_dir" and value and Path(value).expanduser().is_absolute():
            value = canonical_path(value, config.parent)
        values[key] = value
    return values, policy


def settings(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, Any]]:
    """Defaults, then the config file, then the command line; validated."""

    values: dict[str, Any] = {
        key: list(value) if isinstance(value, list) else value for key, value in DEFAULTS.items()
    }
    policy: dict[str, Any] = {}
    if args.config:
        loaded, policy = load_config(args.config)
        values |= loaded
    for key in DEFAULTS:
        value = getattr(args, key)
        if value is not None:
            values[key] = list(value) if isinstance(value, list) else value
    for key in POLICY_SHORTHANDS:
        if getattr(args, key) is not None:
            policy[key] = getattr(args, key)
    for spec in args.policy:
        policy |= parse_policy_override(spec)
    if values["repository"] and Path(values["repository"]).expanduser().is_dir():
        values["repository"] = canonical_path(values["repository"], Path.cwd())
    # Selecting work on the command line replaces the config's selection.
    if args.issue is not None:
        values["work_file"] = ""
    if args.work_file is not None:
        values["issue"] = 0
    for key in PATH_KEYS:
        if values[key]:
            if key == "lane_tmp_root":
                # Refuse a link before resolve() follows it; the root itself only (#905).
                lstat_lane_tmp_root(Path(values[key]).expanduser())
            values[key] = canonical_path(values[key], Path.cwd())
    if values["run_dir"]:
        values["run_dir"] = canonical_path(values["run_dir"], Path(values["run_parent_dir"]))
    if not str(values["workspace_setup"]).strip():
        values["workspace_setup"] = launcher_defaults.WORKSPACE_SETUP_AUTO
    validate(values, policy, starting=False)
    values["allow_unsandboxed"] = list(
        dict.fromkeys(item.strip().lower() for item in values["allow_unsandboxed"])
    )
    return values, policy


def harness_of(values: Mapping[str, Any], agent: str) -> str:
    return HARNESS_NAMES[str(values[f"{agent}_harness"]).strip().lower()]


def lane_tmp_path(values: Mapping[str, Any], agent: str, run_id: str) -> Path:
    """The one lane tmp path for the preflight check and the launch words (#796)."""

    root = str(values["lane_tmp_root"])
    if not root:
        return Path(values["run_dir"]) / "tmp" / agent
    if not run_id:
        raise ValueError("lane_tmp_root needs the run's id; place the lane directories after start")
    return Path(root) / run_id / agent


def current_uid() -> int:
    """This process's POSIX user id, or 0 where ownership cannot be checked (Windows)."""

    return os.geteuid() if hasattr(os, "geteuid") else 0


def check_lane_tmp(values: Mapping[str, Any], run_id: str = "") -> None:
    """Refuse a Claude Code Linux lane tmp directory longer than its socket allows (#769, #796)."""

    for agent in AGENTS:
        lane_tmp = lane_tmp_path(values, agent, run_id)
        problem = launcher_defaults.claude_lane_tmp_problem(
            harness_of(values, agent), lane_tmp, probe=False
        )
        if problem:
            remedy = (
                "Choose a shorter lane_tmp_root"
                if str(values["lane_tmp_root"])
                else "Choose a shorter run_parent_dir or run_dir"
            )
            raise ValueError(
                f"{problem}.\n{remedy}: {agent}'s lane tmp directory must be at most "
                f"{launcher_defaults.CLAUDE_LANE_TMP_LIMIT} bytes."
            )


def create_lane_tmp_dir(path: Path) -> None:
    """Create one agent-writable lane tmp directory, refusing any pre-existing one (#796).

    A run's directory is unique because its name carries the hub's run id, so
    anything already there belongs to someone else or to an earlier run.
    """

    try:
        path.mkdir(mode=agent_dir_mode())
    except FileExistsError:
        raise ValueError(
            f"lane tmp directory {path} already exists and is not this run's; "
            "remove it, or choose another lane_tmp_root"
        ) from None
    if os.name != "nt":
        path.chmod(0o700)


def lstat_lane_tmp_root(path: Path) -> os.stat_result | None:
    """No-follow metadata for a lane tmp root, refusing a final-component symlink (#905).

    Returns ``None`` when nothing exists at ``path``. Callers that check the
    directory type or owner reuse this metadata, so every predicate sees the same
    object. Intermediate components are not checked (#905 triage): a real
    directory reached through a symlinked parent passes.
    """

    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(
            f"lane_tmp_root {path} is a symbolic link; name the real directory instead"
        )
    return info


def check_lane_tmp_root(root: Path | None) -> None:
    """Refuse an existing lane tmp root that is a symlink or not this user's (#796, #905)."""

    if root is None:
        return
    info = lstat_lane_tmp_root(root)
    if info is None:
        return
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"lane_tmp_root {root} is not a directory")
    if os.name != "nt" and info.st_uid != current_uid():
        raise ValueError(
            f"lane_tmp_root {root} is owned by uid {info.st_uid}, not this user's uid "
            f"{current_uid()}; choose a root this user owns"
        )


def prepare_lane_tmp(run: Run) -> None:
    """Create the opt-in lane tmp directories before any agent starts (#796).

    Only the lane tmp directory moves; each agent's uv cache stays under
    ``<run_dir>/tmp/<agent>``. The root must be this user's, and the run's own
    directory is created exclusively; a pre-existing one is refused.
    """

    values = run.values
    root_value = str(values["lane_tmp_root"])
    if not root_value:
        return
    if not run.run_id:
        raise RuntimeError("the hub reported no run id; cannot place lane tmp directories")
    check_lane_tmp(values, run.run_id)
    root = Path(root_value)
    created = False
    if not root.exists():
        try:
            root.mkdir(parents=True, mode=agent_dir_mode())
            created = True
        except FileExistsError:
            pass  # Another process created it; the ownership check below decides.
    if created and os.name != "nt":
        root.chmod(0o700)
    check_lane_tmp_root(root)
    lane_dirs = [lane_tmp_path(values, agent, run.run_id) for agent in AGENTS]
    run_root = lane_dirs[0].parent
    if any(path.parent != run_root for path in lane_dirs):
        raise RuntimeError("the lane tmp paths do not share this run's directory")
    create_lane_tmp_dir(run_root)
    for lane_tmp in lane_dirs:
        create_lane_tmp_dir(lane_tmp)


def hub_name(values: Mapping[str, Any]) -> str:
    from agent_hub_common.discovery import derive_hub_name

    if values["hub_name"]:
        return str(values["hub_name"])
    return derive_hub_name(Path(values["run_dir"]))


def validate_policy(policy: Mapping[str, Any]) -> None:
    """Check every key and value with the hub's policy model before anything starts.

    Unknown keys and wrong types are refused here. Rules that compare fields,
    such as ``stall_action_after_min`` above ``stall_after_min``, are left to
    ``robomate submit``: it merges this run's values over the hub, repository
    and user layers, so a layer may supply the other field.
    """

    from agent_hub.submit import _apply_policy_override
    from agent_hub_common import WorkflowPolicy
    from pydantic import ValidationError

    merged: dict[str, Any] = WorkflowPolicy().model_dump(mode="json")
    for key, value in policy.items():
        _apply_policy_override(merged, key, value)
    try:
        WorkflowPolicy.model_validate(merged)
    except ValidationError as exc:
        # A model-level error has no field location: it compares fields.
        fields = [error for error in exc.errors() if error["loc"]]
        if fields:
            details = "; ".join(
                f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
                for error in fields
            )
            raise ValueError(f"invalid workflow policy: {details}") from None


def denise(values: Mapping[str, Any]) -> dict[str, str]:
    team = {
        name: {key: str(values[f"{name}_{key}"]) for key in ("harness", "model", "effort")}
        for name in AGENTS
    }
    return resolve_settings(
        team,
        **{key: values[f"denise_{key}"] for key in ("settings_from", "harness", "model", "effort")},
    )


def validate(values: Mapping[str, Any], policy: Mapping[str, Any], *, starting: bool) -> None:
    from agent_hub_common import MAX_STATEMENT_BYTES
    from agent_hub_common.discovery import DiscoveryError, validate_hub_name

    if values["pytest_workers"] < 0:
        raise ValueError("pytest_workers must not be negative (0 means CPU count)")
    if values["issue"] < 0:
        raise ValueError("issue must be positive (0 means unset)")
    if values["issue"] and values["work_file"]:
        raise ValueError("choose either issue or work_file")
    if values["forge"] not in ("", "github", "gitlab"):
        raise ValueError("forge must be github, gitlab or empty (detected)")
    if str(values["launch_scripts"]).strip().lower() not in LAUNCH_SCRIPT_FLAVOURS:
        raise ValueError("launch_scripts must be powershell or bash")
    if not 0 <= values["hub_port"] <= 65535:
        raise ValueError("hub_port must be 0 (first free) or a TCP port")
    if values["hub_name"]:
        try:
            validate_hub_name(values["hub_name"])
        except DiscoveryError as exc:
            raise ValueError(str(exc)) from None
    if values["max_resumes"] < -1:
        raise ValueError("max_resumes must be -1 (unlimited) or a count")
    for key in ("warn_fast_exits", "max_fast_exits"):
        if values[key] < 0:
            raise ValueError(f"{key} must not be negative (0 disables it)")
    if (
        values["max_fast_exits"] > 0
        and values["warn_fast_exits"]
        and values["warn_fast_exits"] >= values["max_fast_exits"]
    ):
        raise ValueError(
            "warn_fast_exits must be less than max_fast_exits (use 0 to disable the warning)"
        )
    for key in SECONDS_KEYS:
        if not math.isfinite(values[key]) or values[key] < 0:
            raise ValueError(f"{key} must be a finite, non-negative number of seconds")
    if values["join_window_s"] <= 0:
        raise ValueError("join_window_s must be positive")
    if values["post_run_mode"] not in ("off", "auto", "interactive"):
        raise ValueError("post_run_mode must be off, auto or interactive")
    if values["post_run_agent"] not in (*AGENTS, "fresh"):
        raise ValueError("post_run_agent must be charlie, alice, bob or fresh")
    if values["post_run_agent"] != "fresh" and any(
        values[f"post_run_{key}"] for key in ("harness", "model", "effort")
    ):
        raise ValueError("post_run_harness, post_run_model and post_run_effort require fresh")
    reviewer_override = values["post_run_harness"].strip().lower()
    if reviewer_override and reviewer_override not in HARNESS_NAMES:
        raise ValueError(f"invalid post_run_harness {values['post_run_harness']!r}")
    for name in AGENTS:
        if str(values[f"{name}_harness"]).strip().lower() not in HARNESS_NAMES:
            raise ValueError(f"invalid {name}_harness {values[f'{name}_harness']!r}")
        if harness_of(values, name) == "devin" and values[f"{name}_effort"]:
            raise ValueError(f"devin has no reasoning-effort flag; leave {name}_effort empty")
    if values["post_run_mode"] in ("auto", "interactive"):
        reviewer = values["post_run_agent"]
        if reviewer == "fresh":
            selected = launcher_defaults.post_run_fresh_harness(
                harness_of(values, "charlie"), reviewer_override
            )
            harness = HARNESS_NAMES[selected]
            remedy = 'Set post_run_harness = "codex".'
        else:
            harness = harness_of(values, reviewer)
            remedy = 'Set post_run_agent = "fresh" with post_run_harness = "codex".'
        try:
            launcher_defaults.post_run_isolation(
                harness, allow_unsandboxed=values["post_run_allow_unsandboxed"]
            )
        except ValueError as exc:
            if harness in ("opencode", "claude-code"):
                remedy += " Or set post_run_allow_unsandboxed = true."
            raise ValueError(f"{exc} {remedy}") from None
    raw_unsandboxed = values.get("allow_unsandboxed", [])
    if not isinstance(raw_unsandboxed, list) or any(
        type(item) is not str for item in raw_unsandboxed
    ):
        raise ValueError("allow_unsandboxed must be a list of agent names")
    for item in raw_unsandboxed:
        if item.strip().lower() not in AGENTS:
            raise ValueError(
                f"invalid allow_unsandboxed agent {item!r}; choose from {', '.join(AGENTS)}"
            )
    denise(values)
    validate_policy(policy)
    if not starting:
        return
    for key in ("repository", "run_dir", "account"):
        if not str(values[key]).strip():
            raise ValueError(f"{key} is required")
    if not (values["issue"] or values["work_file"]):
        raise ValueError("choose --issue or --work-file (or set it in the config)")
    run_dir = Path(values["run_dir"])
    if run_dir == ROOT or ROOT in run_dir.parents:
        raise ValueError("run_dir must be outside the robomate checkout")
    if values["work_file"]:
        text = read_work(Path(values["work_file"]))
        if len(text.encode("utf-8")) > MAX_STATEMENT_BYTES:
            raise ValueError(
                f"work_file is over {MAX_STATEMENT_BYTES} bytes, the statement cap; shorten "
                "it, or put the detail in an issue and select that instead"
            )
    hub_name(values)


def read_work(path: Path) -> str:
    try:
        text = path.read_bytes().decode("utf-8").strip()
    except FileNotFoundError as exc:
        raise ValueError(f"work_file {path} does not exist") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"work_file {path} is not a readable UTF-8 text file") from exc
    if not text:
        raise ValueError(f"work_file {path} is empty; write the statement of work first")
    return text


# -- the issue preflight ---------------------------------------------------------------


class IssueReadError(RuntimeError):
    """The forge could not be read: the preflight warns and continues."""


@dataclass(frozen=True)
class MergedPullRequest:
    """A merged change request the forge reports as closing the selected issue."""

    number: int
    url: str


@dataclass(frozen=True)
class IssueState:
    """The selected issue's state and the merged change requests closing it."""

    number: int
    title: str
    closed: bool
    merged_pull_requests: tuple[MergedPullRequest, ...] = ()


#: Each read-only forge call gets this long; a slower forge degrades to a warning.
ISSUE_READ_TIMEOUT_S = 30.0
#: `nodes` carries each closing PR's own state and `pageInfo` drives following
#: later pages, so one GraphQL query answers both rules (#903).
_GITHUB_ISSUE_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!,$cursor:String){"
    "repository(owner:$owner,name:$name){issue(number:$number){"
    "number state title "
    "closedByPullRequestsReferences(first:20,after:$cursor){"
    "pageInfo{hasNextPage endCursor}nodes{number state url}}}}}"
)
#: Closing references are read a page at a time; a merged PR is usually in the
#: first. Stop after this many pages and warn rather than follow without bound.
_GITHUB_CLOSING_PAGE_LIMIT = 20
#: A lane name such as `j3025-i502` names the issue it was prepared for (#849).
_LANE_ISSUE = re.compile(r"(?:^|[-_.])i(\d+)(?:$|[-_.])", re.IGNORECASE)


def _decode_json_output(text: str) -> Any:
    """Decode one JSON value, or the concatenated arrays `glab api --paginate` prints."""

    try:
        return json.loads(text)
    except ValueError:
        from agent_hub.gitlab_gate import decode_json_arrays

        return decode_json_arrays(text)


def forge_json(command: Sequence[str]) -> Any:
    """Run one read-only forge CLI command and decode its JSON."""

    executable = shutil.which(command[0])
    if executable is None:
        raise IssueReadError(f"could not run {command[0]}: executable not found on PATH")
    try:
        done = subprocess.run(
            [executable, *command[1:]],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=os.environ | {"NO_COLOR": "1", "GH_PAGER": "cat", "GLAB_NO_UPDATE_NOTIFIER": "1"},
            timeout=ISSUE_READ_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IssueReadError(f"could not run {command[0]}: {exc}") from None
    if done.returncode != 0:
        detail = (done.stderr.strip() or done.stdout.strip() or f"exit {done.returncode}")[-500:]
        raise IssueReadError(f"{' '.join(command[:3])} failed: {detail}")
    if not done.stdout.strip():
        raise IssueReadError(f"{' '.join(command[:3])} returned no JSON")
    try:
        return _decode_json_output(done.stdout)
    except ValueError:
        raise IssueReadError(f"{' '.join(command[:3])} returned no JSON") from None


def issue_forge(values: Mapping[str, Any]) -> str:
    """The configured forge, or the one the repository URL names."""

    configured = str(values["forge"]).strip().lower()
    if configured:
        return configured
    from agent_hub_common.discovery import detect_forge

    return detect_forge(str(values["repository"]))


def _github_issue(payload: Any) -> dict[str, Any]:
    data = payload.get("data") if isinstance(payload, dict) else None
    repository = data.get("repository") if isinstance(data, dict) else None
    issue = repository.get("issue") if isinstance(repository, dict) else None
    if not isinstance(issue, dict):
        detail = ""
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if isinstance(errors, list) and errors:
            messages = [
                str(error.get("message") if isinstance(error, dict) else error)
                for error in errors[:3]
            ]
            detail = ": " + "; ".join(messages)
        raise IssueReadError(f"gh api graphql returned no issue{detail}")
    return issue


def _issue_identity(issue: Mapping[str, Any]) -> tuple[int, str, bool]:
    """The issue's number, title and closed flag from a GraphQL issue payload."""

    state = str(issue.get("state") or "").upper()
    if state not in ("OPEN", "CLOSED"):
        raise IssueReadError(f"gh api graphql returned an unexpected issue state {state!r}")
    number = issue.get("number")
    title = issue.get("title")
    if not isinstance(number, int) or not isinstance(title, str):
        raise IssueReadError("gh api graphql returned an issue without number or title")
    return number, title, state == "CLOSED"


def _closing_nodes(issue: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The closing-reference nodes in a GitHub GraphQL issue payload."""

    refs = issue.get("closedByPullRequestsReferences")
    nodes = refs.get("nodes") if isinstance(refs, dict) else None
    if not isinstance(nodes, list):
        return []
    return [node for node in nodes if isinstance(node, dict)]


def _closing_page_info(issue: Mapping[str, Any]) -> tuple[bool, str]:
    """Whether another page of closing references exists, and its cursor (#903)."""

    refs = issue.get("closedByPullRequestsReferences")
    page_info = refs.get("pageInfo") if isinstance(refs, dict) else None
    if not isinstance(page_info, dict):
        raise IssueReadError("gh api graphql returned closing references without pageInfo")
    has_next = page_info.get("hasNextPage")
    if not isinstance(has_next, bool):
        raise IssueReadError("gh api graphql returned pageInfo without hasNextPage")
    end_cursor = page_info.get("endCursor")
    if has_next and (not isinstance(end_cursor, str) or not end_cursor):
        raise IssueReadError("gh api graphql returned hasNextPage without an endCursor")
    return has_next, end_cursor if isinstance(end_cursor, str) else ""


def _merged_nodes(nodes: Sequence[Mapping[str, Any]]) -> list[MergedPullRequest]:
    """The merged closing change requests among GitHub GraphQL closing nodes."""

    merged: list[MergedPullRequest] = []
    for node in nodes:
        state = str(node.get("state") or "").upper()
        if state != "MERGED":
            continue
        number = node.get("number")
        url = node.get("url")
        if not isinstance(number, int) or not isinstance(url, str) or not url:
            raise IssueReadError("the forge returned a closing PR without number or url")
        merged.append(MergedPullRequest(number, url))
    return merged


def _read_github_issue(
    owner: str, name: str, number: int, read_json: Callable[[Sequence[str]], Any]
) -> IssueState:
    """Read the issue and every page of closing PRs, stopping at the first merged one."""

    identity: tuple[int, str, bool] | None = None
    merged: list[MergedPullRequest] = []
    checked = 0
    cursor: str | None = None
    pages = 0
    while True:
        command = [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={_GITHUB_ISSUE_QUERY}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
            "-F",
            f"number={number}",
        ]
        if cursor is not None:
            command.extend(["-f", f"cursor={cursor}"])
        payload = read_json(command)
        issue = _github_issue(payload)
        pages += 1
        if identity is None:
            identity = _issue_identity(issue)
        nodes = _closing_nodes(issue)
        checked += len(nodes)
        merged.extend(_merged_nodes(nodes))
        if identity[2]:
            # A closed issue is decided from its own state, as the GitLab read
            # does by skipping closed_by; a later page cannot change the answer.
            break
        has_next, end_cursor = _closing_page_info(issue)
        if merged or not has_next:
            break
        if pages >= _GITHUB_CLOSING_PAGE_LIMIT:
            say(
                f"warning: closing references for issue #{number} incomplete: "
                f"checked the first {checked}; a merged change request may be missed"
            )
            break
        cursor = end_cursor
    if identity is None:  # the loop's first read raises IssueReadError instead
        raise IssueReadError("gh api graphql returned no issue")
    issue_number, title, closed = identity
    return IssueState(
        number=issue_number,
        title=title,
        closed=closed,
        merged_pull_requests=tuple(merged),
    )


def _read_gitlab_issue(
    repository: str, number: int, read_json: Callable[[Sequence[str]], Any]
) -> IssueState:
    from agent_hub.gitlab_gate import GitLabGateError, GitLabProject

    try:
        project = GitLabProject.from_origin(repository)
    except GitLabGateError as exc:
        raise IssueReadError(str(exc)) from None
    issue = read_json(["glab", *project.api(f"issues/{number}")])
    if not isinstance(issue, dict):
        raise IssueReadError("glab api returned no issue")
    state = str(issue.get("state") or "")
    if state not in ("opened", "closed"):
        raise IssueReadError(f"glab api returned an unexpected issue state {state!r}")
    iid = issue.get("iid")
    title = issue.get("title")
    if not isinstance(iid, int) or not isinstance(title, str):
        raise IssueReadError("glab api returned an issue without iid or title")
    merged: list[MergedPullRequest] = []
    if state == "opened":
        closes = read_json(
            ["glab", *project.api(f"issues/{number}/closed_by?per_page=100", paginate=True)]
        )
        if not isinstance(closes, list):
            raise IssueReadError("glab api returned no closing merge requests")
        for merge_request in closes:
            if not isinstance(merge_request, dict):
                continue
            if str(merge_request.get("state") or "").lower() != "merged":
                continue
            mr_iid = merge_request.get("iid")
            url = merge_request.get("web_url")
            if not isinstance(mr_iid, int) or not isinstance(url, str) or not url:
                raise IssueReadError("glab api returned a closing MR without iid or url")
            merged.append(MergedPullRequest(mr_iid, url))
    return IssueState(
        number=iid,
        title=title,
        closed=state == "closed",
        merged_pull_requests=tuple(merged),
    )


def read_issue_state(
    values: Mapping[str, Any], *, read_json: Callable[[Sequence[str]], Any] | None = None
) -> IssueState:
    """Read the selected issue and the change requests the forge says close it."""

    read_json = read_json or forge_json
    number = int(values["issue"])
    repository = str(values["repository"])
    forge = issue_forge(values)
    if forge == "gitlab":
        return _read_gitlab_issue(repository, number, read_json)
    if forge != "github":
        raise IssueReadError(f"the forge for {repository!r} is {forge or 'unknown'}")
    from agent_hub.forge_preflight import parse_github_slug

    slug = parse_github_slug(repository)
    if slug is None:
        raise IssueReadError(f"{repository!r} is not a GitHub repository URL")
    owner, name = slug.split("/", 1)
    return _read_github_issue(owner, name, number, read_json)


def lane_issue_names(values: Mapping[str, Any]) -> list[tuple[str, str, int]]:
    """The issue numbers a run_dir or hub name carries in an ``i<N>`` token."""

    named: list[tuple[str, str, int]] = []
    seen: set[tuple[str, int]] = set()
    for label, name in (
        ("run_dir", Path(str(values["run_dir"])).name),
        ("hub_name", hub_name(values)),
    ):
        for match in _LANE_ISSUE.finditer(name):
            issue = int(match.group(1))
            if (name, issue) in seen:
                continue
            seen.add((name, issue))
            named.append((label, name, issue))
    return named


def preflight_issue(
    values: Mapping[str, Any], *, read_json: Callable[[Sequence[str]], Any] | None = None
) -> None:
    """Stop before pairing when the selected issue is closed or already delivered.

    A reused run config can point at delivered work, and the agents would then
    spend a run discovering it (#849). The read is best-effort: an offline or
    unauthenticated forge only warns, because the run can still be legitimate.
    """

    number = int(values["issue"])
    if not number:
        return
    for label, name, other in lane_issue_names(values):
        if other != number:
            say(
                f"warning: {label} {name!r} names issue #{other}, but this run's issue is "
                f"#{number}; check for a reused run config"
            )
    try:
        state = read_issue_state(values, read_json=read_json or forge_json)
    except IssueReadError as exc:
        say(f"warning: could not check issue #{number} before starting: {exc}; continuing")
        return
    state_name = "closed" if state.closed else "open"
    say(f"issue #{state.number}: {state.title or '(untitled)'} ({state_name})")
    closing = ", ".join(f"#{pr.number} ({pr.url})" for pr in state.merged_pull_requests)
    if state.closed:
        if values["allow_closed_issue"]:
            say("continuing because --allow-closed-issue was given")
            return
        by = f" by merged change request {closing}" if closing else ""
        raise ValueError(
            f"issue #{state.number} is closed{by}; refusing to start a run for delivered "
            "work. Pass --allow-closed-issue to start anyway."
        )
    if not state.merged_pull_requests:
        return
    if values["allow_closed_issue"]:
        say(
            f"warning: issue #{state.number} is still open but merged change request "
            f"{closing} closes it; continuing because --allow-closed-issue was given"
        )
        return
    raise ValueError(
        f"issue #{state.number} is still open but merged change request {closing} closes it; "
        "refusing to redo delivered work. Pass --allow-closed-issue to start anyway."
    )


def toml_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{value!r} has no TOML form here")
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(toml_literal(item) for item in value) + "]"
    raise ValueError(f"cannot write {value!r} as a TOML value")


def write_config(path: Path, values: Mapping[str, Any], policy: Mapping[str, Any]) -> None:
    """Create a TOML run config; refuse to overwrite an existing file."""

    lines = [
        "# robomate scripted run (scripts/start-run.py). Empty strings and 0 mean unset.",
        "# Command-line options override these; --issue or --work-file selects the work.",
    ]
    for key, value in values.items():
        if key in COMMENTS:
            lines.append(f"# {COMMENTS[key]}")
        lines.append(f"{key} = {toml_literal(value)}")
    lines += ["", "[policy]", POLICY_COMMENT.rstrip("\n")]
    lines += [f"{key} = {toml_literal(value)}" for key, value in policy.items()]
    with path.expanduser().open("x", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + "\n")
    say(f"wrote {path}")


# -- the statement --------------------------------------------------------------------


def origin_slug(origin: str, forge: str) -> str | None:
    if forge == "gitlab":
        try:
            from agent_hub.gitlab_gate import GitLabProject

            return GitLabProject.from_origin(origin).path
        except Exception:
            return None
    from agent_hub.forge_preflight import parse_github_slug

    return parse_github_slug(origin)


def compose_statement(values: Mapping[str, Any], *, origin: str, forge: str) -> str:
    """Build the queued statement: the work, its counter rules, the account.

    An issue gets ``robomate submit --issue``'s own one-issue sentence. The
    reservations target, close-out text and forge comment identity follow.
    Every assignment references the stored text through ``get_statement``.
    """

    from robomate.cli import _render_issue_statement

    slug = origin_slug(origin, forge)
    reservations = str(values["reservations"]).strip()
    if not reservations:
        target = NO_RESERVATIONS
    else:
        if match := re.fullmatch(r"#?(\d+)", reservations):
            reservations = f"{slug or origin}#{match.group(1)}"
        target = (
            f"The run's reservations issue is ({reservations}); read it only if a counter "
            "is needed."
        )
    rules = f"{target} {COUNTER_CLOSE_OUT}"
    if values["issue"]:
        body = f"{_render_issue_statement(int(values['issue']), origin, forge)} {rules}"
    else:
        change_term = "merge request" if forge == "gitlab" else "pull request"
        body = (
            f"{read_work(Path(values['work_file']))}\n\nWhen the work is ready, deliver its "
            f"{change_term} according to the run policy (merge by default). Then close out. {rules}"
        )
    return f"{body}\n\nForge comment identity account: `{values['account']}`."


# -- commands -------------------------------------------------------------------------


def operator_environment(cwd: Path) -> dict[str, str]:
    """This environment without an inherited hub selection or the launcher's uv venv.

    Commands find the run's hub, and PWD names the directory they run in: the
    launcher and the hub keep the operator's PATH, never the venv ``uv run``
    made for ``start-run.py`` itself.
    """

    environment = {
        key: value
        for key, value in os.environ.items()
        if key != "ROBOMATE_HUB_URL" and not key.startswith("ROBOMATE_TOKEN")
    }
    return launcher_defaults.launch_environment(cwd, environment)


def robomate(
    checkout: Path,
    *words: str,
    stdin: str | None = None,
    check: bool = True,
    timeout_s: float = CLI_TIMEOUT_S,
) -> subprocess.CompletedProcess[str]:
    """One ``robomate`` command in the checkout; ``stdin`` goes as UTF-8 bytes, unchanged.

    Bytes, not text mode, so Windows does not turn the statement's line feeds
    into CRLF on the way to ``robomate submit -``.
    """

    raw = subprocess.run(
        [sys.executable, "-m", "robomate", *words],
        cwd=checkout,
        env=operator_environment(checkout),
        input=None if stdin is None else stdin.encode("utf-8"),
        capture_output=True,
        timeout=timeout_s,
        check=False,
    )
    done = subprocess.CompletedProcess(
        raw.args,
        raw.returncode,
        raw.stdout.decode("utf-8", errors="replace"),
        raw.stderr.decode("utf-8", errors="replace"),
    )
    if check and done.returncode != 0:
        detail = (done.stderr.strip() or done.stdout.strip() or f"exit {done.returncode}")[-2000:]
        raise RuntimeError(f"robomate {words[0]} failed: {detail}")
    return done


def same_path(left: str | Path, right: str | Path) -> bool:
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))


def hub_status(checkout: Path, *, timeout_s: float = CLI_TIMEOUT_S) -> dict[str, Any] | None:
    """``robomate status --json`` for the checkout's hub when it serves this checkout."""

    try:
        done = robomate(checkout, "status", "--json", check=False, timeout_s=timeout_s)
    except subprocess.TimeoutExpired:
        return None
    try:
        status = json.loads(done.stdout)
    except ValueError:
        return None
    if not isinstance(status, dict) or status.get("running") is False:
        return None
    reported = status.get("checkout") or status.get("repo_root")
    if not reported or not same_path(str(reported), checkout):
        return None
    return status


def command_line(words: Sequence[str]) -> str:
    """A command the operator can paste into PowerShell or their Bash shell."""

    if os.name == "nt" and not os.environ.get("MSYSTEM"):
        return "& " + " ".join("'" + word.replace("'", "''") + "'" for word in words)
    return shlex.join(words)


def git(*words: str) -> str:
    return subprocess.run(
        ["git", *words], check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout.strip()


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, mode=agent_dir_mode(), exist_ok=True)
    if os.name != "nt":
        path.chmod(0o700)
    return path


@dataclass
class Run:
    """One start: its places, the processes it owns and what it reports."""

    values: dict[str, Any]
    policy: dict[str, Any]
    run_dir: Path
    checkout: Path
    name: str
    versions: dict[str, str] = field(default_factory=dict)
    hub: subprocess.Popen[str] | None = None
    agents: dict[str, subprocess.Popen[str]] = field(default_factory=dict)
    logs: list[IO[str]] = field(default_factory=list)
    run_id: str = ""
    hub_id: str = ""
    followed_restart: bool = False
    state_dir: Path | None = None
    status: dict[str, Any] = field(default_factory=dict)
    sandbox_overrides: dict[str, tuple[str, str]] = field(default_factory=dict)

    @property
    def logs_dir(self) -> Path:
        return self.run_dir / "logs"

    @property
    def launch_dir(self) -> Path:
        return self.run_dir / "launch"

    def log_file(self, name: str) -> IO[str]:
        """Open a log for a child whose launcher appends whole lines under a lock.

        For an agent log, ``start_agents`` also names this path in
        ``ROBOMATE_RUN_LOG_FILE``; the launcher wraps its streams with the
        same cross-process lock a hand resume uses (#791). The hub's own log
        is only written by ``robomate up``.
        """

        self.logs_dir.mkdir(parents=True, exist_ok=True)
        stream = (self.logs_dir / f"{name}.log").open("a", encoding="utf-8")
        self.logs.append(stream)
        return stream


def host_is_windows() -> bool:
    return os.name == "nt"


def powershell_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def bash_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def launch_script_flavour(values: Mapping[str, Any], *, windows: bool | None = None) -> str:
    """The generated-script flavour: POSIX always bash; Windows reads launch_scripts."""

    if windows is None:
        windows = host_is_windows()
    if not windows:
        return "bash"
    return str(values.get("launch_scripts") or "powershell").strip().lower()


def launch_script_path(run: Run, name: str, *, windows: bool | None = None) -> Path:
    flavour = launch_script_flavour(run.values, windows=windows)
    suffix = ".ps1" if flavour == "powershell" else ".sh"
    return run.launch_dir / f"{name}{suffix}"


def launch_script_invocation(run: Run, name: str, *, windows: bool | None = None) -> str:
    """The short command line start-run prints for a generated script."""

    if windows is None:
        windows = host_is_windows()
    flavour = launch_script_flavour(run.values, windows=windows)
    path = launch_script_path(run, name, windows=windows)
    if flavour == "powershell":
        # Run the .cmd wrapper: it bypasses the default Restricted execution
        # policy for the editable .ps1 and forwards arguments and exit code.
        return "& " + powershell_quote(str(path.with_suffix(".cmd")))
    target = path.as_posix() if windows else str(path)
    return "bash " + bash_quote(target)


def _bash_word(word: str, *, windows: bool) -> str:
    """Give a Windows absolute path the forward-slash form Git Bash accepts."""

    if not windows:
        return word
    prefix, sep, value = word.partition("=")
    if sep and (_DRIVE_PATH.match(value) or value.startswith("\\\\")):
        return prefix + "=" + value.replace("\\", "/")
    if _DRIVE_PATH.match(word) or word.startswith("\\\\"):
        return word.replace("\\", "/")
    return word


def windows_path_to_posix(path_value: str) -> str:
    """Convert a Windows semicolon PATH into a Git Bash / MSYS2 POSIX PATH fallback."""

    entries: list[str] = []
    for raw in path_value.split(";"):
        entry = raw.strip().strip('"')
        if not entry:
            continue
        match = re.match(r"^([A-Za-z]):(?:[\\/](.*))?$", entry)
        if match:
            drive = match.group(1).lower()
            rest = (match.group(2) or "").replace("\\", "/").strip("/")
            entries.append(f"/{drive}/{rest}" if rest else f"/{drive}")
        elif entry.startswith("\\\\"):
            entries.append("//" + entry.lstrip("\\").replace("\\", "/"))
        elif entry.startswith("/"):
            entries.append(entry)
        else:
            entries.append(entry.replace("\\", "/"))
    return ":".join(entries)


def powershell_script(
    words: Sequence[str],
    *,
    cwd: Path,
    environment: Mapping[str, str],
    description: str,
) -> str:
    """An editable .ps1 command script with start-run's cwd and environment."""

    pwd = environment.get("PWD", str(cwd.resolve()))
    lines = [
        f"# Generated by scripts/start-run.py: {description}",
        "# Edit one entry per line in $command to change an option; extra arguments are appended.",
        "Set-Location -LiteralPath " + powershell_quote(str(cwd)) + " -ErrorAction Stop",
        "Remove-Item Env:ROBOMATE_HUB_URL -ErrorAction SilentlyContinue",
        "foreach ($__robomate_name in @(Get-ChildItem Env: | "
        "Where-Object { $_.Name -like 'ROBOMATE_TOKEN*' } | "
        "ForEach-Object { $_.Name })) {",
        "    Remove-Item -LiteralPath ('Env:' + $__robomate_name) -ErrorAction SilentlyContinue",
        "}",
        "Remove-Item Env:VIRTUAL_ENV -ErrorAction SilentlyContinue",
        "Remove-Item Env:UV_RUN_RECURSION_DEPTH -ErrorAction SilentlyContinue",
    ]
    if "PATH" in environment:
        lines.append("$env:PATH = " + powershell_quote(environment["PATH"]))
    else:
        lines.append("Remove-Item Env:PATH -ErrorAction SilentlyContinue")
    lines.append("$env:PWD = " + powershell_quote(pwd))
    lines.append("$command = @(")
    lines.extend("    " + powershell_quote(word) for word in words)
    lines += [
        ")",
        "if ($command.Count -lt 1) { exit 1 }",
        "$__robomate_exe = $command[0]",
        "$__robomate_args = @()",
        "if ($command.Count -gt 1) { $__robomate_args = @($command[1..($command.Count - 1)]) }",
        "$__robomate_args += $args",
        "& $__robomate_exe @__robomate_args",
        "$__robomate_code = $LASTEXITCODE",
        "if ($null -eq $__robomate_code) { exit 1 }",
        "exit $__robomate_code",
    ]
    return "\n".join(lines) + "\n"


def bash_script(
    words: Sequence[str],
    *,
    cwd: Path,
    environment: Mapping[str, str],
    description: str,
    windows: bool,
) -> str:
    """An editable .sh command script with start-run's cwd and environment."""

    cd_target = cwd.resolve().as_posix() if windows else str(cwd.resolve())
    pwd = environment.get("PWD", str(cwd.resolve()))
    lines = [
        "#!/usr/bin/env bash",
        f"# Generated by scripts/start-run.py: {description}",
        "# Edit one entry per line in the command array; extra arguments are appended.",
        "unset ROBOMATE_HUB_URL",
        "for __robomate_name in $(compgen -e); do",
        '    case "$__robomate_name" in',
        '        ROBOMATE_TOKEN*) unset "$__robomate_name" ;;',
        "    esac",
        "done",
        "unset __robomate_name",
        "unset VIRTUAL_ENV UV_RUN_RECURSION_DEPTH",
    ]
    if "PATH" in environment:
        if windows:
            # Git Bash / MSYS2 PATH is colon-separated POSIX; convert the
            # Windows PATH with cygpath when present and keep a POSIX fallback.
            lines += [
                "__robomate_path=" + bash_quote(environment["PATH"]),
                "__robomate_posix_path=" + bash_quote(windows_path_to_posix(environment["PATH"])),
                "if command -v cygpath >/dev/null 2>&1; then",
                '    __robomate_cygpath="$(cygpath -up "$__robomate_path" 2>/dev/null)" || '
                "__robomate_cygpath=",
                '    if [ -n "$__robomate_cygpath" ]; then '
                '__robomate_posix_path="$__robomate_cygpath"; fi',
                "fi",
                'export PATH="$__robomate_posix_path"',
            ]
        else:
            lines.append("export PATH=" + bash_quote(environment["PATH"]))
    else:
        lines.append("unset PATH")
    lines.append("cd -- " + bash_quote(cd_target) + " || exit 1")
    lines.append("export PWD=" + bash_quote(pwd))
    lines.append("unset __robomate_path __robomate_posix_path __robomate_cygpath")
    lines.append("command=(")
    for word in words:
        lines.append("    " + bash_quote(_bash_word(word, windows=windows)))
    lines.append(")")
    lines.append('exec "${command[@]}" "$@"')
    return "\n".join(lines) + "\n"


def cmd_wrapper_script(ps1_name: str) -> bytes:
    """The cmd.exe wrapper for one Windows PowerShell script."""

    return (
        "@echo off\r\n"
        f'powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0{ps1_name}" %*\r\n'
        "exit /b %ERRORLEVEL%\r\n"
    ).encode()


def _write_generated_script(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            existing = path.read_bytes()
        except OSError:
            existing = None
        if existing is not None and existing != content:
            backup = path.with_name(path.name + ".bak")
            backup.write_bytes(existing)
            say(f"kept edited {path.name} as {backup.name}")
    path.write_bytes(content)


def update_launch_readme(
    run: Run, name: str, filename: str, description: str, *, wrapper: str | None = None
) -> None:
    """Keep one line per generated script in launch/README.txt."""

    path = run.launch_dir / "README.txt"
    line = filename + (f" (or {wrapper})" if wrapper else "") + f" - {description}"
    lines: list[str] = []
    if path.exists():
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
    prefix = name + "."
    updated: list[str] = []
    replaced = False
    for existing in lines:
        first = existing.split(" ", 1)[0]
        if (
            first == filename
            or (wrapper is not None and first == wrapper)
            or first.startswith(prefix)
        ):
            if not replaced:
                updated.append(line)
                replaced = True
        else:
            updated.append(existing)
    if not replaced:
        updated.append(line)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(("\n".join(updated) + "\n").encode("utf-8"))


def _record_launch_command(run: Run, filename: str, words: Sequence[str], description: str) -> None:
    """Append the full generated command to start-run's log for reference."""

    run.logs_dir.mkdir(parents=True, exist_ok=True)
    if launch_script_flavour(run.values, windows=host_is_windows()) == "powershell":
        rendered = "& " + " ".join(powershell_quote(str(word)) for word in words)
    else:
        rendered = shlex.join([str(word) for word in words])
    with (run.logs_dir / "start-run.log").open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(f"{filename}: {rendered}  # {description}\n")


def write_launch_script(run: Run, name: str, words: Sequence[str], description: str) -> Path:
    """Write (or regenerate) one editable launch script and update the README."""

    if not words:
        raise ValueError("a generated launch script needs a command")
    windows = host_is_windows()
    flavour = launch_script_flavour(run.values, windows=windows)
    environment = operator_environment(run.checkout)
    if flavour == "powershell":
        primary = run.launch_dir / f"{name}.ps1"
        content = powershell_script(
            words, cwd=run.checkout, environment=environment, description=description
        ).encode("utf-8-sig")
        _write_generated_script(primary, content)
        wrapper = run.launch_dir / f"{name}.cmd"
        _write_generated_script(wrapper, cmd_wrapper_script(primary.name))
        update_launch_readme(run, name, primary.name, description, wrapper=wrapper.name)
        _record_launch_command(run, primary.name, words, description)
        return primary
    primary = run.launch_dir / f"{name}.sh"
    content = bash_script(
        words,
        cwd=run.checkout,
        environment=environment,
        description=description,
        windows=windows,
    ).encode("utf-8")
    _write_generated_script(primary, content)
    update_launch_readme(run, name, primary.name, description)
    _record_launch_command(run, primary.name, words, description)
    return primary


def probe_versions(values: Mapping[str, Any]) -> dict[str, str]:
    """Each team harness's own ``--version`` (#402): no placeholder, or no start."""

    versions: dict[str, str] = {}
    for agent in AGENTS:
        harness = harness_of(values, agent)
        if harness not in versions:
            versions[harness] = probe_harness_version(harness)[1]
    return versions


def ensure_checkout(values: Mapping[str, Any], checkout: Path) -> None:
    repository = str(values["repository"])
    if checkout.exists():
        origin = git("-C", str(checkout), "remote", "get-url", "origin")
        if origin != repository:
            raise ValueError(f"existing checkout {checkout} has origin {origin!r}, not repository")
        say(f"reusing checkout {checkout}")
        return
    checkout.parent.mkdir(parents=True, exist_ok=True)
    say(f"cloning {repository} into {checkout}")
    subprocess.run(["git", "clone", "-q", "--", repository, str(checkout)], check=True)


def start_hub(run: Run) -> dict[str, Any]:
    """Reuse the checkout's live hub, or start ``robomate up`` and wait until it answers."""

    status = hub_status(run.checkout)
    if status is not None:
        say(f"reusing hub {status.get('name')} at {status.get('url')}; it is left running")
        return status
    words = [sys.executable, "-m", "robomate", "up", "--name", run.name]
    if run.values["forge"]:
        words += ["--forge", str(run.values["forge"])]
    if run.values["hub_port"]:
        words += ["--port", str(run.values["hub_port"])]
    stream = run.log_file("hub")
    # The child writes this file's descriptor directly; name UTF-8 explicitly
    # anyway so no locale default can apply if the stream is ever a pipe (#871).
    run.hub = subprocess.Popen(
        words,
        cwd=run.checkout,
        env=operator_environment(run.checkout),
        stdin=subprocess.DEVNULL,
        stdout=stream,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    say(f"starting hub {run.name} (log {run.logs_dir / 'hub.log'})")
    deadline = time.monotonic() + HUB_START_TIMEOUT_S
    while time.monotonic() < deadline:
        if run.hub.poll() is not None:
            raise RuntimeError(f"robomate up exited with {run.hub.returncode}: {tail(run, 'hub')}")
        status = hub_status(run.checkout)
        if status is not None:
            say(f"hub {status.get('name')} serving at {status.get('url')}")
            return status
        time.sleep(POLL_S)
    raise RuntimeError(
        f"the hub did not answer within {HUB_START_TIMEOUT_S:g} s: {tail(run, 'hub')}"
    )


def tail(run: Run, name: str, lines: int = 20) -> str:
    try:
        text = (run.logs_dir / f"{name}.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "(no log)"
    return "\n".join(text.splitlines()[-lines:])


def refuse_live_run(status: Mapping[str, Any]) -> None:
    workflow = status.get("workflow")
    if isinstance(workflow, dict) and workflow.get("status") not in (None, "done", "abandoned"):
        raise RuntimeError(
            f"the hub already has run {workflow.get('run_id')} ({workflow.get('status')}); "
            "finish it, or start this run in another run_dir"
        )
    if status.get("queue"):
        raise RuntimeError("the hub already has queued work; finish it first")


def submit(run: Run, status: Mapping[str, Any]) -> None:
    origin = str(status.get("origin") or "")
    forge = str(status.get("forge") or "github")
    statement = compose_statement(run.values, origin=origin, forge=forge)
    words = ["submit", "-"]
    for key, value in run.policy.items():
        words += ["--policy", f"{key}={toml_literal(value)}"]
    done = robomate(run.checkout, *words, stdin=statement)
    printed = done.stdout.strip()
    match = re.search(r" run (\S+)$", printed)
    run.run_id = match.group(1) if match else ""
    say(printed or "submitted")


def launch_words(run: Run, agent: str, *, interactive: bool) -> list[str]:
    values = run.values
    harness = harness_of(values, agent)
    lane_tmp = lane_tmp_path(values, agent, run.run_id)
    # Only the lane tmp directory moves (#796); the uv cache stays in the run.
    cache = private_dir(run.run_dir / "tmp" / agent) / "uv-cache"
    words = [
        sys.executable,
        str(SCRIPTS / "agent-launcher.py"),
        "start",
        agent,
        "--role",
        AGENTS[agent],
        "--harness",
        harness,
        "--hub",
        str(run.checkout),
        "--harness-version",
        run.versions[harness],
        "--uv-cache-dir",
        str(cache),
        "--lane-tmp-dir",
        str(lane_tmp),
        "--pytest-workers",
        str(values["pytest_workers"]),
    ]
    # One word, so a printed command survives shells that drop empty arguments,
    # and an explicit "" must reach the launcher rather than be omitted (#603).
    words += [f"--workspace-setup={values['workspace_setup']}"]
    for key in ("model", "effort"):
        if values[f"{agent}_{key}"]:
            words += [f"--{key}", str(values[f"{agent}_{key}"])]
    if agent in values["allow_unsandboxed"]:
        words += ["--allow-unsandboxed"]
    if interactive:
        run.logs_dir.mkdir(parents=True, exist_ok=True)
        return [*words, "--launcher-log", str(run.logs_dir / f"{agent}.log"), "--interactive"]
    if values["max_resumes"] >= 0:
        words += ["--max-resumes", str(values["max_resumes"])]
    for key in FLOAT_KEYS:
        words += ["--" + key.replace("_", "-"), f"{values[key]:g}"]
    for key in ("warn_fast_exits", "max_fast_exits"):
        words += ["--" + key.replace("_", "-"), str(values[key])]
    return words


def start_agents(run: Run) -> None:
    for agent in AGENTS:
        words = launch_words(run, agent, interactive=False)
        # The launcher wraps its standard streams with this log's cross-process
        # lock, so a hand resume appending to the same file stays whole-line
        # safe on Windows as well as POSIX (#791).
        environment = operator_environment(run.checkout) | {
            log_append.RUN_LOG_ENV: str((run.logs_dir / f"{agent}.log").resolve())
        }
        # The log file is opened as UTF-8; name the same decoding on the Popen
        # so no locale default can apply if the stream is ever a pipe (#871).
        run.agents[agent] = subprocess.Popen(
            words,
            cwd=run.checkout,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=run.log_file(agent),
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        say(
            f"started {agent} ({AGENTS[agent]}, {harness_of(run.values, agent)}) "
            f"pid {run.agents[agent].pid}; log {run.logs_dir / (agent + '.log')}"
        )


def launcher_hint(run: Run, agent: str, command: str, *extra: str) -> str:
    words = [
        "uv",
        "run",
        "--locked",
        "--project",
        str(ROOT),
        "python",
        str(SCRIPTS / "agent-launcher.py"),
        command,
        agent,
        "--hub",
        str(run.checkout),
        *extra,
    ]
    return command_line(words)


def recorded_logs_dir(run: Run) -> Path | None:
    """The log directory this run's Denise settings record, when it has one (#791)."""

    if run.state_dir is None or not run.run_id:
        return None
    try:
        settings = load_joined_settings(Path(run.state_dir) / "runs" / run.run_id)
    except ValueError:
        return None
    raw = settings.get("logs_dir") if settings else None
    return Path(raw) if isinstance(raw, str) and raw else None


def resume_hint(run: Run, agent: str) -> str:
    extra = ["--allow-unsandboxed"] if agent in run.values["allow_unsandboxed"] else []
    if recorded_logs_dir(run) is None:
        # A hand resume appends to the run's log only when it can find the
        # directory the run recorded; name it explicitly when it cannot (#791).
        extra += ["--log-file", str(run.logs_dir / f"{agent}.log")]
    return launcher_hint(run, agent, "resume", *extra)


def check_sandbox_overrides(run: Run) -> None:
    """Run Linux sandbox preflight for overridden agents and warn loudly on failure (#554)."""

    if not sys.platform.startswith("linux"):
        return
    allowed = list(run.values["allow_unsandboxed"])
    if not allowed:
        return
    script = SCRIPTS / launcher_defaults.VERIFY_SANDBOXES_REL
    results: dict[str, str | None] = {}
    overrides: dict[str, tuple[str, str]] = {}
    for agent in allowed:
        harness = harness_of(run.values, agent)
        if harness not in launcher_defaults.SANDBOX_CHECK_HARNESSES:
            continue
        mode = "--codex" if harness == "codex" else "--claude"
        if mode not in results:
            try:
                done = subprocess.run(
                    [str(script), mode],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                results[mode] = str(exc)
            else:
                results[mode] = (
                    (done.stderr.strip() or done.stdout.strip() or f"exit {done.returncode}")
                    if done.returncode
                    else None
                )
        failure = results[mode]
        if failure is not None:
            overrides[agent] = (harness, failure)
        else:
            say(
                f"sandbox preflight passed for {agent} ({harness}); "
                "--allow-unsandboxed override was not needed"
            )
    run.sandbox_overrides = overrides
    if overrides:
        say(launcher_defaults.sandbox_override_warning(overrides))


def recorded_sandbox_overrides(
    run: Run, state_path: Path | None, run_id: str | None, workflow_id: str | None
) -> dict[str, tuple[str, str]]:
    """Overridden sandbox checks from startup or this run's session logs (#554)."""

    overrides = dict(run.sandbox_overrides)
    sessions = state_path / "sessions" if state_path is not None else None
    if sessions is None or not sessions.is_dir():
        return overrides
    for agent in AGENTS:
        path = sessions / f"{agent}.jsonl"
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("event") not in (
                "start",
                "resume",
                "manual_resume",
            ):
                continue
            if row.get("sandbox_check") != "overridden":
                continue
            row_run = row.get("run_id")
            row_workflow = row.get("workflow_id")
            if run_id or workflow_id:
                matched_run = bool(run_id and row_run == run_id)
                matched_workflow = bool(workflow_id and row_workflow == workflow_id)
                if not (matched_run or matched_workflow):
                    continue
            harness = str(row.get("harness") or harness_of(run.values, agent))
            failure = str(row.get("sandbox_check_failure") or "sandbox preflight failed")
            overrides[agent] = (harness, failure)
    return overrides


def supervise(run: Run) -> int:
    """Wait for every launcher; report each exit, with the resume command after a failure."""

    deadline = time.monotonic() + run.values["join_window_s"]
    joined: set[str] = set()
    previous = {
        row["name"]: (row.get("activity") or {}).get("instance")
        for row in run.status.get("agents", [])
        if isinstance(row, dict)
        and isinstance(row.get("activity") or {}, dict)
        and isinstance(row.get("name"), str)
    }
    prior_orchestrator = run.status.get("orchestrator")
    prior_session = (
        prior_orchestrator.get("session") if isinstance(prior_orchestrator, dict) else None
    )
    while len(joined) < len(run.agents):
        if run.hub is not None and run.hub.poll() is not None:
            break
        remaining = max(0.001, deadline - time.monotonic())
        read = hub_status(run.checkout, timeout_s=remaining)
        if run.hub is not None and run.hub.poll() is not None:
            break
        if read is not None:
            # An interrupt during startup still leaves stop_hub the newest rows.
            run.status = read
        status = read or {}
        orchestrator = status.get("orchestrator")
        if (
            isinstance(orchestrator, dict)
            and orchestrator.get("name") in run.agents
            and orchestrator.get("session") is not None
            and orchestrator["session"] != prior_session
        ):
            joined.add(orchestrator["name"])
        for row in status.get("agents", []):
            if not isinstance(row, dict) or row.get("name") not in run.agents:
                continue
            name = row["name"]
            activity = row.get("activity") or {}
            instance = activity.get("instance") if isinstance(activity, dict) else None
            if name not in previous or (instance is not None and instance != previous[name]):
                joined.add(name)
        for agent, process in run.agents.items():
            code = process.poll()
            if code:
                say(
                    f"startup failed: {agent}'s launcher exited with {code}; "
                    f"log {run.logs_dir / (agent + '.log')}"
                )
                stop_agents(run)
                return code
        if len(joined) == len(run.agents):
            break
        if time.monotonic() >= deadline:
            for agent in run.agents.keys() - joined:
                say(
                    f"startup failed: {agent} did not join within "
                    f"{run.values['join_window_s']:g}s; log {run.logs_dir / (agent + '.log')}"
                )
            stop_agents(run)
            return 1
        time.sleep(POLL_S)
    if len(joined) == len(run.agents):
        say("all agents joined")
        print_denise_hint(run)
    worst = 0
    pending = dict(run.agents)
    hub_exit_reported = False
    while pending:
        for agent, process in list(pending.items()):
            code = process.poll()
            if code is None:
                continue
            del pending[agent]
            say(f"{agent}'s launcher exited with {code}")
            if code:
                worst = worst or code
                say(
                    f"see {run.logs_dir / (agent + '.log')}; while the hub runs, resume with: "
                    + resume_hint(run, agent)
                )
        if pending and not hub_exit_reported and run.hub is not None and run.hub.poll() is not None:
            say(
                f"the hub exited with {run.hub.returncode}; launchers still running: "
                f"{', '.join(pending)}. Restart with `robomate up` in {run.checkout}, "
                "or press Ctrl-C to stop the launchers"
            )
            hub_exit_reported = True
        if pending:
            time.sleep(POLL_S)
    # The launchers this command started are not the only ones that matter: the
    # operator may have resumed one by hand under a new launcher (#491). Keep the
    # hub up until the run itself ends, so that recovery is never cut off.
    say("every launcher this command started has exited")
    wait_for_done(run)
    return worst


def run_finished(status: Mapping[str, Any] | None) -> bool:
    """Whether the workflow ended, or every agent of the live run was released."""

    workflow = (status or {}).get("workflow")
    if not isinstance(workflow, dict):
        return False
    if workflow.get("status") in ("done", "abandoned"):
        return True
    if workflow.get("status") not in ("active", "paused", "escalated"):
        # A queued run has not touched the agents yet: their rows may still be
        # released from an earlier run.
        return False
    agents = [row for row in (status or {}).get("agents", []) if isinstance(row, dict)]
    return bool(agents) and all(row.get("status") == "released" for row in agents)


def restarted_run_status(run: Run, status: dict[str, Any]) -> dict[str, Any] | None:
    """Identify the submitted run on the same durable hub after an owned process exits."""

    if not run.hub_id or not run.run_id or status.get("hub_id") != run.hub_id:
        return None
    workflow = status.get("workflow")
    if isinstance(workflow, dict) and workflow.get("run_id") == run.run_id:
        return status
    # The hub can advance to the next run before the next poll.
    previous = status.get("previous_run")
    if isinstance(previous, dict) and previous.get("run_id") == run.run_id:
        return status | {"workflow": previous | {"id": previous.get("workflow_id")}}
    return None


def wait_for_done(run: Run) -> None:
    """Wait for the run to end or its agents to be released."""

    if run.hub is None:
        say("waiting until the run is done on the reused hub (Ctrl-C leaves it running)")
    elif run.hub.poll() is None:
        say("waiting until the run is done (Ctrl-C stops the hub this command started)")

    unreadable = 0
    while True:
        # Read status after observing the exit so it cannot describe the old process.
        exit_code = run.hub.poll() if run.hub is not None else None
        status = hub_status(run.checkout)
        if exit_code is not None:
            if status is not None:
                status = restarted_run_status(run, status)
                if status is None and run.followed_restart:
                    say(
                        f"the restarted hub no longer reports run {run.run_id}. "
                        "Stopping this command."
                    )
                    return
            if not run.followed_restart:
                if status is None:
                    say(f"the hub exited with {exit_code}. No restart serving this run was found.")
                    return
                run.followed_restart = True
                say("waiting for the run on the restarted hub (Ctrl-C leaves it running)")
        if status is None:
            if run.hub is None or run.followed_restart:
                unreadable += 1
                if unreadable >= UNREADABLE_LIMIT:
                    kind = "restarted" if run.followed_restart else "reused"
                    say(
                        f"the {kind} hub at "
                        f"{run.checkout} did not answer {UNREADABLE_LIMIT} times in a row; "
                        "leaving it as it is and stopping this command"
                    )
                    return
        else:
            unreadable = 0
            # stop_hub reads this after an interrupt, when report never ran.
            run.status = status
            if run_finished(status):
                return
        time.sleep(5 * POLL_S)


def stop_agents(run: Run) -> None:
    """After an interrupt: the launchers stop their own harnesses on SIGTERM or Ctrl-C."""

    live = [process for process in run.agents.values() if process.poll() is None]
    if os.name != "nt":
        for process in live:
            process.terminate()
    deadline = time.monotonic() + AGENT_STOP_TIMEOUT_S
    for process in live:
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=AGENT_STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def warn_joined_workers_before_stop(run: Run) -> None:
    """Warn when stopping this hub leaves joined workers without one (#734).

    ``on_done: standby`` keeps worker rows joined after a run is done. Stopping
    the hub this command started strands a worker whose last-read status is
    ``idle`` or ``busy``: nobody serves its bridge or the next run. ``released``
    and ``lost`` rows no longer depend on the hub, and under ``on_done: release``
    the done transition releases every worker, so this stays silent there. The
    status is the last one this command read: ``supervise`` and ``wait_for_done``
    store theirs, and ``report`` refreshes it before a normal stop, so an
    interrupted wait also sees the newest rows. An idle row does not prove the
    harness still runs, but it is the case where the stop strands it.
    """

    workers = [
        row
        for row in (run.status or {}).get("agents") or []
        if isinstance(row, dict)
        and row.get("standing_role") != "orchestrator"
        and row.get("status") in ("idle", "busy")
    ]
    if not workers:
        return
    names = ", ".join(str(row.get("name")) for row in workers)
    verb = "is" if len(workers) == 1 else "are"
    say(
        f"warning: {names} {verb} still joined; stopping the hub this command started "
        "strands the worker(s). Under on_done: standby, start each agent fresh with the "
        "next run"
    )


def stop_hub(run: Run) -> None:
    """Stop only the hub this command started, with ``robomate down``."""

    if run.hub is None or run.hub.poll() is not None:
        return
    warn_joined_workers_before_stop(run)
    done = robomate(run.checkout, "down", check=False)
    if done.returncode != 0:
        say(f"robomate down failed: {done.stderr.strip() or done.stdout.strip()}")
    try:
        run.hub.wait(timeout=HUB_STOP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        run.hub.terminate()
        run.hub.wait(timeout=HUB_STOP_TIMEOUT_S)
    say(f"hub {run.name} stopped (exit {run.hub.returncode}); `robomate up` in {run.checkout}")


def persist_denise_settings(run: Run, state_dir: Path | None = None) -> Path | None:
    """Persist Denise's effective settings and this run's log directory inside the run."""

    target_state = state_dir or run.state_dir
    if target_state is None or not run.run_id:
        return None
    doctor = denise(run.values)
    return write_joined_settings(
        target_state / "runs" / run.run_id,
        doctor,
        clean_login=bool(run.values["denise_clean_login"]),
        no_warning_on_shared_credentials=bool(
            run.values["denise_no_warning_on_shared_credentials"]
        ),
        logs_dir=run.logs_dir,
    )


def print_denise_hint(
    run: Run, *, run_id: str | None = None, state_dir: Path | None = None
) -> None:
    """Print the ready-made Denise consultation command (or skip notice)."""

    effective_run_id = run_id or run.run_id
    effective_state = state_dir or run.state_dir
    doctor = denise(run.values)
    if doctor["status"] != "ready":
        say(f"Denise skipped: {doctor['skip_reason']}")
        return
    if not effective_run_id:
        return
    if note := doctor.get("effort_note"):
        say(note)
    words = [
        "uv",
        "run",
        "--locked",
        "--project",
        str(ROOT),
        "python",
        str(SCRIPTS / "agent-launcher.py"),
        "doctor",
        "--hub",
        str(run.checkout),
    ]
    persisted = (
        effective_state is not None
        and joined_settings_path(effective_state / "runs" / str(effective_run_id)).is_file()
    )
    if persisted:
        assert effective_state is not None
        runs_root = effective_state / "runs"
        other_runs = (
            [
                path.name
                for path in runs_root.iterdir()
                if path.name != str(effective_run_id) and (path / "manifest.json").is_file()
            ]
            if runs_root.is_dir()
            else []
        )
        if other_runs:
            words += ["--run", str(effective_run_id)]
    else:
        words += ["--run", str(effective_run_id), "--harness", doctor["harness"]]
        for key in ("model", "effort"):
            if doctor[key]:
                words += [f"--{key}", doctor[key]]
        if run.values["denise_clean_login"]:
            words += ["--clean-login"]
        if run.values["denise_no_warning_on_shared_credentials"]:
            words += ["--no-warning-on-shared-credentials"]
    say("consult Denise about this run with: " + command_line(words))


def report(run: Run) -> bool:
    """The run's final state, where its closeout reports are, and how to consult Denise."""

    fresh = hub_status(run.checkout)
    if fresh is not None and run.hub_id and run.hub is not None and run.hub.poll() is not None:
        fresh = restarted_run_status(run, fresh)
    status = fresh or run.status
    run.status = status
    workflow = status.get("workflow") if isinstance(status, dict) else None
    done = isinstance(workflow, dict) and workflow.get("status") == "done"
    run_id = (workflow or {}).get("run_id") if isinstance(workflow, dict) else None
    run_id = run_id or run.run_id
    if isinstance(workflow, dict):
        say(f"run {run_id}: workflow {workflow.get('status')}")
    if run.values["lane_tmp_root"] and run_id:
        say(
            f"lane tmp directories: {Path(str(run.values['lane_tmp_root'])) / str(run_id)} "
            "(outside the run directory; `robomate clean` removes it after the run)"
        )
    state = status.get("state_dir") if isinstance(status, dict) else None
    state_path = Path(str(state)) if state else run.state_dir
    workflow_id = (workflow or {}).get("id") if isinstance(workflow, dict) else None
    overrides = recorded_sandbox_overrides(
        run,
        state_path,
        str(run_id) if run_id else None,
        str(workflow_id) if workflow_id else None,
    )
    if overrides:
        say(launcher_defaults.sandbox_override_warning(overrides))
    if state_path and run_id:
        closeout = state_path / "runs" / str(run_id) / "closeout"
        if closeout.is_dir():
            say(f"closeout reports: {closeout}")
    for agent in AGENTS:
        say(f"ask {agent} about this run with: " + launcher_hint(run, agent, "ask"))
    print_denise_hint(run, run_id=str(run_id) if run_id else None, state_dir=state_path)
    return done


def review_after_shutdown(run: Run) -> None:
    """Run the offline launcher in the foreground and surface its report and refusal text."""

    interactive = run.values["post_run_mode"] == "interactive"
    args = ["post-run", "--hub", str(run.checkout)]
    if run.run_id:
        args += ["--run", run.run_id]
    if run.values["post_run_allow_unsandboxed"]:
        args.append("--allow-unsandboxed")
    for option in (
        "agent",
        "harness",
        "model",
        "effort",
        "prompt_file",
        "lessons_issue",
        "nits_issue",
        "live_validation_issue",
        "timeout_s",
    ):
        if value := run.values[f"post_run_{option}"]:
            args.append(f"--{option.replace('_', '-')}={value}")
    wait_s = float(run.values["post_run_launcher_wait_s"])
    args.append(f"--launcher-wait-s={wait_s!r}")
    script = str(SCRIPTS / "agent-launcher.py")
    write_launch_script(
        run,
        "post-run",
        [sys.executable, script, *args],
        f"retry the post-run review for run {run.run_id or '(unset)'}",
    )
    retry = launch_script_invocation(run, "post-run")
    workflow = run.status.get("workflow")
    if not run.run_id:
        say("post-run skipped because the submitted run ID is unavailable")
    elif run.followed_restart:
        say("post-run skipped because the restarted hub is operator-owned. Retry after shutdown.")
    elif run.hub is None:
        say("post-run skipped because this command reused the hub; retry after shutdown")
    elif (
        isinstance(workflow, dict)
        and workflow.get("run_id") == run.run_id
        and workflow.get("status") == "escalated"
    ):
        say("post-run skipped because the workflow is escalated; retry once it ends")
    elif (
        isinstance(workflow, dict)
        and workflow.get("run_id") not in (None, run.run_id)
        and workflow.get("status") not in ("done", "abandoned")
    ):
        say("post-run skipped because another workflow was pending at shutdown")
    else:
        # The launcher checks the selected run's manifest and any standby locks.
        say(f"starting post-run review for {run.run_id}")
        if wait_s > 0:
            say(f"post-run will wait up to {wait_s!r} s for the agent launchers to exit")
        try:
            result = subprocess.run(
                [sys.executable, script, *args],
                cwd=run.checkout,
                env=operator_environment(run.checkout),
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except OSError as exc:
            say(f"could not start post-run: {exc}")
        except KeyboardInterrupt:
            say("post-run interrupted")
        else:
            if result.returncode == 0:
                if interactive:
                    follow_up_after_shutdown(run)
                return
            say(f"post-run exited with {result.returncode}")
    say("retry post-run with " + retry)


def follow_up_after_shutdown(run: Run) -> None:
    """Open the review's conversation in this terminal; Ctrl-C keeps the saved report."""

    args = ["ask", "post-run", "--hub", str(run.checkout), "--run", str(run.run_id)]
    script = str(SCRIPTS / "agent-launcher.py")
    write_launch_script(
        run,
        "follow-up",
        [sys.executable, script, *args],
        f"reopen the post-run review follow-up for run {run.run_id}",
    )
    reopen = launch_script_invocation(run, "follow-up")
    say("opening the post-run review follow-up in this terminal; Ctrl-C leaves the report saved")
    try:
        result = subprocess.run(
            [sys.executable, script, *args],
            cwd=run.checkout,
            env=operator_environment(run.checkout),
            check=False,
        )
    except OSError as exc:
        say(f"could not start the follow-up: {exc}")
    except KeyboardInterrupt:
        say("follow-up interrupted; the post-run report is saved")
    else:
        if result.returncode == 0:
            return
        say(f"follow-up exited with {result.returncode}")
    say("reopen the follow-up with " + reopen)


def start(values: dict[str, Any], policy: dict[str, Any]) -> int:
    validate(values, policy, starting=True)
    preflight_issue(values)
    run_dir = Path(values["run_dir"])
    name = hub_name(values)
    run = Run(values, policy, run_dir, run_dir / name, name)
    if not values["lane_tmp_root"]:
        # A lane tmp root needs the run id, so that check runs after submit, before agents.
        check_lane_tmp(values)
    else:
        # The root itself is checkable now; its per-run directories need the run id.
        check_lane_tmp_root(Path(values["lane_tmp_root"]))
    harnesses = {harness_of(values, agent) for agent in AGENTS}
    for harness in sorted(harnesses):
        check_mcp_entry(
            harness,
            mode=launch_mode(harness, interactive=False) if values["auto_start"] else None,
        )
    run.versions = probe_versions(values)
    run_dir.mkdir(parents=True, exist_ok=True)
    previous = signal.getsignal(signal.SIGTERM)

    def terminated(*_: object) -> None:
        raise Interrupted()

    if os.name != "nt":
        signal.signal(signal.SIGTERM, terminated)
    code = 1
    interrupted = False
    try:
        ensure_checkout(values, run.checkout)
        status = start_hub(run)
        run.hub_id = str(status.get("hub_id") or "")
        refuse_live_run(status)
        for agent in AGENTS:
            path = robomate(run.checkout, "workspace", agent).stdout.strip().splitlines()[-1]
            say(f"{agent}'s worktree: {path}")
        submit(run, status)
        run.status = hub_status(run.checkout) or status
        workflow = run.status.get("workflow") if isinstance(run.status, dict) else None
        if not run.run_id and isinstance(workflow, dict) and workflow.get("run_id"):
            run.run_id = str(workflow["run_id"])
        state = run.status.get("state_dir") if isinstance(run.status, dict) else None
        if state:
            run.state_dir = Path(str(state))
        prepare_lane_tmp(run)
        persist_denise_settings(run)
        check_sandbox_overrides(run)
        if values["auto_start"]:
            start_agents(run)
            code = supervise(run)
        else:
            say("auto_start = false: start each agent in its own terminal with:")
            for agent in AGENTS:
                write_launch_script(
                    run,
                    agent,
                    launch_words(run, agent, interactive=True),
                    f"start {agent} ({AGENTS[agent]}) interactively in {run.checkout}",
                )
                print("  " + launch_script_invocation(run, agent), flush=True)
            print_denise_hint(run)
            wait_for_done(run)
            code = 0
        done = report(run)
        if code == 0 and not done:
            code = 1
    except (Interrupted, KeyboardInterrupt):
        if run.followed_restart:
            say("interrupted, leaving the restarted hub running")
        else:
            say("interrupted; stopping the agents and the hub this command started")
        code = launcher_defaults.EXIT_INTERRUPTED
        interrupted = True
    finally:
        try:
            # A no-op once every launcher has exited; after an interrupt or an
            # error it stops the ones still running before their hub goes.
            stop_agents(run)
            stop_hub(run)
        finally:
            for stream in run.logs:
                stream.close()
            if os.name != "nt":
                signal.signal(signal.SIGTERM, previous)
    if not interrupted and values["post_run_mode"] in ("auto", "interactive"):
        review_after_shutdown(run)
    return code


def main(argv: list[str] | None = None) -> int:
    cli = parser()
    arguments = sys.argv[1:] if argv is None else argv
    if any(arg == "--roadmap" or arg.startswith("--roadmap=") for arg in arguments):
        cli.error("--roadmap was renamed to --reservations")
    args = cli.parse_args(arguments)
    try:
        if args.generate_default_config:
            write_config(args.generate_default_config, DEFAULTS, {})
            return 0
        values, policy = settings(args)
        if args.generate_config:
            write_config(args.generate_config, values, policy)
            return 0
        return start(values, policy)
    except (
        OSError,
        ValueError,
        RuntimeError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ) as exc:
        print(f"start-run: error: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
