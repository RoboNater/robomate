#!/usr/bin/env python3
"""Start, resume or ask a joined agent, without generated configs (M2 Step 10, #247).

The launcher is optional. You can also start each harness in its own worktree
and send its join line (spec §2, §9.4).
Run it from the hub's checkout (or name the hub with ``--hub``)::

    uv run --project <robomate checkout> python scripts/agent-launcher.py start bob \\
        --role implementer --harness claude-code [--model M] [--effort E] [--interactive]
    uv run --project <robomate checkout> python scripts/agent-launcher.py resume bob \\
        [--model M] [--effort E]
    uv run --project <robomate checkout> python scripts/agent-launcher.py stop bob
    uv run --project <robomate checkout> python scripts/agent-launcher.py ask bob
    uv run --project <robomate checkout> python scripts/agent-launcher.py ask post-run \\
        [--hub <hub>] [--run <run_id>]
    uv run --project <robomate checkout> python scripts/agent-launcher.py doctor \\
        [--hub <hub>] [--run <run_id>] [--harness <harness>]
    uv run --project <robomate checkout> python scripts/agent-launcher.py post-run \\
        [--hub <hub>] [--run <run_id>] [--agent charlie|alice|bob|fresh]

For ``doctor``, ``--hub``, ``--run`` and ``--harness`` are optional: from inside
``<state>/runs/<id>/`` both the hub and run come from that path (conflicting
explicit flags are refused); otherwise ``--run`` defaults to the hub's only run
or its only unfinished run; ``--harness``, ``--model``, ``--effort`` and
``--clean-login`` take explicit flags, then the run's saved Denise settings
(``runs/<id>/denise/settings.json``), or refuse naming ``--harness``.

``start`` finds the agent's worktree with ``robomate workspace <agent>``, starts
the harness there with a first prompt naming the join, next step, and turn rule,
passes the harness's sandbox grants as flags, and resumes
the same conversation with a fixed continuation and #158 backoff until the
workflow ends or the worker is released, warning and then stopping after
too many consecutive long failing runs (#169). Nothing is rendered: the harness
finds the hub through its static ``robomate mcp`` entry, pinned to this hub's
``hub_id`` through ``ROBOMATE_HUB_ID`` in the child environment (#511), so the
bridge never attaches by guessing from the worktree's binding. Each launch,
exit, wait and stop is a JSON line, with the hub's
``run_id``, in ``sessions/<agent>.jsonl`` in the hub's state directory: the
operator's data, which agents never read. A remote host passes ``--hub-url``,
``--token-file``, ``--sessions-dir`` and the ``--workdir`` that ``robomate
workspace <agent> --clone`` printed there.

``resume`` takes the harness, role and worktree from that log, applies the
guards of ``agent-recovery`` (predecessor stopped and detached, same hub,
workflow taken from the hub with #223's evidence when the log predates it),
and resumes the saved conversation with a fixed continuation whose join
instruction matches that conversation: no recorded join sends the plain join
line, while a recorded join sends a bounded ``join(..., takeover=true)`` for
its own seat only (#512). Optional ``--model`` and ``--effort`` switch the
model or reasoning effort on the same harness while keeping the saved
conversation, updating both the harness flags and the bridge's ``HUB_MODEL`` /
``HUB_EFFORT`` / ``HUB_PROVIDER`` environment and recording the new values on
the ``resume`` / ``manual_resume`` row so a later plain ``resume`` keeps them
(#263). A running supervisor checks the hub and session log before every
automatic resume and stops instead of reverting if a switch is observed.
A headless resume also appends its whole-line output
to the run's recorded ``logs/<agent>.log`` beside the terminal, warning and
continuing if that file cannot be opened or written; ``--log-file`` names the
file only when the run recorded no log directory (#791). ``stop`` is local
process control: it stops an
attached launcher with SIGTERM and waits for its ``stop`` row, or else stops
the recorded harness of an interrupted launcher and writes its ``exit`` row,
leaving hub, workflow and agent state untouched (#534). When that launch's own
bridge telemetry records a successful join, it writes the launch's ``joined``
row before the ``exit`` row, so a following resume keeps the takeover
continuation (#571). ``ask`` opens a saved
conversation interactively with its hub tools disabled; it needs no hub.
``--interactive`` (#222) starts or resumes without automatic resume and still
records the session. Interactive harness output stays attached to the terminal.
On ``start``, ``--launcher-log`` appends launcher diagnostics alongside it.
``ask post-run`` reopens the conversation a run's
post-run review recorded, through the same hub-free path (#913).
``doctor`` is Denise's optional entry, separate from all of this: it reads the
selected run locally, works with the hub stopped, and never joins.
``post-run`` uses the same local run selection to write a headless review after
the workflow ends. ``--launcher-wait-s`` waits for the team launchers' locks
to clear before it refuses (default 0: refuse at once), polling every ~2 s and
printing the agents still holding a lock on the first poll and about every
15 s. It prints the report path, and returns 124 at its time limit.

Supervision is per workflow (#465, M3 Step 6): the launcher pins the workflow
it first sees (never an earlier done one), follows it through terminal state
and release, then stops with a message naming a fresh ``start`` for the next
run. The hub's ``on_done: standby`` and a queued run keep agent rows; they do
not extend supervision, and a standby conversation that is still live when the
next run activates is stopped before its fresh launcher starts. A ``resume``
continues only the same saved workflow
and refuses a different hub or workflow, and a fresh ``start`` begins a new
conversation, so no earlier run's conversation, task or kickoff is adopted.
M3 keeps this a script: there is no ``robomate supervisor`` subcommand and no
persistent standby supervision across workflows. The per-harness interactive
start/resume, exact-ID capture and hub-free ask contract is ``ADAPTERS`` in
this script, rendered for the operator in
``docs/development/agent-recovery.md#adapter-matrix``. Use ``robomate status``
for the operator's "not listening" hint and its ``Continue.`` or
exact-session-resume remedy.

Every start and resume gives the harness, and so its ``robomate mcp`` bridge,
the agent's declared identity (#402): ``HUB_HARNESS``, ``HUB_HARNESS_VERSION``
(``--harness-version``, the CLI's own ``--version``), ``HUB_PROVIDER`` (from the
model, as ``run_common.resolve_provider``), ``HUB_MODEL`` and ``HUB_EFFORT``.
Codex forwards no variable to an MCP server unless told, so a Codex launch also
names them in ``-c mcp_servers.robomate.env.*``. Every start and resume also
pins ``ROBOMATE_HUB_ID`` (and, on a remote host, ``ROBOMATE_HUB_URL`` and the
``ROBOMATE_TOKEN_FILE`` path) the same way for Codex; no token value goes on
argv. ``--uv-cache-dir`` gives the
agent an isolated ``UV_CACHE_DIR`` (#285), created private on POSIX and granted to the
sandbox, and ``--pytest-workers`` its ``PYTEST_XDIST_AUTO_NUM_WORKERS`` (0 clears
an inherited one). The launch rows record them, so ``resume`` applies them again.
``start-run.py`` (#268) starts every agent of a scripted run this way.

Exit codes: 0 done or released; 1 resumes spent;
2 usage; 3 hub unreadable; 4 nothing safe to resume (and ``stop``: a recorded
process it will not guess about, or a stop it cannot confirm); 5 paused; 130
interrupted. An interactive or ask session returns the harness's own exit code.
The supervised 0 is the hub's terminal outcome, not the harness's: the
harness's own exit code stays on its ``exit`` row and, at that terminal stop,
is repeated as ``harness_exit_code`` on the ``stop`` row (with ``harness_reason``
when the harness left one), so a nonzero harness exit after a release is
preserved beside the release instead of reading as the launcher failing (#1069).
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
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from string import Template
from typing import Any, BinaryIO, TextIO
from urllib.parse import quote, urlsplit

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
sys.path.insert(0, str(ROOT / "internal"))
import denise  # noqa: E402
import doctor_auth  # noqa: E402
import launcher_common as common  # noqa: E402
import log_append  # noqa: E402
from agent_hub_common import doctor_cleanup  # noqa: E402
from agent_hub_common.agent_dirs import agent_dir_mode  # noqa: E402
from agent_hub_common.discovery import HUB_ID_ENV, LocalHub, validate_agent_name  # noqa: E402
from agent_interactive import split_arguments  # noqa: E402
from agent_recovery import (  # noqa: E402
    agent_lock,
    launcher_attached,
    lock_holder_pid,
    prepare,
    process_alive,
    process_name,
)
from agent_sessions import conversation as saved_conversation  # noqa: E402
from agent_sessions import exact_id  # noqa: E402
from agent_worker import WorkerLauncher, WorkerReader  # noqa: E402
from mcp_preflight import check as check_mcp_entry  # noqa: E402
from run_common import (  # noqa: E402
    agy_mcp_path,
    bridge_identity_env,
    launch_mode,
    resolve_provider,
)

ROLES = ("orchestrator", "implementer", "reviewer", "worker")
LAUNCH_EVENTS = ("start", "resume", "manual_resume")
PROGRAMS: dict[str, list[str]] = {
    "claude-code": ["claude"],
    "codex": ["codex"],
    "opencode": ["opencode"],
    "antigravity": ["agy"],
    "devin": ["devin"],
}
#: The run's permission flags (#335).
RUN_PERMISSIONS = {
    "claude-code": ["--permission-mode", "auto"],
    "codex": ["--approve-for-me"],
    "opencode": ["--auto"],
    "antigravity": ["--dangerously-skip-permissions"],
    "devin": ["--permission-mode", "dangerous", "--respect-workspace-trust=false"],
}
#: ``--safe-mode``: prompting defaults instead of the run's permissions.
SAFE_PERMISSIONS = {"codex": ["-a", "on-request"]}
#: Harnesses whose hub tools a flag or variable can switch off for ``ask``.
ASK_HARNESSES = ("claude-code", "codex", "opencode")
#: The joined launcher's per-harness adapter contract (#465, M3 Step 6).
#:
#: This table is the checked statement of what each adapter supports; the
#: tests compare it with the real code paths, and
#: docs/development/agent-recovery.md#adapter-matrix renders it for the
#: operator. A harness absent from ``PROMPTED_HARNESSES`` prints the join line
#: for the operator instead of passing it as the first prompt, and a missing
#: automatic capture always has the operator-supplied-ID remedy.
ADAPTERS: dict[str, dict[str, str]] = {
    "claude-code": {
        "interactive": "start and resume carry the join or continuation prompt",
        "capture": "the launcher chooses the exact UUID for a new conversation",
        "ask": "supported: --strict-mcp-config with no MCP config",
    },
    "codex": {
        "interactive": "start and resume carry the join or continuation prompt",
        "capture": "exact ID from this launch's new rollout under CODEX_HOME/sessions, "
        "else the operator-supplied ID",
        "ask": "supported: -c mcp_servers.robomate.enabled=false",
    },
    "opencode": {
        "interactive": "start and resume carry the join or continuation prompt",
        "capture": "no automatic capture; the operator supplies the exact ID "
        "(`opencode session list`)",
        "ask": "supported: the robomate MCP server is disabled in OPENCODE_CONFIG_CONTENT",
    },
    "antigravity": {
        "interactive": "start prints the join line for the operator; resume opens the exact "
        "conversation",
        "capture": "no automatic capture; the operator supplies the exact ID from the "
        "harness's session list",
        "ask": "refused: no tested per-launch switch disables the effective robomate MCP entry",
    },
    "devin": {
        "interactive": "start prints the join line for the operator; resume opens the exact "
        "conversation",
        "capture": "exact ID of the one session this launch adds to `devin list` for the "
        "worktree, or a headless launch's ATIF export; else the operator-supplied ID",
        "ask": "refused: no tested per-launch switch disables the effective robomate MCP entry",
    },
}
#: Harnesses that accept the join or continuation as the first interactive prompt.
PROMPTED_HARNESSES = ("claude-code", "codex", "opencode")
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
POST_RUN_AGENTS = ("charlie", "alice", "bob")
POST_RUN_TIMEOUT_S = 3600.0
POST_RUN_TIMEOUT_EXIT = 124
#: How often ``post-run --launcher-wait-s`` polls launcher locks (#1024).
POST_RUN_LAUNCHER_POLL_S = 2.0
#: How often the waiting post-run reports the launchers still holding locks (#1024).
POST_RUN_LAUNCHER_PROGRESS_S = 15.0
#: The xdist budget a scripted run gives each agent (``pytest_workers``).
PYTEST_WORKERS = "PYTEST_XDIST_AUTO_NUM_WORKERS"
#: How long ``stop`` waits for a signalled launcher's stop row (#534).
STOP_WAIT_S = 30.0
STOP_POLL_S = 0.1
#: How long a terminated launcher's Windows byte-range lock may take to clear.
LOCK_SETTLE_S = 1.0

Programs = Mapping[str, list[str]]


class Usage(Exception):
    """A refusal before anything was launched; exit 2."""


def say(message: str) -> None:
    print(f"agent-launcher: {message}", file=sys.stderr, flush=True)


class RunLog:
    """Whole-line appends to a run's ``logs/<agent>.log`` beside the terminal (#791).

    Headless ``start-run.py`` launches redirect output to that file. A hand
    ``resume`` or ``start --launcher-log`` uses this append handle beside the
    terminal. ``log_append.LockedLog`` writes one whole line per acquisition of
    the same cross-process lock the redirected launcher uses.
    """

    def __init__(self, path: Path, log: log_append.LockedLog) -> None:
        self.path = path
        self._log: log_append.LockedLog | None = log
        self._lock = threading.Lock()

    @classmethod
    def open(cls, path: Path | None, agent: str) -> RunLog | None:
        """Open ``path`` for appending, or warn and return None when it cannot be opened.

        An existing file keeps its permissions: append mode never rewrites them,
        and a missing file is created as any ordinary append would create it.
        """

        if path is None:
            return None
        try:
            log = log_append.LockedLog(path)
        except (OSError, ValueError) as exc:
            say(
                f"warning: cannot append {agent}'s output to {path} ({exc}); it is shown on "
                "the terminal only"
            )
            return None
        return cls(path, log)

    def write(self, line: str) -> None:
        """Append one whole line; a write failure warns once and never fails the resume."""

        failure: Exception | None = None
        with self._lock:
            log = self._log
            if log is None:
                return
            try:
                log.append_line(line)
            except (OSError, ValueError) as exc:
                failure = exc
                self._log = None
        if failure is not None:
            with suppress(OSError):
                log.close()
            say(
                f"warning: appending to {self.path} failed ({failure}); the output is shown on "
                "the terminal only"
            )

    def close(self) -> None:
        with self._lock:
            log, self._log = self._log, None
        if log is not None:
            with suppress(OSError):
                log.close()


class RunLogTee:
    """A text stream that writes to the terminal and appends its whole lines to a run log."""

    def __init__(self, terminal: TextIO, run_log: RunLog) -> None:
        self.terminal = terminal
        self.run_log = run_log
        self.pending = ""
        # Re-entrant: a failed append warns through this same stderr stream.
        self._lock = threading.RLock()

    def write(self, text: str) -> int:
        self.terminal.write(text)
        with self._lock:
            self.pending += text
            while "\n" in self.pending:
                line, self.pending = self.pending.split("\n", 1)
                self.run_log.write(line + "\n")
        return len(text)

    def flush(self) -> None:
        self.terminal.flush()
        with self._lock:
            if self.pending:
                self.run_log.write(self.pending)
                self.pending = ""

    def __getattr__(self, name: str) -> Any:
        return getattr(self.terminal, name)


@contextmanager
def appended_output(run_log: RunLog | None) -> Iterator[None]:
    """Also append this launcher's stderr to ``run_log`` while it runs."""

    if run_log is None:
        yield
        return
    terminal = sys.stderr
    tee = RunLogTee(terminal, run_log)
    sys.stderr = tee
    try:
        yield
    finally:
        with suppress(OSError, UnicodeError, ValueError):
            tee.flush()
        sys.stderr = terminal
        run_log.close()


def command_line(words: Sequence[str]) -> str:
    """A command the operator can paste: PowerShell on Windows, POSIX shells elsewhere."""

    if os.name == "nt":
        return "& " + " ".join("'" + word.replace("'", "''") + "'" for word in words)
    return shlex.join(words)


def join_line(agent: str, role: str) -> str:
    line = f"Join robomate as {agent}, {role}."
    if role == "orchestrator":
        return (
            f"{line} Use the alice-orchestrator skill. {common.ORCHESTRATOR_KICKOFF} "
            f"{common.ORCHESTRATOR_TURN_RULE} {common.ORCHESTRATOR_HUB_BOUNDARY}"
        )
    return (
        f"{line} Then await your assignment with await_assignment without timeout_s. "
        f"{common.WORKER_TURN_RULE}"
    )


def continuation(agent: str, role: str, *, joined: bool) -> str:
    """The fixed text every automatic or manual resume sends (#146, #512): no state, no decision.

    ``joined`` says whether this conversation has a recorded successful join:
    only then does the launcher ask for a takeover, and only its own seat.
    """

    fixed = (
        "Your previous harness process exited before your work was done, and the launcher "
        "has resumed this same conversation. This message is a fixed continuation: it "
        "carries no operator decision, approval, or state. Your hub tools run in a new "
        "bridge process: "
    )
    if joined:
        head = fixed + (
            f'first call join(name="{agent}", role="{role}", takeover=true), which replaces '
            "only your previous session and grants no workflow authority. The hub refuses "
            "that takeover if another session's agent holds the seat: never take over a seat "
            "you did not hold, and if join fails with a refused takeover or a no-hub error, "
            "report blocked and wait for the operator. "
        )
    else:
        head = (
            f"Join robomate as {agent}, {role}. "
            + fixed
            + "No join from this conversation is recorded, so call that plain join rather "
            "than a takeover; never take over a seat you did not hold. If join fails with a "
            "discovery or mismatch error, report blocked and wait for the operator. "
        )
    if role == "orchestrator":
        return head + (
            f"{common.ORCHESTRATOR_KICKOFF} Reconcile using the returned orchestrator guide's On "
            "resume section. Keep an escalated or paused workflow as it is: escalation ends "
            "only through the operator's user_answered event. "
            f"{common.ORCHESTRATOR_RESUME_RULE} "
            f"{common.ORCHESTRATOR_TURN_RULE} {common.ORCHESTRATOR_HUB_BOUNDARY}"
        )
    if joined:
        return head + (
            "If the join response has a reattached_task, finish it and submit its result; if "
            "it has none, or the task failed or was canceled, drop it and return to "
            f"await_assignment without timeout_s. {common.WORKER_TURN_RULE}"
        )
    return head + (
        f"Then await your assignment with await_assignment without timeout_s. "
        f"{common.WORKER_TURN_RULE}"
    )


# -- where the hub, the log and the worktree are ------------------------------------


@dataclass(frozen=True)
class Place:
    url: str
    token_file: Path | None
    sessions: Path
    """The directory holding ``<agent>.jsonl``."""
    selector: str | None
    explicit: bool = False
    """Whether a joining child's bridge needs the URL and token file to find the hub:
    a remote host, or a hub named by ``ROBOMATE_HUB_URL``. A local hub is found
    through the worktree's binding instead."""
    checkout: Path | None = None
    hub_id: str | None = None
    """The hub this launch is pinned to (#511). A local hub's comes from its
    ``hub.json``; a remote host's is read from ``hub.info`` before launch."""


def locate(args: argparse.Namespace) -> Place:
    """The hub's URL and token file and the sessions directory, read locally."""

    remote = [args.hub_url, args.token_file]
    if any(remote):
        if not all(remote) or not args.sessions_dir:
            raise Usage("--hub-url, --token-file and --sessions-dir go together (a remote host)")
        if args.hub:
            raise Usage("--hub selects a local hub; --hub-url names a remote one, not both")
        return Place(
            args.hub_url.rstrip("/"),
            Path(args.token_file).resolve(),
            Path(args.sessions_dir),
            None,
            explicit=True,
        )
    from agent_hub_common.discovery import DiscoveryError, LocalHub, find_hub

    try:
        hub = find_hub(Path.cwd(), selector=args.hub)
    except DiscoveryError as exc:
        raise Usage(str(exc)) from None
    if isinstance(hub, LocalHub):
        sessions = Path(args.sessions_dir) if args.sessions_dir else hub.state_dir / "sessions"
        return Place(
            hub.url.rstrip("/"),
            hub.token_file,
            sessions,
            args.hub,
            checkout=hub.checkout,
            hub_id=hub.hub_id,
        )
    if not args.sessions_dir:
        raise Usage("a hub named by ROBOMATE_HUB_URL has no local state: add --sessions-dir")
    # An explicit/remote hub has no local record to read its id from; resolve it
    # from hub.info before launch (resolve_hub_id), refusing an unreadable hub.
    return Place(hub.url, hub.token_file, Path(args.sessions_dir), None, explicit=True)


def is_selection(name: str) -> bool:
    """The variables by which a bridge finds a hub explicitly (spec §4)."""
    return name in ("ROBOMATE_HUB_URL", HUB_ID_ENV) or name.startswith("ROBOMATE_TOKEN")


def cleared_environment() -> dict[str, str]:
    """This process's environment without an inherited hub selection."""
    return {
        key: value
        for key, value in os.environ.items()
        if not is_selection(key)
        and key != log_append.RUN_LOG_ENV
        and not key.startswith(("ROBOMATE_PERMISSION_", "ROBOMATE_LAUNCH_"))
    }


def hub_selection_env(place: Place) -> dict[str, str]:
    """The selection that pins a joining bridge to this hub (#511).

    Every child gets ``ROBOMATE_HUB_ID``; a remote host's bridge also gets the
    URL and the token-file path (never the token value). The id is not secret
    and survives a hub restart on a different port.
    """
    if not place.hub_id:
        raise Usage("the hub's id is unknown: the launcher cannot pin the joining bridge")
    values = {HUB_ID_ENV: place.hub_id}
    if place.explicit:
        if place.token_file is None:
            raise Usage("the hub's token file is unknown: name it with --token-file")
        values["ROBOMATE_HUB_URL"] = place.url
        values["ROBOMATE_TOKEN_FILE"] = str(place.token_file)
    return values


def hub_flags(harness: str, place: Place) -> list[str]:
    """Codex forwards no env unless named: pin the selected hub on argv too (#511)."""

    if harness != "codex":
        return []
    words: list[str] = []
    for key, value in hub_selection_env(place).items():
        words += ["-c", f"mcp_servers.robomate.env.{key}={json.dumps(value)}"]
    return words


def resolve_hub_id(place: Place, tools: Tools, agent: str, role: str) -> Place:
    """Give a remote/explicit place its hub id from hub.info, or refuse (#511).

    A local place already carries its id from hub.json. An explicit one has no
    local record, so read hub.info before launch; an unreadable hub is refused.
    """
    if place.hub_id:
        return place
    reader = make_reader(tools, place, agent, role)
    try:
        info = reader.call("hub.info")
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise Usage(f"cannot read the remote hub's id from hub.info: {exc}") from None
    hub_id = info.get("hub_id") if isinstance(info, dict) else None
    if not isinstance(hub_id, str) or not hub_id:
        raise Usage("the remote hub's hub.info names no hub_id")
    return replace(place, hub_id=hub_id)


def child_environment(place: Place, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """A joining child's environment: the selected hub, never an inherited one (#247 r1-3).

    A local hub's worktree binding names it, so any ambient selection is
    cleared and the pinned id re-added. A remote host's clone has no binding:
    its bridge gets the URL and token file the operator gave, and no
    ``ROBOMATE_TOKEN``, which would otherwise take precedence over the file.
    """
    forwarded: dict[str, str] = {}
    if place.checkout is not None:
        forwarded["ROBOMATE_LAUNCH_HUB_CHECKOUT"] = str(place.checkout)
    forwarded |= hub_selection_env(place)
    return cleared_environment() | forwarded | dict(extra or {})


@dataclass(frozen=True)
class Identity:
    """What a joined agent's launch exports beside its hub selection (#402, #285, #268).

    The bridge reads the declared identity from its environment, as the
    configured MCP entry needs; the harness's shell commands
    inherit the isolated uv cache and the xdist budget. Launch rows record
    the parts a later ``resume`` cannot derive, so it exports them again.
    """

    harness: str
    model: str = ""
    effort: str = ""
    version: str = ""
    uv_cache: Path | None = None
    pytest_workers: int | None = None
    lane_tmp: Path | None = None
    telemetry_log: Path | None = None
    """The bridge's own JSONL (#512): the launcher reads its join rows, and the
    bridge writes no other run data there."""
    workspace_setup: str = common.WORKSPACE_SETUP_AUTO
    mode: str = ""
    """The launch's real mode (#771); empty takes the harness's headless default."""

    def environment(self) -> dict[str, str]:
        provider = resolve_provider(self.harness, self.model)
        values = bridge_identity_env(
            self.harness, self.version, provider, self.model, self.effort, self.mode or None
        )
        if self.telemetry_log is not None:
            values["HUB_TELEMETRY_LOG"] = str(self.telemetry_log)
        if self.uv_cache is not None:
            values["UV_CACHE_DIR"] = str(self.uv_cache)
        if self.lane_tmp is not None:
            values.update({key: str(self.lane_tmp) for key in ("TMPDIR", "TEMP", "TMP")})
        if self.pytest_workers:
            values[PYTEST_WORKERS] = str(self.pytest_workers)
        return values

    def apply(self, environment: Mapping[str, str]) -> dict[str, str]:
        """``environment`` with this identity; ``pytest_workers`` 0 clears an inherited budget."""

        result = dict(environment) | self.environment()
        if self.pytest_workers == 0:
            result.pop(PYTEST_WORKERS, None)
        return result

    def bridge_flags(self) -> list[str]:
        """Codex starts MCP servers with a fixed environment allowlist: name the identity."""

        if self.harness != "codex":
            return []
        values = bridge_identity_env(
            self.harness,
            self.version,
            resolve_provider(self.harness, self.model),
            self.model,
            self.effort,
            self.mode or None,
        )
        if self.telemetry_log is not None:
            values["HUB_TELEMETRY_LOG"] = str(self.telemetry_log)
        words: list[str] = []
        for key, value in values.items():
            # A TOML string, so a version like 1.0 is never read as a number.
            words += ["-c", f"mcp_servers.robomate.env.{key}={json.dumps(value)}"]
        return words

    def row(self) -> dict[str, object]:
        return {
            "harness_version": self.version or None,
            "uv_cache_dir": str(self.uv_cache) if self.uv_cache is not None else None,
            "pytest_workers": self.pytest_workers,
            "lane_tmp_dir": str(self.lane_tmp) if self.lane_tmp is not None else None,
            "workspace_setup": self.workspace_setup,
        }

    def prepare(self) -> None:
        """Create the isolated uv cache and ensure the lane tmp root (#285, #769)."""

        if self.lane_tmp is not None:
            self.lane_tmp.mkdir(parents=True, mode=agent_dir_mode(), exist_ok=True)
        if self.uv_cache is None:
            return
        for directory in (self.uv_cache.parent, self.uv_cache):
            directory.mkdir(parents=True, mode=agent_dir_mode(), exist_ok=True)
        if os.name != "nt":
            self.uv_cache.chmod(0o700)


def saved_identity(saved: Mapping[str, Any], harness: str, model: str, effort: str) -> Identity:
    """The identity a launch row recorded, for ``resume`` (#268)."""

    cache = saved.get("uv_cache_dir")
    workers = saved.get("pytest_workers")
    version = saved.get("harness_version")
    lane_tmp = saved.get("lane_tmp_dir")
    setup = saved.get("workspace_setup")
    return Identity(
        harness,
        model,
        effort,
        version if isinstance(version, str) else "",
        Path(cache) if isinstance(cache, str) and cache else None,
        workers if type(workers) is int and workers >= 0 else None,
        Path(lane_tmp) if isinstance(lane_tmp, str) and lane_tmp else None,
        workspace_setup=setup if isinstance(setup, str) else common.WORKSPACE_SETUP_AUTO,
    )


def robomate_workspace(agent: str, selector: str | None) -> Path:
    """The agent's worktree, created ahead of join by the operator's ``robomate workspace``."""

    command = [sys.executable, "-m", "robomate", "workspace", agent]
    if selector:
        command += ["--hub", selector]
    done = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
    )
    lines = done.stdout.strip().splitlines()
    if done.returncode != 0 or not lines:
        raise Usage(f"robomate workspace {agent} failed: {done.stderr.strip() or done.stdout}")
    return Path(lines[-1].strip())


def git_text(workdir: Path, *words: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(workdir), *words],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def default_uv_cache() -> str | None:
    if os.environ.get("UV_CACHE_DIR"):
        return os.environ["UV_CACHE_DIR"]
    uv = shutil.which("uv")
    if uv is None:
        return None
    try:
        done = subprocess.run(
            [uv, "cache", "dir"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def default_gh_cache() -> str | None:
    """The cache directory ``gh`` resolves, or None when it cannot be named (#883).

    ``gh`` uses ``$XDG_CACHE_HOME/gh``, else ``%LocalAppData%\\GitHub CLI`` on
    Windows, else ``$HOME/.cache/gh``. Its last-resort ``<tempdir>/gh-cli-cache``
    is world-writable, so this returns None instead of granting that. A relative
    base is not a usable sandbox grant and is skipped the same way.
    """

    base: str | None = None
    name = "gh"
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        base = xdg
    elif sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            base, name = local, "GitHub CLI"
    if base is None:
        home = os.environ.get("USERPROFILE") if sys.platform == "win32" else os.environ.get("HOME")
        if home:
            base, name = str(Path(home) / ".cache"), "gh"
    if not base:
        return None
    path = Path(base) / name
    return str(path) if path.is_absolute() else None


def grant_directory(path: str | Path | None) -> str | None:
    """``path`` as a sandbox write grant, only when it is an existing directory (#953).

    ``grants()`` passes flags and creates no files. Codex's ``bwrap`` fails at
    startup when a ``writable_roots`` entry does not exist, so a missing path,
    a non-directory and an unreadable path are all omitted instead of granted.
    """

    if path is None:
        return None
    try:
        return str(path) if Path(path).is_dir() else None
    except OSError:
        return None


def prepare_cache_grant(path: str | Path | None) -> str | None:
    """Create a cache directory so ``grants()`` can grant it, or omit it (#953).

    A fresh host has neither ``gh``'s nor ``uv``'s cache directory. Creating
    them before launch keeps Codex's ``bwrap`` from receiving a nonexistent
    writable root, and lets the first ``gh`` or ``uv`` cache write work inside
    Claude Code's sandbox, whose cache parent is read-only. A path that is not
    a directory, or that cannot be created, is omitted so the launch proceeds
    without that cache grant.
    """

    if path is None:
        return None
    candidate = Path(path)
    try:
        if not candidate.is_dir():
            candidate.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return grant_directory(candidate)


def prepare_sandbox_caches(harness: str, uv_cache: Path | None) -> None:
    """Create the cache directories a real launch grants, before ``grants()`` (#953).

    ``grants()`` stays a pure flag builder; the launch paths call this first.
    An explicit per-agent ``uv_cache`` is prepared too, because the ask path
    reads it from a saved row rather than from ``Identity.prepare``.
    """

    if harness not in ("claude-code", "codex"):
        return
    prepare_cache_grant(uv_cache if uv_cache is not None else default_uv_cache())
    prepare_cache_grant(default_gh_cache())


def forge_hosts(workdir: Path) -> list[str]:
    origin = git_text(workdir, "remote", "get-url", "origin") or ""
    host = urlsplit(origin).hostname if "://" in origin else None
    if host is None and "@" in origin and ":" in origin:
        host = origin.split("@", 1)[1].split(":", 1)[0]
    if not host:
        return []
    return ["github.com", "api.github.com"] if host == "github.com" else [host]


def forge_sandbox_exclusions(workdir: Path) -> list[str]:
    """Claude Code command prefixes excluded from the sandbox for a non-GitHub forge.

    A co-located or corporate GitLab host resolves to loopback, link-local or
    one of the host's own addresses, which Claude Code's Linux sandbox refuses
    even when the host is in ``sandbox.network.allowedDomains`` (its SSRF
    guard, #974). ``robomate forge`` is the robomate-owned escape hatch: it
    validates the host and keeps ``--output`` inside the working directory, so
    excluding the narrow ``robomate forge*`` prefix leaves ``denyRead`` on the
    token directory in force for every sandboxed command and returns chained
    commands (``&&``, ``;``) to the sandbox. The measured match is a string
    prefix, so it also matches a top-level robomate subcommand whose name
    starts with ``forge``; today that is only the operator-only
    ``robomate forget``, which refuses to run with a launched agent's
    environment (#1034), and a CLI hygiene test guards new collisions. A
    GitHub origin (``github.com``) keeps its ordinary network grant, so no
    exclusion is added for it. Any other origin host may be self-hosted or
    co-located, so it gets the narrow exclusion (#404). A local-path or
    missing origin gets no exclusion, so an isolated smoke hub keeps its
    sandbox unchanged (#403).
    """

    hosts = forge_hosts(workdir)
    if not hosts or hosts[0] == "github.com":
        return []
    return ["robomate forge*"]


def grants(
    harness: str,
    workdir: Path,
    token_file: Path | None,
    uv_cache: Path | None = None,
    lane_tmp: Path | None = None,
) -> list[str]:
    """The measured Linux sandbox grants (docs/user-guide.md), as flags; no files.

    Claude Code: its sandbox with the forge hosts, unsandboxed commands
    forbidden (``allowUnsandboxedCommands=false``, so
    ``dangerouslyDisableSandbox`` cannot bypass the sandbox and reach host
    SSH keys, #936), a read-deny on the hub's token directory, writes to the
    uv and ``gh`` caches, and, for a non-GitHub origin host, the narrow
    ``robomate forge*`` excluded command (#974). Codex: workspace-write with
    network and the linked worktree's own git roots plus the uv and ``gh``
    caches, never the whole common directory. Other
    harnesses' grants are measured in M3 (§9.2): none here.
    An agent's own isolated ``uv_cache`` (#285) replaces the shared one and is
    also writable inside Claude Code's sandbox; without one both harnesses get
    the real ``uv cache dir``. ``lane_tmp`` (#796) is writable too, because it
    can now live outside the run directory. ``gh``'s cache is skipped when it
    cannot be resolved. Only existing directories are granted (#953): a launch
    path creates the cache directories with ``prepare_sandbox_caches`` first,
    because Codex's ``bwrap`` refuses a missing ``writable_roots`` entry.
    Windows grants are unmeasured (#883).
    """

    if harness == "claude-code":
        sandbox: dict[str, Any] = {
            "enabled": True,
            # #936: forbid the dangerouslyDisableSandbox bypass in every
            # profile built on grants() (worker, orchestrator, ask,
            # post-run), matching ask/post-run's own explicit setting.
            "allowUnsandboxedCommands": False,
            "network": {"allowedDomains": forge_hosts(workdir)},
        }
        exclusions = forge_sandbox_exclusions(workdir)
        if exclusions:
            sandbox["excludedCommands"] = exclusions
        if sys.platform.startswith("linux"):
            sandbox["failIfUnavailable"] = True
        filesystem: dict[str, list[str]] = {}
        if token_file is not None:
            filesystem["denyRead"] = [str(token_file.parent)]
        candidates = (
            lane_tmp,
            uv_cache,
            None if uv_cache is not None else default_uv_cache(),
            default_gh_cache(),
        )
        writable = [grant for grant in map(grant_directory, candidates) if grant is not None]
        if writable:
            filesystem["allowWrite"] = writable
        if filesystem:
            sandbox["filesystem"] = filesystem
        return ["--settings", json.dumps({"sandbox": sandbox}, separators=(",", ":"))]
    if harness != "codex":
        return []
    roots: list[str] = []
    git_dir = git_text(workdir, "rev-parse", "--absolute-git-dir")
    common_dir = git_text(workdir, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if git_dir and common_dir and Path(git_dir) != Path(common_dir):
        common_path = Path(common_dir)
        roots += [git_dir, *(str(common_path / leaf) for leaf in ("objects", "refs", "logs"))]
    cache = uv_cache if uv_cache is not None else default_uv_cache()
    roots += [
        grant
        for grant in (
            grant_directory(cache),
            grant_directory(default_gh_cache()),
            grant_directory(lane_tmp),
        )
        if grant is not None
    ]
    return [
        "-c",
        "sandbox_mode=workspace-write",
        "-c",
        "sandbox_workspace_write.network_access=true",
        "-c",
        "sandbox_workspace_write.writable_roots=" + json.dumps(roots),
    ]


def is_opencode_v2(
    program: list[str],
    environment: Mapping[str, str],
    workdir: Path | None = None,
) -> bool:
    """Return whether the installed OpenCode binary is 2.x.

    Always probes the installed binary rather than trusting a saved
    ``harness_version`` (which belongs to the session's original host state and
    is stale after an in-place 1.x -> 2.x upgrade).
    """
    from opencode_headless import detect_major_version

    return detect_major_version(program, environment, workdir) >= 2


def model_flags(
    harness: str, model: str, effort: str, *, interactive: bool, opencode_v2: bool = False
) -> list[str]:
    if harness == "opencode" and opencode_v2:
        # Interactive OpenCode 2.x rejects --model and --variant; OPENCODE_CONFIG_CONTENT
        # carries model#variant. Headless `opencode run` uses --model provider/model#variant.
        if interactive:
            return []
        if not model:
            if effort:
                common.say(
                    f"OpenCode 2.x requires --model to attach #{effort}; omitting effort {effort!r}"
                )
            return []
        spec = f"{model}#{effort}" if effort and "#" not in model else model
        return ["--model", spec]
    flags = ["--model", model] if model else []
    if not effort:
        return flags
    if harness == "codex":
        # -c parses TOML and falls back to the raw string: no quotes to lose on Windows.
        return [*flags, "-c", f"model_reasoning_effort={effort}"]
    if harness == "opencode":
        # Interactive opencode rejects --variant; the config variable carries it there.
        return flags if interactive else [*flags, "--variant", effort]
    if harness == "devin":
        raise Usage("devin has no reasoning-effort flag; omit --effort for a Devin agent")
    return [*flags, "--effort", effort]


def opencode_environment(
    effort: str, *, safe: bool, no_hub: bool = False, model: str = "", v2: bool = False
) -> dict[str, str]:
    content: dict[str, Any] = {}
    if v2:
        if no_hub:
            # OpenCode 2.x drops a partial mcp.servers.<name> override lacking type+command.
            content["mcp"] = {
                "servers": {"robomate": {"type": "local", "command": ["false"], "disabled": True}}
            }
        if model:
            content["model"] = f"{model}#{effort}" if effort and "#" not in model else model
        if safe:
            content["agents"] = {
                "build": {"permissions": [{"action": "*", "resource": "*", "effect": "ask"}]}
            }
        return {"OPENCODE_CONFIG_CONTENT": json.dumps(content)} if content else {}
    if no_hub:
        content["mcp"] = {"robomate": {"enabled": False}}
    if effort:
        content["agent"] = {"build": {"variant": effort}}
    if safe:
        content["permission"] = {"*": "ask", "external_directory": "ask"}
    return {"OPENCODE_CONFIG_CONTENT": json.dumps(content)} if content else {}


def permissions(harness: str, safe: bool) -> list[str]:
    return SAFE_PERMISSIONS.get(harness, []) if safe else RUN_PERMISSIONS[harness]


def headless_base(
    harness: str,
    program: list[str],
    flags: list[str],
    granted: list[str],
    extra: list[str],
    *,
    title: str,
    export: Path,
    opencode_v2: bool = False,
) -> list[str]:
    """The harness command without prompt or conversation words; the launcher adds them."""

    if harness == "codex":
        return [*program, "exec", "-C", ".", *RUN_PERMISSIONS[harness], *granted, *flags, *extra]
    if harness == "opencode":
        standalone = ["--standalone"] if opencode_v2 else []
        return [*program, "run", *standalone, *flags, "--title", title, *extra]
    if harness == "antigravity":
        return [*program, *flags, *RUN_PERMISSIONS[harness], *extra]
    if harness == "devin":
        # The ATIF export is where Devin's session ID is read back (#224).
        return [*program, *flags, *RUN_PERMISSIONS[harness], "--export", str(export), *extra]
    return [*program, *flags, *RUN_PERMISSIONS[harness], *granted, *extra]


def interactive_start(
    harness: str,
    program: list[str],
    flags: list[str],
    granted: list[str],
    perms: list[str],
    extra: list[str],
    *,
    prompt: str,
    session_id: str,
    opencode_v2: bool = False,
) -> tuple[list[str], bool]:
    """An interactive first launch, and whether ``prompt`` is already in it.

    AntiGravity and Devin document no initial-prompt word for an interactive
    session, so the operator types the line the launcher prints.
    """

    if harness == "claude-code":
        argv = [*program, *flags, *perms, *granted, "--session-id", session_id, *extra, prompt]
        return argv, True
    if harness == "codex":
        return [*program, "-C", ".", *perms, *granted, *flags, *extra, prompt], True
    if harness == "opencode":
        standalone = ["--standalone"] if opencode_v2 else []
        return [*program, *standalone, *perms, *flags, *extra, "--prompt", prompt], True
    return [*program, *flags, *perms, *extra], False


def interactive_resume(
    harness: str,
    program: list[str],
    flags: list[str],
    granted: list[str],
    perms: list[str],
    extra: list[str],
    conversation: str,
    *,
    ask: bool = False,
    fork: bool = False,
    opencode_v2: bool = False,
) -> list[str]:
    """Open ``conversation`` interactively; with ``ask`` its hub tools are off."""

    if harness == "claude-code":
        words = [*program, *flags, *perms, *granted]
        # No --mcp-config with --strict-mcp-config: no MCP server at all.
        words += ["--strict-mcp-config"] if ask else []
        words += ["--fork-session"] if fork else []
        return [*words, *extra, "--resume", conversation]
    if harness == "codex":
        words = [*program, "fork" if fork else "resume", *granted]
        words += ["-c", "mcp_servers.robomate.enabled=false"] if ask else []
        return [*words, *perms, *flags, *extra, conversation]
    if harness == "opencode":
        standalone = ["--standalone"] if opencode_v2 else []
        words = [*program, *standalone, *perms, *flags, *(["--fork"] if fork else [])]
        return [*words, *extra, "--session", conversation]
    if harness == "antigravity":
        return [*program, *flags, *perms, *extra, "--conversation", conversation]
    return [*program, *flags, *perms, *extra, "--resume", conversation]


# -- the session log ------------------------------------------------------------------


def log_path(sessions: Path, agent: str) -> Path:
    return sessions / f"{agent}.jsonl"


def bridge_telemetry(sessions: Path, agent: str) -> Path:
    """The bridge's own JSONL, beside the launch log (#512).

    The launcher reads it after each child to learn whether that child joined,
    and to stop on a refused takeover or an unbound bridge. It is always an
    absolute path, because the bridge refuses a relative ``HUB_TELEMETRY_LOG``.
    """

    return (sessions / f"{agent}-bridge.jsonl").resolve()


def telemetry_rows(path: Path, offset: int) -> list[dict[str, Any]]:
    """Rows appended to ``path`` after ``offset``; partial or malformed lines are skipped.

    Like ``agent_worker.released``: a line still being written, or one that is
    not a JSON object, is not evidence either way.
    """

    try:
        with path.open("rb") as stream:
            stream.seek(offset)
            data = stream.read()
    except FileNotFoundError:
        return []
    rows: list[dict[str, Any]] = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def saved_join(rows: list[dict[str, Any]], conversation: str | None) -> bool:
    """Whether ``conversation`` has a recorded successful join (#512)."""

    return conversation is not None and any(
        row.get("event") == "joined" and row.get("conversation_id") == conversation for row in rows
    )


def saved_rows(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            raise common.Stop(
                common.EXIT_CANNOT_RESUME,
                "session_log",
                f"Incomplete or corrupt session log {path}. Inspect it; do not start the "
                "agent again over it.",
            ) from None
        if isinstance(row, dict):
            rows.append(row)
    return rows


def saved_settings(path: Path, agent: str) -> dict[str, Any]:
    """The newest launch row's harness, role, model, effort and worktree."""

    for row in reversed(saved_rows(path)):
        if (
            row.get("event") in LAUNCH_EVENTS
            and row.get("agent") == agent
            and row.get("harness") in PROGRAMS
            and row.get("role") in ROLES
            and isinstance(row.get("workdir"), str)
        ):
            return row
    raise common.Stop(
        common.EXIT_CANNOT_RESUME,
        "no_session",
        f"No saved session for {agent} in {path}: nothing to resume, and the kickoff is never "
        f"replayed. Start the agent with agent-launcher.py start {agent} instead.",
    )


def recorded_logs_dir(sessions: Path, run_id: str) -> Path | None:
    """The log directory ``start-run.py`` recorded for ``run_id`` with Denise's settings.

    The run directory lives beside the hub's ``sessions/`` directory. Settings
    written before #791 have no ``logs_dir``: that is "none recorded", not an
    error, and no copy is made.
    """

    run_dir = sessions.parent / "runs" / run_id
    try:
        settings = denise.load_joined_settings(run_dir)
    except ValueError as exc:
        say(f"warning: cannot read {denise.joined_settings_path(run_dir)} ({exc})")
        return None
    raw = settings.get("logs_dir") if settings else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    return Path(raw).expanduser()


def resume_log_file(
    args: argparse.Namespace, place: Place, saved: Mapping[str, Any]
) -> Path | None:
    """Where a hand resume appends its output, or None to leave it on the terminal only.

    The directory the run's Denise settings record is preferred; ``--log-file``
    is the fallback when the run recorded none (it is also what start-run.py's
    resume hint prints in that case). Interactive resumes and ``ask`` are left
    out: their output is a terminal session, not line output (#791).
    """

    run_id = saved.get("run_id")
    recorded = (
        recorded_logs_dir(place.sessions, run_id)
        if isinstance(run_id, str) and _RUN_ID.fullmatch(run_id)
        else None
    )
    if recorded is not None:
        return recorded / f"{args.agent}.log"
    if args.log_file:
        return Path(args.log_file).expanduser().resolve()
    if isinstance(run_id, str) and run_id:
        say(
            f"no log directory is recorded for run {run_id}; {args.agent}'s output is shown on "
            "the terminal only (pass --log-file PATH to append it to a run log)"
        )
    else:
        say(
            f"this session records no run for {args.agent}, so no run log is known; its output "
            "is shown on the terminal only (pass --log-file PATH to append it to a run log)"
        )
    return None


def set_aside(path: Path, harness: str) -> None:
    """Keep an earlier harness's log beside the new one: recovery reads one harness per log."""

    rows = saved_rows(path)
    if not any(row.get("harness") not in (None, harness) for row in rows):
        return
    stem = path.with_suffix("")
    for number in range(1, 1000):
        target = stem.with_name(f"{stem.name}.{number}.jsonl")
        if not target.exists():
            path.rename(target)
            say(f"earlier log of another harness kept as {target}")
            return
    raise Usage(f"too many earlier logs beside {path}; move some aside")


# -- stopping by hand (#534) ----------------------------------------------------------


def live_rows(path: Path) -> list[dict[str, Any]]:
    """Complete rows for a log another process may be appending to; skip a partial line."""

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []
    rows: list[dict[str, Any]] = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def newest_launcher_pid(rows: list[dict[str, Any]]) -> int | None:
    """The launcher PID a launch row recorded, for a log or lock without one (#534)."""

    for row in reversed(rows):
        pid = row.get("launcher_pid")
        if row.get("event") in LAUNCH_EVENTS and isinstance(pid, int) and pid > 0:
            return pid
    return None


def report_events(events: list[str]) -> str:
    return ", ".join(events) if events else "none"


def stop_launcher(log: Path, agent: str, pid: int) -> int:
    """SIGTERM the attached launcher and wait, boundedly, for its stop row (#534)."""

    before = len(live_rows(log))
    if process_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError as exc:
            raise common.Stop(
                common.EXIT_CANNOT_RESUME,
                "stop_unidentified",
                f"Could not signal {agent}'s launcher pid {pid}: {exc}. Nothing was changed.",
            ) from None
    deadline = time.monotonic() + STOP_WAIT_S
    while time.monotonic() < deadline:
        new = live_rows(log)[before:]
        events = [str(row.get("event")) for row in new]
        if "stop" in events:
            say(f"stopped {agent}'s launcher pid {pid}; rows written: {report_events(events)}")
            return 0
        if not process_alive(pid):
            break
        time.sleep(STOP_POLL_S)
    if not process_alive(pid):
        # A hard stop writes no stop row: finish cleanup the way the orphan
        # path does, so a later resume still finds a recorded exit. Never do
        # that while the lock is still held by someone else.
        new = live_rows(log)[before:]
        if "stop" in [str(row.get("event")) for row in new]:
            say(f"stopped {agent}'s launcher pid {pid}")
            return 0
        if launcher_attached(log):
            holder = lock_holder_pid(log)
            if holder is not None and holder != pid:
                raise common.Stop(
                    common.EXIT_CANNOT_RESUME,
                    "stop_unconfirmed",
                    f"{agent}'s launcher lock is held by pid {holder}, not the recorded pid "
                    f"{pid}. Inspect that process; nothing else was changed.",
                )
            # A terminated holder's lock can take a moment to clear on Windows.
            deadline = time.monotonic() + LOCK_SETTLE_S
            while launcher_attached(log) and time.monotonic() < deadline:
                holder = lock_holder_pid(log)
                if holder is not None and holder != pid:
                    raise common.Stop(
                        common.EXIT_CANNOT_RESUME,
                        "stop_unconfirmed",
                        f"{agent}'s launcher lock is held by pid {holder}, not the recorded "
                        f"pid {pid}. Inspect that process; nothing else was changed.",
                    )
                time.sleep(STOP_POLL_S)
            if launcher_attached(log) and lock_holder_pid(log) != pid:
                # Still held by an unknown or different holder: never stop a
                # harness that may belong to the new holder (#534 r2-1).
                holder = lock_holder_pid(log)
                by = f" by pid {holder}" if holder is not None else ""
                raise common.Stop(
                    common.EXIT_CANNOT_RESUME,
                    "stop_unconfirmed",
                    f"{agent}'s launcher pid {pid} is gone, but its lock is still held{by}. "
                    "Inspect that process; nothing else was changed.",
                )
        say(f"{agent}'s launcher pid {pid} exited without a stop row")
        return stop_orphaned(log, agent)
    raise common.Stop(
        common.EXIT_CANNOT_RESUME,
        "stop_unconfirmed",
        f"Sent SIGTERM to {agent}'s launcher pid {pid}, but no stop row appeared within "
        f"{STOP_WAIT_S:g} s. Inspect that process; nothing else was changed.",
    )


def terminate_recorded_group(agent: str, pid: int, launch: Mapping[str, Any]) -> bool:
    """Stop the verified private group, including when its leader exits during inspection."""

    marker = launch.get("group_marker")
    try:
        identity = common.posix_process_identity(pid)
        if process_alive(pid) and check_recorded_process(agent, pid, launch.get("process")):
            expected = launch.get("process_start")
            if identity is None or (
                "process_start" in launch
                and (expected is None or common.boot_scoped_identity(identity) != expected)
            ):
                return not process_alive(pid) and common.signal_orphan_group(pid, marker)
            if common.in_harness_group(pid, pid):
                # Capture descendants that moved groups before their leader
                # exits and reparents them (#879).
                descendants = common.collect_descendants(pid)
                if common.posix_process_identity(pid) == identity and common.in_harness_group(
                    pid, pid
                ):
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    else:
                        descendants_gone = common.terminate_descendants(
                            descendants, root_pid=pid, root_identity=identity
                        )
                        return descendants_gone and common.wait_descendants_gone({pid: identity})
        return not process_alive(pid) and common.signal_orphan_group(pid, marker)
    except OSError as exc:
        say(f"could not signal harness process group {pid}: {exc}")
        return False


def terminate_recorded(pid: int) -> bool:
    """Stop a verified PID from a legacy launch row without a job or group."""

    descendants: dict[int, str] = {}
    leader_identity: str | None = None
    try:
        if os.name == "nt":
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=common.CHILD_KILL_AFTER_S,
                check=False,
            )
            if result.returncode != 0:
                return False
        else:
            leader_identity = common.posix_process_identity(pid)
            descendants = common.collect_descendants(pid)
            os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except (OSError, subprocess.TimeoutExpired) as exc:
        say(f"could not signal harness pid {pid}: {exc}")
        return False
    deadline = time.monotonic() + common.CHILD_KILL_AFTER_S
    while time.monotonic() < deadline:
        if not process_alive(pid):
            return common.terminate_descendants(
                descendants, root_pid=pid, root_identity=leader_identity
            )
        time.sleep(STOP_POLL_S)
    if os.name == "nt":
        return not process_alive(pid)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        descendants_gone = common.terminate_descendants(
            descendants, root_pid=pid, root_identity=leader_identity
        )
        return descendants_gone and not process_alive(pid)
    descendants_gone = common.terminate_descendants(
        descendants, root_pid=pid, root_identity=leader_identity
    )
    deadline = time.monotonic() + common.CHILD_KILL_AFTER_S
    while time.monotonic() < deadline:
        if not process_alive(pid):
            return descendants_gone
        time.sleep(STOP_POLL_S)
    return descendants_gone and not process_alive(pid)


def launch_conversation(rows: Sequence[Mapping[str, Any]], last: int) -> str | None:
    """The conversation the launch at ``last`` recorded, from that launch's own rows (#571).

    A start of a harness that prints its conversation ID records it after the
    launch row; the launcher's own ``joined`` row then named that conversation.
    """

    for index in range(last, len(rows)):
        if index != last and rows[index].get("event") in LAUNCH_EVENTS:
            break
        conversation = rows[index].get("conversation_id")
        if isinstance(conversation, str) and conversation:
            return conversation
    return None


def launch_joined(log: Path, agent: str, launch: Mapping[str, Any]) -> bool:
    """Whether this launch's own bridge telemetry records a successful join (#571).

    Launch rows record where that child's bridge telemetry starts. An older row
    without that offset gets no ``joined`` row: its rows cannot be told apart
    from another launch's, so they are never scanned.
    """

    offset = launch.get("telemetry_offset")
    if not isinstance(offset, int) or offset < 0:
        return False
    return any(
        row.get("event") == "tool_call"
        and row.get("tool") == "join"
        and row.get("phase") == "success"
        for row in telemetry_rows(bridge_telemetry(log.parent, agent), offset)
    )


def record_stopped_join(
    log: Path, agent: str, launch: Mapping[str, Any], conversation: str | None
) -> None:
    """Write the joined row the hard-killed launcher's own scan would have (#571)."""

    common.log_session(
        log,
        event="joined",
        agent=str(launch.get("agent") or agent),
        harness=launch.get("harness"),
        conversation_id=conversation,
        hub_id=launch.get("hub_id"),
        workflow_id=launch.get("workflow_id"),
        role=launch.get("role"),
        run_id=launch.get("run_id"),
    )


def record_stopped_exit(
    log: Path, agent: str, launch: Mapping[str, Any], pid: int, **tree: object
) -> None:
    """Write a missing exit row after ``stop`` confirms cleanup."""

    common.log_session(
        log,
        event="exit",
        agent=str(launch.get("agent") or agent),
        harness=launch.get("harness"),
        role=launch.get("role"),
        conversation_id=launch.get("conversation_id"),
        hub_id=launch.get("hub_id"),
        workflow_id=launch.get("workflow_id"),
        run_id=launch.get("run_id"),
        pid=pid,
        exit_code=None,
        exited_at=datetime.now(UTC).isoformat(timespec="seconds"),
        stopped_by="agent-launcher stop",
        **tree,
    )


def stop_recorded_job(name: str) -> bool:
    from launcher_job import stop_named_job

    try:
        return stop_named_job(name)
    except OSError as exc:
        raise common.Stop(
            common.EXIT_CANNOT_RESUME, "stop_unconfirmed", f"Could not stop job {name!r}: {exc}"
        ) from exc


def stop_orphaned(log: Path, agent: str) -> int:
    """Stop the last launch's harness when no launcher is attached (#534)."""

    rows = saved_rows(log)
    launches = [i for i, row in enumerate(rows) if row.get("event") in LAUNCH_EVENTS]
    if not launches:
        say(f"Nothing is running for {agent}: no launch is recorded. Nothing was changed.")
        return 0
    last = launches[-1]
    launch = rows[last]
    if any(row.get("event") == "exit" for row in rows[last + 1 :]):
        say(f"Nothing is running for {agent}: the last launch has its exit row.")
        return 0
    pid = launch.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        say(f"Nothing is running for {agent}: the last launch records no harness PID.")
        return 0
    job = launch.get("job")
    if os.name == "nt" and isinstance(job, str):
        # The per-launch name identifies the job without trusting a numeric
        # PID. Killing the launcher normally already closed its last handle.
        stopped = stop_recorded_job(job)
        record_orphan_stop(log, agent, rows, last, pid, already_stopped=not stopped, job=job)
        return 0
    pgid = launch.get("pgid") if os.name != "nt" else None
    if pgid is not None and (type(pgid) is not int or pgid != pid):
        raise common.Stop(
            common.EXIT_CANNOT_RESUME,
            "stop_unidentified",
            f"{agent}'s recorded group {pgid!r} does not match its leader pid {pid}. "
            "Left it alone.",
        )
    if pgid is not None:
        stopped = terminate_recorded_group(agent, pid, launch)
        gone = not stopped and not process_alive(pid) and common.harness_group_has_exited(pgid)
    else:
        gone = not process_alive(pid)
        stopped = not gone and (
            not check_recorded_process(agent, pid, launch.get("process")) or terminate_recorded(pid)
        )
    if gone:
        say(
            f"Nothing is running for {agent}: recorded harness pid {pid} is gone. Nothing was "
            "changed; use --confirm-stopped on resume if no exit was recorded."
        )
        return 0
    if not stopped:
        target = f"process group {pgid}" if pgid is not None else f"harness pid {pid}"
        raise common.Stop(
            common.EXIT_CANNOT_RESUME,
            "stop_unconfirmed",
            f"Could not verify and stop {agent}'s {target}; no exit row was written. "
            "Inspect that process or group.",
        )
    tree = {"pgid": pgid} if pgid is not None else {"tree_root_pid": pid} if os.name == "nt" else {}
    record_orphan_stop(log, agent, rows, last, pid, **tree)
    return 0


def check_recorded_process(agent: str, pid: int, recorded: object) -> bool:
    current = process_name(pid)
    if not process_alive(pid):
        return False
    if not isinstance(recorded, str) or not recorded:
        raise common.Stop(
            common.EXIT_CANNOT_RESUME,
            "stop_unidentified",
            f"{agent}'s recorded harness pid {pid} is alive, but this launch recorded no "
            "process identity, so it may have been reused. Check the process yourself before "
            "stopping it; nothing was changed.",
        )
    if current.startswith("unavailable") or current != recorded:
        raise common.Stop(
            common.EXIT_CANNOT_RESUME,
            "stop_unidentified",
            f"{agent}'s recorded harness pid {pid} is now {current!r}, recorded as "
            f"{recorded!r}; the PID may have been reused. Left it alone. Verify the process "
            "before stopping it; nothing was changed.",
        )
    return True


def record_orphan_stop(
    log: Path,
    agent: str,
    rows: list[dict[str, Any]],
    last: int,
    pid: int,
    *,
    already_stopped: bool = False,
    **tree: object,
) -> None:
    launch = rows[last]
    if launch_joined(log, agent, launch):
        record_stopped_join(log, agent, launch, launch_conversation(rows, last))
    record_stopped_exit(log, agent, launch, pid, **tree)
    status = (
        f"{agent}'s recorded harness job had already closed"
        if already_stopped
        else f"stopped {agent}'s recorded harness pid {pid}"
    )
    say(f'{status}; wrote an exit row marked "stopped_by": "agent-launcher stop".')


def latest_launch_overridden(rows: Sequence[Mapping[str, Any]], agent: str) -> bool:
    """Whether ``agent``'s newest launch row overrode sandbox preflight (#554)."""

    for row in reversed(rows):
        if row.get("event") in LAUNCH_EVENTS and row.get("agent") == agent:
            return row.get("sandbox_check") == "overridden"
    return False


def stop_note(agent: str, *, allow_unsandboxed: bool = False) -> str:
    """What stays true after a local stop, and how the operator relaunches (#660)."""

    flag = " --allow-unsandboxed" if allow_unsandboxed else ""
    return (
        "The hub's workflow and agent rows were left as they are, and nothing supervises the "
        f"agent until you relaunch: {agent} uses a fresh `agent-launcher.py start` for a new "
        f"workflow, or `agent-launcher.py resume {agent}{flag}` only to continue the same one."
    )


def stop_agent(args: argparse.Namespace, extra: list[str], tools: Tools) -> int:
    """Stop the agent's launcher, or its recorded harness, without touching the hub."""

    del extra, tools
    sessions = Path(args.sessions_dir) if args.sessions_dir else locate(args).sessions
    log = log_path(sessions, args.agent)
    attached = launcher_attached(log)
    # An attached launcher may be mid-append: tolerate a partial last line.
    rows = live_rows(log) if attached else saved_rows(log)
    if attached:
        # A just-acquired holder replaces the lock body after taking it: prefer
        # the PID recorded a moment later so a stale predecessor is not signalled.
        pid = lock_holder_pid(log)
        time.sleep(STOP_POLL_S)
        pid = lock_holder_pid(log) or pid
        pid = pid or newest_launcher_pid(rows)
        if pid is None:
            raise common.Stop(
                common.EXIT_CANNOT_RESUME,
                "stop_unidentified",
                f"A launcher holds {args.agent}'s lock but recorded no PID. Inspect that "
                "process yourself; nothing was changed.",
            )
        code = stop_launcher(log, args.agent, pid)
    else:
        code = stop_orphaned(log, args.agent)
    if code == 0:
        latest = live_rows(log) if attached else saved_rows(log)
        say(stop_note(args.agent, allow_unsandboxed=latest_launch_overridden(latest, args.agent)))
    return code


# -- supervised launchers -------------------------------------------------------------


class Joined(common.Launcher):
    """Supervise a single joined agent.

    The first prompt is the join line. A resume's continuation asks for a
    takeover only when this conversation has a recorded join (#512); each
    child's bridge telemetry tells the launcher which. Rows carry the role,
    the run ID and the launch settings, and a finished earlier run on the hub
    is never pinned at start.
    """

    role = "worker"
    run_id: str | None = None
    launched = False
    joined = False
    pending_stop: tuple[str, common.Stop] | None = None
    """A terminal join outcome, raised after the child's exit row is written (r1-1 on #512)."""
    join_offset: int | None = None
    """Where the current child's bridge telemetry starts, for an interrupted scan (#534)."""
    _last_workflow: dict[str, Any] | None = None

    def setup(self, args: argparse.Namespace) -> None:
        self.agent = args.agent
        self.role = args.role
        self.orchestrator = args.role == "orchestrator"
        self.joined = False
        self.pending_stop = None
        self.join_offset = None
        self._last_workflow = None
        self.continue_prompt = continuation(args.agent, args.role, joined=False)

    def resume_name(self) -> str:
        flag = " --allow-unsandboxed" if getattr(self.args, "allow_unsandboxed", False) else ""
        return f"agent-launcher.py resume {self.agent}{flag}"

    def start_name(self) -> str:
        return f"agent-launcher.py start {self.agent}"

    def stopped_note(
        self,
        reason: str,
        workflow: dict[str, Any] | None,
        *,
        harness_exit_code: int | None = None,
        harness_reason: str | None = None,
    ) -> str | None:
        """The per-workflow contract in the operator's words (#465, M3 Step 6).

        The hub's standby policy keeps agent rows for a queued or next run, but
        this launcher supervises one workflow: the next run needs a fresh
        launcher and must never inherit this conversation as its supervisor.
        A nonzero harness exit at the terminal outcome is named beside it, as
        the harness's own exit rather than the hub's (#1069).
        """
        harness_note = self.terminal_harness_note(harness_exit_code, harness_reason)
        if reason == "released":
            return (
                f"{self.agent} was released by the hub, so this supervisor is finished."
                + harness_note
                + " Supervision is per workflow: start a fresh launcher when the agent is next "
                "needed."
            )
        run = (workflow or {}).get("run_id")
        where = f" {run}" if isinstance(run, str) and run else ""
        successor = (workflow or {}).get("successor")
        if isinstance(successor, str) and successor:
            successor_run = (workflow or {}).get("successor_run_id")
            following = (
                f" {successor_run}" if isinstance(successor_run, str) and successor_run else ""
            )
            head = (
                f"workflow{where} is no longer the hub's live workflow: it ended and the hub "
                f"moved to {successor}{following}"
            )
        else:
            head = f"workflow{where} is {(workflow or {}).get('status', reason)}"
        agent = (workflow or {}).get("agent")
        kept = (
            " The hub keeps the agent row joined (on_done standby or a queued run), but "
            "supervision does not follow it."
            if isinstance(agent, dict) and agent.get("status") != "released"
            else ""
        )
        return (
            f"{head}; this launcher supervised that workflow only and is stopping."
            + harness_note
            + kept
            + f" Start a fresh launcher ({self.start_name()} ...) for the next queued or new "
            "workflow; this conversation is never resumed for another workflow."
        )

    def workflow_moved_on(self, workflow: dict[str, Any] | None) -> bool:
        """A pinned workflow replaced by a live one ended, not an identity error (#660).

        One workflow runs at a time, so a different live workflow after this
        launcher pinned one can only mean the pinned workflow ended and a
        queued run was activated. Stop for the pinned workflow and name the
        successor; never adopt it. A manual resume keeps the strict identity
        refusal, because it names the conversation and workflow to continue.
        """

        return not getattr(self.args, "resume_session", None)

    def ask_hint(self) -> str:
        """The full ask command, runnable from any directory and naming the hub (#491)."""

        words = [
            "uv",
            "run",
            "--locked",
            "--project",
            str(ROOT),
            "python",
            str(SCRIPTS / "agent-launcher.py"),
            "ask",
            self.agent,
        ]
        checkout = getattr(self.args, "hub_checkout", None)
        if checkout:
            words += ["--hub", str(checkout)]
        else:
            # A remote host's clone has no local hub record; ask needs only the logs.
            words += ["--sessions-dir", str(self.args.sessions.parent)]
        return command_line(words)

    def first_launch(self) -> common.Launch:
        text = join_line(self.agent, self.role)
        return common.text_launch(self.harness, self.base, text, self.conversation or "")

    def bridge_log(self) -> Path:
        return bridge_telemetry(self.args.sessions.parent, self.agent)

    def scan_join(self, offset: int) -> None:
        """Learn from the bridge's own rows whether this child joined (#512).

        A successful join makes later resumes a takeover of this conversation's
        own seat. A refused takeover, or a bridge with no hub, is terminal: the
        launcher stops instead of re-taking a seat it does not hold. The stop
        is raised from ``resumable`` so the child's exit row is written first.
        """

        for row in telemetry_rows(self.bridge_log(), offset):
            if row.get("event") != "tool_call" or row.get("tool") != "join":
                continue
            phase = row.get("phase")
            if phase == "success":
                if not self.joined:
                    self.joined = True
                    self.log("joined")
            elif phase == "error":
                error = row.get("error")
                if not isinstance(error, str):
                    continue
                if "takeover refused:" in error:
                    self.pending_stop = (
                        "takeover_refused",
                        common.Stop(
                            common.EXIT_CANNOT_RESUME,
                            "takeover_refused",
                            "the resumed join was refused: another session's agent holds this "
                            "seat. Check `robomate status` and release or stop the other "
                            f"session, then run {self.resume_name()}.",
                        ),
                    )
                    return
                if "this robomate bridge has no hub" in error:
                    self.pending_stop = (
                        "no_hub",
                        common.Stop(
                            common.EXIT_CANNOT_RESUME,
                            "no_hub",
                            "the bridge reported no hub and will not choose one. Check "
                            "`robomate status` and the launcher's hub selection, then run "
                            f"{self.resume_name()}.",
                        ),
                    )
                    return

    def hub_agent(self, workflow: dict[str, Any] | None) -> dict[str, Any] | None:
        """The hub's latest agent record for ``self.agent``, for workers and Alice."""

        if workflow is not None and isinstance(workflow.get("agent"), dict):
            return workflow["agent"]
        for entry in getattr(self.reader, "last_agents", ()):
            if isinstance(entry, dict) and entry.get("name") == self.agent:
                return entry
        current = getattr(self.reader, "current_agent", None)
        return current if isinstance(current, dict) else None

    def check_model_switch(self, workflow: dict[str, Any] | None) -> None:
        """Stop before an automatic resume if this agent switched models elsewhere (#263)."""

        if not self.launched:
            return
        agent = self.hub_agent(workflow)
        if agent is not None:
            activity = agent.get("activity")
            instance = activity.get("instance") if isinstance(activity, dict) else None
            stale = getattr(self, "start_instance", _UNSEEN)
            if stale in (_UNSEEN, None) or instance != stale:
                hub_harness = agent.get("harness")
                if (
                    isinstance(hub_harness, str)
                    and hub_harness
                    and hub_harness != "unknown"
                    and hub_harness != self.harness
                ):
                    raise common.Stop(
                        common.EXIT_CANNOT_RESUME,
                        "model_switched",
                        f"hub now records {self.agent} on harness {hub_harness!r} "
                        f"(this supervisor launched {self.harness!r}); stopping instead of "
                        f"reverting. Run {self.resume_name()} if a resume is still needed.",
                    )
                hub_model = agent.get("model")
                hub_model_source = agent.get("model_source")
                if (
                    isinstance(hub_model, str)
                    and hub_model
                    and hub_model != "unknown"
                    and (
                        (self.args.model and hub_model != self.args.model)
                        or (not self.args.model and hub_model_source == "env")
                    )
                ):
                    raise common.Stop(
                        common.EXIT_CANNOT_RESUME,
                        "model_switched",
                        f"hub now records {self.agent} on model {hub_model!r} "
                        f"(this supervisor launched {self.args.model or '(default)'!r}); "
                        f"stopping instead of reverting. Run {self.resume_name()} if a "
                        "resume is still needed.",
                    )
                hub_effort = agent.get("effort")
                hub_effort_source = agent.get("effort_source")
                if (
                    isinstance(hub_effort, str)
                    and hub_effort
                    and hub_effort != "unknown"
                    and (
                        (self.args.effort and hub_effort != self.args.effort)
                        or (not self.args.effort and hub_effort_source == "env")
                    )
                ):
                    raise common.Stop(
                        common.EXIT_CANNOT_RESUME,
                        "model_switched",
                        f"hub now records {self.agent} with effort {hub_effort!r} "
                        f"(this supervisor launched {self.args.effort or '(default)'!r}); "
                        f"stopping instead of reverting. Run {self.resume_name()} if a "
                        "resume is still needed.",
                    )
        for row in reversed(live_rows(self.args.sessions)):
            if row.get("event") in LAUNCH_EVENTS and row.get("agent") == self.agent:
                row_harness = row.get("harness")
                row_model = str(row.get("model") or "")
                row_effort = str(row.get("effort") or "")
                if (
                    (isinstance(row_harness, str) and row_harness != self.harness)
                    or row_model != self.args.model
                    or row_effort != self.args.effort
                ):
                    raise common.Stop(
                        common.EXIT_CANNOT_RESUME,
                        "model_switched",
                        f"session log {self.args.sessions} now records {self.agent} with "
                        f"harness={row_harness!r}, model={row_model!r}, effort={row_effort!r} "
                        f"(this supervisor launched harness={self.harness!r}, "
                        f"model={self.args.model!r}, effort={self.args.effort!r}); "
                        f"stopping instead of reverting. Run {self.resume_name()} if a resume "
                        "is still needed.",
                    )
                break

    def resumable(self, exit_code: int, resumes: int) -> str:
        """Raise a terminal join outcome after the loop has logged the child's exit."""

        if self.pending_stop is not None:
            event, stop = self.pending_stop
            self.pending_stop = None
            self.log(event)
            raise stop
        decision = super().resumable(exit_code, resumes)
        if decision == "resume":
            self.check_model_switch(self._last_workflow)
        return decision

    def manual_resume_text(self) -> str:
        """The manual resume's text, matching this recorded conversation (#512)."""

        self.joined = saved_join(saved_rows(self.args.sessions), self.conversation)
        self.continue_prompt = continuation(self.agent, self.role, joined=self.joined)
        return self.continue_prompt

    def log(self, event: str, **fields: object) -> None:
        extra: dict[str, object] = {"role": self.role, "run_id": self.run_id}
        if event in LAUNCH_EVENTS:
            extra |= {
                "model": self.args.model,
                "effort": self.args.effort,
                "workdir": str(self.args.cwd),
                "interactive": False,
                **self.args.identity.row(),
            }
            sandbox_check = getattr(self.args, "sandbox_check", None)
            if sandbox_check is not None:
                extra |= sandbox_check.row()
        super().log(event, **extra, **fields)

    def launch_fields(self, action: str, resumes: int, launch_id: str) -> dict[str, Any]:
        """Also record where this child's bridge telemetry starts (#571).

        An orphan ``stop`` reads only the rows this launch appended, so a join
        recorded by another launch is never taken for this one's.
        """

        fields = super().launch_fields(action, resumes, launch_id)
        fields["telemetry_offset"] = self.join_offset
        return fields

    def run_child(self, launch: common.Launch, action: str, resumes: int) -> int:
        if resumes == 0 and (not self.args.recover or not (Path(self.args.cwd) / ".venv").is_dir()):
            setup_workspace(self.args.identity.workspace_setup, Path(self.args.cwd), self.args.env)
        self.launched = True
        try:
            offset = self.bridge_log().stat().st_size
        except FileNotFoundError:
            offset = 0
        self.join_offset = offset
        code = super().run_child(launch, action, resumes)
        self.scan_join(offset)
        self.continue_prompt = continuation(self.agent, self.role, joined=self.joined)
        return code

    def log_interrupted_exit(self, code: int) -> None:
        """Keep the #512 join scan before a KeyboardInterrupt's exit row (#534)."""

        if self.join_offset is not None:
            self.scan_join(self.join_offset)
            self.continue_prompt = continuation(self.agent, self.role, joined=self.joined)
        super().log_interrupted_exit(code)

    def read_hub(self) -> dict[str, Any] | None:
        pinned = self.workflow_id
        workflow = super().read_hub()
        if pinned is None and workflow is not None and workflow["status"] in ("done", "abandoned"):
            # An earlier run, finished before this start: not this agent's (#223).
            self.workflow_id = None
            return None
        if pinned is None and workflow is not None and self.workflow_id is not None:
            say(
                f"supervising workflow {workflow['id']} ({workflow['status']}); this launcher "
                "follows one workflow and stops when it ends"
            )
        if workflow is not None and workflow.get("run_id"):
            self.run_id = str(workflow["run_id"])
        self._last_workflow = workflow
        return workflow

    def refresh_workflow_id_best_effort(self) -> None:
        if self.workflow_id is not None:
            return
        try:
            hub_id, fresh = self.reader.read()
        except (OSError, ValueError, urllib.error.URLError):
            return
        if fresh is None or fresh["status"] in ("done", "abandoned"):
            return
        if self.hub_id is None or hub_id == self.hub_id:
            self.hub_id = self.hub_id or hub_id
            self.workflow_id = fresh["id"]
            self.run_id = fresh.get("run_id") or self.run_id


class JoinedOrchestrator(Joined):
    def __init__(self, args: argparse.Namespace, reader: common.HubReader | None = None) -> None:
        super().__init__(args, reader)
        self.setup(args)

    def resumable(self, exit_code: int, resumes: int) -> str:
        if self.pending_stop is None and self.bridge_completed_run():
            self.log(
                "stop",
                reason="done",
                workflow_status="done",
                resumes=resumes,
                **self.terminal_harness_fields(exit_code),
            )
            say(f"workflow done after {resumes} automatic resume(s) (confirmed by the bridge)")
            self.announce_stop(
                "done",
                {"id": self.workflow_id, "run_id": self.run_id},
                harness_exit_code=exit_code,
                harness_reason=self.harness_reason(exit_code),
            )
            return "done"
        workflow = self.read_hub()
        if (
            self.pending_stop is None
            and not self.joined
            and not (workflow is not None and common.terminal_for_launcher(workflow))
        ):
            raise common.Stop(
                common.EXIT_NEVER_JOINED,
                "never_joined",
                f"{self.agent} never joined the hub; inspect the harness log "
                f"and {self.args.sessions}.",
            )
        return super().resumable(exit_code, resumes)

    def bridge_completed_run(self) -> bool:
        """The current harness's bridge received the hub's acknowledgement of done (#703)."""
        if self.join_offset is None or not self.hub_id or not self.run_id:
            return False
        return any(
            row.get("event") == "workflow_done"
            and row.get("agent") == self.agent
            and row.get("hub_id") == self.hub_id
            and row.get("run_id") == self.run_id
            for row in telemetry_rows(self.bridge_log(), self.join_offset)
        )


_UNSEEN = object()


class JoinedWorker(Joined, WorkerLauncher):
    def __init__(self, args: argparse.Namespace, reader: common.HubReader | None = None) -> None:
        super().__init__(args, reader)
        self.setup(args)
        self.stale_release: object = _UNSEEN
        self.start_instance: object = _UNSEEN

    def manual_resume_hint(self) -> str:
        return (
            f"Run {self.resume_name()}: it checks the predecessor and the hub before it "
            "resumes the saved conversation."
        )

    def own_join_evidence(self, agent: dict[str, Any] | None) -> bool:
        """This launcher's own join, not an earlier run's row on a reused hub (#546).

        ``Joined.joined`` is the bridge's own record of a join. Otherwise the
        row counts only when its instance differs from the one seen before the
        first launch: a reused hub keeps the earlier run's row and instance in
        place, so presence alone proves nothing.
        """
        instance = agent["activity"]["instance"] if agent is not None else None
        if self.start_instance is _UNSEEN:
            self.start_instance = instance
            return False
        return self.joined or (instance is not None and instance != self.start_instance)

    def before_launch(self, resumes: int) -> bool:
        """An automatic resume does not wait for its predecessor's bridge to be lost.

        This launcher's own harness has exited; a bridge it left behind is
        superseded by the successor's join with takeover, which reattaches the
        held task (§5, §7.5). The first launch and manual resume still verify
        predecessor status.
        """

        if resumes == 0:
            return bool(super().before_launch(resumes))
        workflow = self.read_hub()
        if self.finished(workflow, resumes):
            return False
        if workflow is None:
            raise common.Stop(
                common.EXIT_CANNOT_RESUME,
                "no_workflow",
                "no workflow to resume. " + self.manual_resume_hint(),
            )
        if workflow["status"] == "paused":
            raise common.Stop(
                common.EXIT_PAUSED,
                "paused",
                "workflow paused; wait until the operator resumes it. " + self.manual_resume_hint(),
            )
        return True

    def finished(
        self, workflow: dict[str, Any] | None, resumes: int, exit_code: int | None = None
    ) -> bool:
        agent = workflow.get("agent") if workflow else None
        if workflow is not None and isinstance(agent, dict) and agent.get("status") == "released":
            if not self.launched and self.stale_release is _UNSEEN:
                # Released in an earlier run, before this start: the join resets it.
                self.stale_release = agent.get("context_id")
            if agent.get("context_id") == self.stale_release:
                workflow = workflow | {"agent": agent | {"status": "idle"}}
        return super().finished(workflow, resumes, exit_code)

    def released_locally(self) -> bool:
        """The current child's bridge saw the hub release this agent (#705).

        Mirrors ``JoinedOrchestrator.bridge_completed_run`` (#703): only rows
        after this child's ``join_offset`` count, from this agent and bound to
        the pinned hub, so an earlier child's or another hub's record is never
        taken for this launch. A release stays decisive when the hub is gone.
        """
        if self.join_offset is None or not self.hub_id:
            return False
        return any(
            row.get("event") == "tool_call"
            and row.get("tool") == "await_assignment"
            and row.get("phase") == "success"
            and row.get("outcome") == "release"
            and row.get("agent") == self.agent
            and row.get("hub_id") == self.hub_id
            for row in telemetry_rows(self.bridge_log(), self.join_offset)
        )


# -- the subcommands ------------------------------------------------------------------


@dataclass
class Tools:
    """What tests replace: the harness programs, the hub reader and ``robomate workspace``."""

    programs: Programs
    reader: common.HubReader | None = None
    workspace: Callable[[str, str | None], Path] = robomate_workspace


def program_for(tools: Tools, harness: str) -> list[str]:
    program = list(tools.programs.get(harness) or PROGRAMS[harness])
    return [shutil.which(program[0]) or program[0], *program[1:]]


def supervision_args(args: argparse.Namespace, place: Place, **fields: Any) -> argparse.Namespace:
    """Arguments for shared headless supervision."""

    values = {
        "hub_url": place.url,
        "token_file": place.token_file,
        "hub_checkout": str(place.checkout) if place.checkout is not None else None,
        "telemetry": None,
        "prompt": None,
        "run_log": None,
        "resume_session": None,
        "resume_prompt": None,
        "recover": False,
        "hub_id": None,
        "workflow_id": None,
        "stopped_at": None,
        "confirm_stopped": False,
        "force": False,
        "allow_unsandboxed": False,
        "sandbox_check": None,
    }
    for key in (
        "max_resumes",
        "resume_delay_s",
        "resume_max_delay_s",
        "resume_total_s",
        "resume_series_reset_s",
        "warn_series_resets",
        "max_series_resets",
        "fast_exit_max_s",
        "warn_fast_exits",
        "max_fast_exits",
        "read_retries",
        "read_retry_delay_s",
        "predecessor_wait_s",
        "predecessor_poll_s",
    ):
        values[key] = getattr(args, key)
    return argparse.Namespace(**(values | fields))


def make_reader(tools: Tools, place: Place, agent: str, role: str) -> common.HubReader:
    if tools.reader is not None:
        return tools.reader
    if place.token_file is None:
        raise Usage("the hub's token file is unknown: name it with ROBOMATE_TOKEN_FILE")
    if role == "orchestrator":
        return common.HubReader(place.url, place.token_file)
    return WorkerReader(place.url, place.token_file, agent)


def supervise(launcher: Joined, sessions: Path) -> int:
    """Run headless supervision with this launcher's recovery hints."""

    with common.interrupt_handlers(launcher):
        try:
            with agent_lock(sessions):
                try:
                    return launcher.run()
                except KeyboardInterrupt:
                    launcher.interrupted_fallback()
                    return stopped(
                        launcher, common.Stop(common.EXIT_INTERRUPTED, "interrupted", "")
                    )
                except common.Stop as stop:
                    return stopped(launcher, stop)
        except common.Stop as stop:
            say(str(stop))
            return stop.code
        except common.OpenCodeConfigError as exc:
            say(f"harness configuration failure: {exc}")
            return common.EXIT_CANNOT_RESUME
        except (OSError, ValueError, urllib.error.URLError) as exc:
            say(
                f"launch unavailable: {exc}. Restore hub reachability, then run "
                f"{launcher.resume_name()}"
            )
            return common.EXIT_HUB_UNREADABLE
        finally:
            launcher.stop_child(wait=True)


def stopped(launcher: Joined, stop: common.Stop) -> int:
    launcher.log("stop", reason=stop.reason, exit_code=stop.code)
    if stop.code == common.EXIT_INTERRUPTED:
        say("interrupted; stopped the harness this launcher started and launched nothing more")
    else:
        say(str(stop))
        if launcher.args.recover:
            say(f"To only ask {launcher.agent} questions: {launcher.ask_hint()}")
    return stop.code


def announce(harness: str, safe: bool, extra: list[str]) -> None:
    mode = "safe-mode (prompting defaults)" if safe else "run permissions"
    print(f"Interactive launch: {mode}; harness arguments: {extra!a}", flush=True)


def best_effort_hub(place: Place, tools: Tools, agent: str, role: str) -> dict[str, Any]:
    """Hub, workflow and run IDs for an interactive row, when the hub answers."""

    try:
        hub_id, workflow = make_reader(tools, place, agent, role).read()
    except (OSError, ValueError, urllib.error.URLError, Usage):
        return {"hub_id": None, "workflow_id": None, "run_id": None}
    live = workflow is not None and workflow["status"] not in ("done", "abandoned")
    return {
        "hub_id": hub_id,
        "workflow_id": workflow["id"] if live and workflow else None,
        "run_id": workflow.get("run_id") if live and workflow else None,
    }


_UUID_FILE = re.compile(r"([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\.jsonl$")


def codex_rollouts(home: Path) -> set[Path]:
    """Every rollout file in Codex's session store under ``home``."""
    try:
        return set((home / "sessions").rglob("rollout-*.jsonl"))
    except OSError:
        return set()


def codex_conversation(home: Path, before: set[Path], workdir: Path) -> str | None:
    """The one Codex session this launch created in ``workdir``, from Codex's own store.

    Only a rollout that did not exist before the harness was spawned is a
    candidate, so an earlier conversation, even one appended to meanwhile, is
    never taken for this one (#247 r2-1). Codex names each rollout
    ``rollout-<time>-<id>.jsonl`` and starts it with a ``session_meta`` line;
    that line must name the same ID and this worktree. Anything but exactly
    one such rollout is no capture, and the operator supplies the ID.
    """
    found = set()
    for path in codex_rollouts(home) - before:
        match = _UUID_FILE.search(path.name)
        if match is None:
            continue
        try:
            with path.open(encoding="utf-8") as stream:
                first = json.loads(stream.readline())
        except (OSError, ValueError):
            continue
        meta = first.get("payload") if isinstance(first, dict) else None
        if (
            not isinstance(meta, dict)
            or first.get("type") != "session_meta"
            or str(meta.get("id", "")).lower() != match.group(1).lower()
            or not isinstance(meta.get("cwd"), str)
            or Path(meta["cwd"]).resolve() != workdir.resolve()
        ):
            continue
        found.add(match.group(1))
    return found.pop() if len(found) == 1 else None


def capture_remedy(
    harness: str, agent: str, workdir: Path, *, allow_unsandboxed: bool = False
) -> str:
    """What the operator does when an interactive harness's conversation ID is not captured."""
    where = {
        "codex": f"run `codex resume` in {workdir} to list its sessions",
        "opencode": f"run `opencode session list` in {workdir}",
        "devin": f"run `devin list --format json` in {workdir}",
    }.get(harness, f"use {harness}'s own session list for {workdir}")
    flag = " --allow-unsandboxed" if allow_unsandboxed else ""
    return (
        f"To resume or ask later, find the exact ID ({where}) and pass it: "
        f"agent-launcher.py resume {agent} --resume-session ID{flag}, or agent-launcher.py ask "
        f"{agent} ID. Never use --last or --continue: they may pick another agent's."
    )


def run_interactive(
    argv: list[str],
    *,
    log: Path,
    row: dict[str, Any],
    event: str,
    cwd: Path,
    env: Mapping[str, str],
) -> int:
    """One interactive harness, recorded but never resumed automatically (#222).

    A Codex or Devin session's ID is looked up in the harness's own store after
    it ends; without an exact capture the operator is told how to supply it.
    """

    codex_home = Path(env.get("CODEX_HOME") or Path.home() / ".codex")
    before = codex_rollouts(codex_home) if row["harness"] == "codex" else set()
    environment = dict(env)
    devin_before = (
        common.devin_sessions(argv, cwd, environment)
        if row["harness"] == "devin" and row["conversation_id"] is None
        else None
    )
    if os.name != "nt":
        from launcher_terminal import interactive_terminal

        marker = uuid.uuid4().hex
        environment[common.HARNESS_GROUP_ENV] = marker
        terminal_context = interactive_terminal()
    else:
        terminal_context = nullcontext()
    interrupted = False
    with terminal_context as terminal:
        try:
            if terminal is None:
                child, job = common.start_harness(argv, cwd=cwd, env=environment)
            else:
                child, job = terminal.start(argv, cwd=cwd, env=environment), None
        except OSError as exc:
            raise common.Stop(
                common.EXIT_CANNOT_RESUME,
                "launch_unavailable",
                f"Could not start the harness: {exc}",
            ) from exc
        tree = common.harness_tree_fields(child, job)
        row = row | {"launcher_pid": os.getpid(), "process": common.process_identity(child.pid)}
        ownership = (
            {
                "group_marker": marker,
                "process_start": common.boot_scoped_identity(
                    common.posix_process_identity(child.pid)
                ),
            }
            if terminal is not None
            else {}
        )
        try:
            common.log_session(
                log, event=event, pid=child.pid, interactive=True, **row, **tree, **ownership
            )
            say(f"{row['agent']} {event} ({row['harness']}) pid {child.pid}; session log {log}")
            if terminal is None:
                try:
                    code = child.wait()
                except KeyboardInterrupt:
                    code = child.wait()
            else:
                code = terminal.wait(child)
                interrupted = terminal.interrupted
        finally:
            if job is not None:
                job.close()
    if row["conversation_id"] is None:
        found, source = None, ""
        if row["harness"] == "codex":
            found, source = codex_conversation(codex_home, before, cwd), "codex session store"
        elif row["harness"] == "devin":
            found = common.devin_conversation(devin_before, argv, cwd, environment)
            source = "devin session list"
        if found is not None:
            row = row | {"conversation_id": found}
            common.log_session(log, event="conversation", conversation_source=source, **row)
            say(f"conversation {found} (from the {source})")
        else:
            say(
                "no conversation ID was captured. "
                + capture_remedy(
                    row["harness"],
                    row["agent"],
                    cwd,
                    allow_unsandboxed=row.get("sandbox_check") == "overridden",
                )
            )
    common.log_session(log, event="exit", exit_code=code, interactive=True, **row, **tree)
    say(f"{row['agent']} interactive {row['harness']} exited with code {code}")
    if interrupted:
        common.log_session(
            log, event="stop", reason="interrupted", exit_code=common.EXIT_INTERRUPTED, **row
        )
        return common.EXIT_INTERRUPTED
    return code


def supplied_conversation(log: Path, saved: Mapping[str, Any], supplied: str | None) -> None:
    """Record an operator-supplied ID for a launch that captured none (#222).

    Recovery refuses a start whose conversation was never recorded, so that
    no earlier conversation is reused; the operator's exact ID, given after
    an interactive start without capture, is recorded first instead.
    """
    rows = saved_rows(log)
    launches = [i for i, row in enumerate(rows) if row.get("event") in LAUNCH_EVENTS]
    if supplied is None or not launches or rows[launches[-1]].get("interactive") is not True:
        # A headless launch keeps #173's refusal and its documented remedy.
        return
    if any(isinstance(row.get("conversation_id"), str) for row in rows[launches[-1] :]):
        return
    if not exact_id(str(saved["harness"]), supplied):
        raise Usage(f"{supplied!r} is not an exact {saved['harness']} conversation ID")
    latest = rows[launches[-1]]
    common.log_session(
        log,
        event="conversation",
        conversation_source="operator",
        conversation_id=supplied,
        **{
            key: latest.get(key)
            for key in ("agent", "harness", "role", "hub_id", "workflow_id", "run_id")
        },
    )


@dataclass(frozen=True)
class SandboxCheck:
    """Result of the Linux sandbox preflight, recorded on launch rows (#554)."""

    status: str
    failure: str | None = None

    def row(self) -> dict[str, object]:
        fields: dict[str, object] = {"sandbox_check": self.status}
        if self.failure is not None:
            fields["sandbox_check_failure"] = self.failure
        return fields


def sandbox_preflight(
    harness: str, *, agent: str = "", allow_unsandboxed: bool = False
) -> SandboxCheck | None:
    """Check the Linux sandbox; refuse on failure unless explicitly overridden (#498, #554)."""
    if not sys.platform.startswith("linux") or harness not in common.SANDBOX_CHECK_HARNESSES:
        return None
    script = SCRIPTS / common.VERIFY_SANDBOXES_REL
    mode = "--codex" if harness == "codex" else "--claude"
    failure: str | None = None
    try:
        result = subprocess.run(
            [str(script), mode],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        failure = str(exc)
    else:
        if result.returncode:
            failure = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
    if failure is None:
        if allow_unsandboxed:
            say(
                f"sandbox preflight passed for {agent or harness} ({harness}); "
                "--allow-unsandboxed was not needed"
            )
        return SandboxCheck(status="passed")
    if not allow_unsandboxed:
        raise Usage(
            f"sandbox preflight failed: {failure}; see docs/user-guide.md#linux-sandbox-grants"
        )
    say(common.sandbox_override_warning({agent or harness: (harness, failure)}))
    return SandboxCheck(status="overridden", failure=failure)


def warn_windows_sandbox(agent: str, harness: str) -> None:
    if sys.platform == "win32" and harness == "claude-code":
        say(
            f"warning: {agent} (claude-code) on Windows may run without a sandbox: "
            "Claude Code's Windows sandbox is not guaranteed and "
            "failIfUnavailable is off on this platform"
        )


def check_lane_tmp(harness: str, lane_tmp: Path | None) -> None:
    """Refuse a lane tmp directory Claude Code on Linux cannot socket into (#769)."""

    problem = common.claude_lane_tmp_problem(harness, lane_tmp)
    if problem:
        raise Usage(
            f"{problem}.\nChoose another lane tmp directory, for example a shorter run "
            "directory or --lane-tmp-dir; an already started agent can move with "
            "`resume <agent> --lane-tmp-dir <shorter directory>`."
        )


def workspace_setup_command(setting: str, workdir: Path) -> str:
    """The setup command for this worktree; ``auto`` means the default for a uv project.

    The detection rule is a ``uv.lock`` at the worktree root, so a target that
    is not a uv project starts untouched. A blank setting or ``auto`` (compared
    case-insensitively, ignoring surrounding whitespace) asks for that default;
    ``none`` likewise turns setup off. Any other string is the command as given
    (#603, #682).
    """

    sentinel = setting.strip().lower()
    if sentinel == common.WORKSPACE_SETUP_NONE:
        return ""
    if sentinel not in ("", common.WORKSPACE_SETUP_AUTO):
        return setting
    return common.DEFAULT_WORKSPACE_SETUP if (workdir / "uv.lock").is_file() else ""


def setup_workspace(setting: str, workdir: Path, env: Mapping[str, str]) -> None:
    """Run the operator's setup in the worktree before starting the harness."""
    command = workspace_setup_command(setting, workdir)
    if not command.strip():
        return
    done = subprocess.run(
        command,
        shell=True,
        cwd=workdir,
        env=dict(env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if done.returncode:
        output = (done.stdout + done.stderr).strip()
        raise Usage(
            f"workspace setup failed (exit {done.returncode}): {output}\n"
            "Fix the setup command or environment, then start or resume the agent again."
        )


def start(args: argparse.Namespace, extra: list[str], tools: Tools) -> int:
    lane_tmp = Path(args.lane_tmp_dir).resolve() if args.lane_tmp_dir else None
    check_lane_tmp(args.harness, lane_tmp)
    preflight = sandbox_preflight(
        args.harness, agent=args.agent, allow_unsandboxed=args.allow_unsandboxed
    )
    try:
        check_mcp_entry(args.harness, mode=launch_mode(args.harness, interactive=args.interactive))
    except ValueError as exc:
        raise Usage(str(exc)) from exc
    place = resolve_hub_id(locate(args), tools, args.agent, args.role)
    if args.workdir:
        workdir = Path(args.workdir).resolve()
    elif place.selector is None and args.hub_url:
        raise Usage("a remote host passes --workdir: the path robomate workspace --clone printed")
    else:
        workdir = tools.workspace(args.agent, place.selector).resolve()
    if not workdir.is_dir():
        raise Usage(f"the worktree {workdir} does not exist")
    place.sessions.mkdir(parents=True, mode=agent_dir_mode(), exist_ok=True)
    log = log_path(place.sessions, args.agent)
    program = program_for(tools, args.harness)
    oc_v2 = args.harness == "opencode" and is_opencode_v2(program, os.environ, workdir)
    flags = model_flags(
        args.harness,
        args.model,
        args.effort,
        interactive=args.interactive,
        opencode_v2=oc_v2,
    )
    identity = Identity(
        args.harness,
        args.model,
        args.effort,
        args.harness_version,
        Path(args.uv_cache_dir).resolve() if args.uv_cache_dir else None,
        args.pytest_workers,
        lane_tmp,
        bridge_telemetry(place.sessions, args.agent),
        args.workspace_setup,
        launch_mode(args.harness, interactive=args.interactive),
    )
    identity.prepare()
    warn_windows_sandbox(args.agent, args.harness)
    prepare_sandbox_caches(args.harness, identity.uv_cache)
    granted = grants(args.harness, workdir, place.token_file, identity.uv_cache, identity.lane_tmp)
    granted += identity.bridge_flags()
    granted += hub_flags(args.harness, place)
    with agent_lock(log):
        set_aside(log, args.harness)
    if args.interactive:
        perms = permissions(args.harness, args.safe_mode)
        session_id = str(uuid.uuid4()) if args.harness == "claude-code" else ""
        line = join_line(args.agent, args.role)
        argv, prompted = interactive_start(
            args.harness,
            program,
            flags,
            granted,
            perms,
            extra,
            prompt=line,
            session_id=session_id,
            opencode_v2=oc_v2,
        )
        env = identity.apply(
            common.launch_environment(
                workdir,
                child_environment(
                    place,
                    opencode_environment(
                        args.effort,
                        safe=args.safe_mode,
                        model=args.model,
                        v2=oc_v2,
                    )
                    if args.harness == "opencode"
                    else {},
                ),
            )
        )
        announce(args.harness, args.safe_mode, extra)
        if not prompted:
            print(f"Type this line once the harness is ready: {line}", flush=True)
        if not session_id:
            print(
                f"Note: {args.harness} does not tell an interactive launcher its conversation "
                + (
                    "ID; the launcher looks for it in the harness's session store afterwards. "
                    if args.harness in ("codex", "devin")
                    else "ID. "
                )
                + capture_remedy(
                    args.harness,
                    args.agent,
                    workdir,
                    allow_unsandboxed=preflight is not None and preflight.status == "overridden",
                ),
                flush=True,
            )
        row = {
            "agent": args.agent,
            "harness": args.harness,
            "role": args.role,
            "model": args.model,
            "effort": args.effort,
            "workdir": str(workdir),
            "conversation_id": session_id or None,
            **identity.row(),
            **(preflight.row() if preflight is not None else {}),
            **best_effort_hub(place, tools, args.agent, args.role),
        }
        with agent_lock(log):
            setup_workspace(identity.workspace_setup, workdir, env)
            return run_interactive(argv, log=log, row=row, event="start", cwd=workdir, env=env)
    base = headless_base(
        args.harness,
        program,
        flags,
        granted,
        extra,
        title=f"{args.agent} {place.url or 'robomate'}",
        export=place.sessions / f"{args.agent}-devin-export.json",
        opencode_v2=oc_v2,
    )
    namespace = supervision_args(
        args,
        place,
        agent=args.agent,
        role=args.role,
        harness=args.harness,
        model=args.model,
        effort=args.effort,
        command=base,
        sessions=log,
        cwd=workdir,
        env=identity.apply(common.launch_environment(workdir, child_environment(place))),
        identity=identity,
        allow_unsandboxed=args.allow_unsandboxed,
        sandbox_check=preflight,
    )
    reader = make_reader(tools, place, args.agent, args.role)
    kind = JoinedOrchestrator if args.role == "orchestrator" else JoinedWorker
    return supervise(kind(namespace, reader), log)


def resume(args: argparse.Namespace, extra: list[str], tools: Tools) -> int:
    place = locate(args)
    log = log_path(place.sessions, args.agent)
    saved = saved_settings(log, args.agent)
    harness, role = str(saved["harness"]), str(saved["role"])
    saved_model, saved_effort = str(saved.get("model") or ""), str(saved.get("effort") or "")
    model = saved_model if args.model is None else args.model
    effort = saved_effort if args.effort is None else args.effort
    recorded = saved_identity(saved, harness, model, effort)
    lane_tmp = Path(args.lane_tmp_dir).resolve() if args.lane_tmp_dir else recorded.lane_tmp
    check_lane_tmp(harness, lane_tmp)
    try:
        check_mcp_entry(harness, mode=launch_mode(harness, interactive=args.interactive))
    except ValueError as exc:
        raise Usage(str(exc)) from exc
    preflight = sandbox_preflight(
        harness, agent=args.agent, allow_unsandboxed=args.allow_unsandboxed
    )
    place = resolve_hub_id(place, tools, args.agent, role)
    workdir = Path(saved["workdir"])
    if not workdir.is_dir():
        raise common.Stop(
            common.EXIT_CANNOT_RESUME,
            "workspace",
            f"The saved worktree {workdir} is gone; restore it with robomate workspace "
            f"{args.agent} on this host before resuming.",
        )
    program = program_for(tools, harness)
    oc_v2 = harness == "opencode" and is_opencode_v2(program, os.environ, workdir)
    flags = model_flags(harness, model, effort, interactive=args.interactive, opencode_v2=oc_v2)
    identity = replace(
        recorded,
        telemetry_log=bridge_telemetry(place.sessions, args.agent),
        mode=launch_mode(harness, interactive=args.interactive),
        lane_tmp=lane_tmp,
    )
    identity.prepare()
    warn_windows_sandbox(args.agent, harness)
    prepare_sandbox_caches(harness, identity.uv_cache)
    granted = grants(harness, workdir, place.token_file, identity.uv_cache, identity.lane_tmp)
    granted += identity.bridge_flags()
    granted += hub_flags(harness, place)
    rows = saved_rows(log)
    conversation = (args.resume_session or "").strip() or None
    if conversation is None:
        ids = {
            row["conversation_id"] for row in rows if isinstance(row.get("conversation_id"), str)
        }
        conversation = next(iter(ids)) if len(ids) == 1 else None
    text = continuation(args.agent, role, joined=saved_join(rows, conversation))
    # The operator's record of what recovery captured; the agent is never pointed at it.
    record = place.sessions / f"{args.agent}-resume.md"
    record.write_text(
        f"# Recovery record for {args.agent}\n\nSent to the agent: {text}\n",
        encoding="utf-8",
    )
    recovery = {
        "recover": True,
        "resume_prompt": record,
        "resume_session": args.resume_session,
        "hub_id": args.hub_id,
        "workflow_id": args.workflow_id,
        "stopped_at": args.stopped_at,
        "confirm_stopped": args.confirm_stopped,
        "force": args.force,
    }
    reader = make_reader(tools, place, args.agent, role)
    with agent_lock(log):
        supplied_conversation(log, saved, args.resume_session)
    # A hand resume keeps its output on the terminal and appends it to the run's
    # recorded agent log; an interactive resume is a terminal session, not lines (#791).
    if args.interactive and args.log_file:
        say("--log-file applies to a headless resume; an interactive resume is not logged")
    run_log_path = None if args.interactive else resume_log_file(args, place, saved)
    if args.interactive:
        namespace = argparse.Namespace(harness=harness, sessions=log, **recovery)
        with agent_lock(log):
            conversation, _ = prepare(
                namespace, reader, args.agent, orchestrator=role == "orchestrator"
            )
            argv = interactive_resume(
                harness,
                program,
                flags,
                granted,
                permissions(harness, args.safe_mode),
                extra,
                conversation,
                opencode_v2=oc_v2,
            )
            env = identity.apply(
                common.launch_environment(
                    workdir,
                    child_environment(
                        place,
                        opencode_environment(effort, safe=args.safe_mode, model=model, v2=oc_v2)
                        if harness == "opencode"
                        else {},
                    ),
                )
            )
            if not (workdir / ".venv").is_dir():
                setup_workspace(identity.workspace_setup, workdir, env)
            announce(harness, args.safe_mode, extra)
            print(f"Send this once the conversation is open: {text}", flush=True)
            row = {
                "agent": args.agent,
                "harness": harness,
                "role": role,
                "model": model,
                "effort": effort,
                "workdir": str(workdir),
                "conversation_id": conversation,
                **identity.row(),
                **(preflight.row() if preflight is not None else {}),
                **best_effort_hub(place, tools, args.agent, role),
            }
            return run_interactive(
                argv, log=log, row=row, event="manual_resume", cwd=workdir, env=env
            )
    base = headless_base(
        harness,
        program,
        flags,
        granted,
        extra,
        title=f"{args.agent} {place.url or 'robomate'}",
        export=place.sessions / f"{args.agent}-devin-export.json",
        opencode_v2=oc_v2,
    )
    run_log = RunLog.open(run_log_path, args.agent)
    namespace = supervision_args(
        args,
        place,
        agent=args.agent,
        role=role,
        harness=harness,
        model=model,
        effort=effort,
        command=base,
        sessions=log,
        cwd=workdir,
        env=identity.apply(common.launch_environment(workdir, child_environment(place))),
        identity=identity,
        allow_unsandboxed=args.allow_unsandboxed,
        sandbox_check=preflight,
        run_log=run_log,
        **recovery,
    )
    kind = JoinedOrchestrator if role == "orchestrator" else JoinedWorker
    with appended_output(run_log):
        return supervise(kind(namespace, reader), log)


def ask_location(args: argparse.Namespace) -> tuple[Path, LocalHub | None]:
    """Select a session log using local discovery, without reading a token or probing a hub."""
    from agent_hub_common.discovery import DiscoveryError, find_hub

    if (args.hub_url or args.token_file) and (args.hub or not args.sessions_dir):
        raise Usage("ask uses --hub for local discovery or --sessions-dir with --token-file")
    sessions = Path(args.sessions_dir).expanduser() if args.sessions_dir else None
    if sessions is not None and not args.hub:
        return sessions, None
    try:
        hub = find_hub(Path.cwd(), cleared_environment(), selector=args.hub, list_hubs=False)
    except DiscoveryError as exc:
        raise Usage(f"{exc}; select a hub with --hub or specify --sessions-dir") from None
    assert isinstance(hub, LocalHub)
    return sessions if sessions is not None else hub.state_dir / "sessions", hub


def ask_token_file(
    args: argparse.Namespace, sessions: Path, hub: LocalHub | None, saved_hub_id: object
) -> tuple[Path, Path | None]:
    """Resolve the token path and any local evidence directory from offline records."""
    from agent_hub_common.discovery import DiscoveryError, is_legacy_state_dir, read_hub_json

    if args.token_file:
        token = Path(args.token_file).expanduser().absolute()
        return token, token.parent if is_legacy_state_dir(token.parent) else None
    state = hub.state_dir if hub else sessions.resolve().parent
    token = None
    info = hub.info if hub else None
    if hub is None and sessions.name == "sessions":
        try:
            info = read_hub_json(state)
        except DiscoveryError as exc:
            raise Usage(str(exc)) from None
    if info is not None:
        if saved_hub_id and saved_hub_id != info.get("hub_id"):
            raise Usage(
                "the saved session belongs to a different hub; check --hub and --sessions-dir"
            )
        recorded = info.get("token_file")
        if hub:
            token = hub.token_file
        elif isinstance(recorded, str) and recorded:
            token = Path(recorded)
        elif is_legacy_state_dir(state):
            token = state / "token"
        elif state.name == "state":
            token = state.parent / "token" / "token"
    if token is None or not token.is_absolute():
        raise Usage(
            "cannot resolve the hub token path for Claude Code ask; use --hub for local "
            "discovery or supply --sessions-dir with --token-file"
        )
    return token, state


def ask_claude_grants(
    workdir: Path,
    token_file: Path,
    evidence_dirs: tuple[Path, ...],
    uv_cache: Path | None,
    *,
    preflight_overridden: bool,
) -> list[str]:
    """Deny the token directory, or the token file when it shares an evidence directory."""
    token_file = token_file.resolve()
    token_dir = token_file.parent
    deny_file_only = any(
        directory.resolve().is_relative_to(token_dir) for directory in evidence_dirs
    )
    deny_path = token_file if deny_file_only else token_dir
    prepare_sandbox_caches("claude-code", uv_cache)
    flag, raw = grants("claude-code", workdir, token_file, uv_cache)
    settings = json.loads(raw)
    sandbox = settings["sandbox"]
    sandbox["filesystem"]["denyRead"] = [str(deny_path)]
    sandbox["allowUnsandboxedCommands"] = False
    if preflight_overridden:
        sandbox["failIfUnavailable"] = False

    # Built-in file tools use permission rules outside the shell sandbox.
    absolute = deny_path.as_posix()
    if deny_path.drive and not absolute.startswith("/"):
        absolute = f"/{deny_path.drive[0].lower()}{absolute[2:]}"
    suffix = "" if deny_file_only else "/**"
    settings["permissions"] = {"deny": [f"Read(/{absolute}{suffix})"]}
    return [flag, json.dumps(settings, separators=(",", ":"))]


def post_run_command(checkout: Path, run_id: str) -> str:
    """The manual post-run command for this run, as a pasteable line."""

    return command_line(
        [
            "uv",
            "run",
            "--locked",
            "--project",
            str(ROOT),
            "python",
            str(SCRIPTS / "agent-launcher.py"),
            "post-run",
            "--hub",
            str(checkout),
            "--run",
            run_id,
        ]
    )


def read_post_run_record(run_dir: Path, hint: str) -> tuple[Path, dict[str, Any]]:
    """Read ``post-run/record.json`` for the review follow-up, or refuse with a next step."""

    path = run_dir / "post-run" / "record.json"
    missing = f"No post-run record at {path}. Run post-run for this run first: {hint}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Usage(missing) from None
    except (OSError, ValueError) as exc:
        raise Usage(
            f"{path} is unreadable ({exc}); rerun post-run or ask the recorded agent by hand."
        ) from None
    if not isinstance(raw, dict):
        raise Usage(f"{path} does not describe a review; rerun post-run.")
    return path, raw


def open_asked_conversation(
    args: argparse.Namespace,
    extra: list[str],
    tools: Tools,
    *,
    agent: str,
    label: str,
    harness: str,
    conversation: str,
    workdir: Path,
    start_dir: Path,
    model: str,
    effort: str,
    token: Path | None,
    evidence_dirs: tuple[Path, ...],
    uv_cache: Path | None,
    allow_unsandboxed: bool,
) -> int:
    """Launch one interactive conversation with its hub tools off and its sandbox kept."""

    program = program_for(tools, harness)
    oc_v2 = harness == "opencode" and is_opencode_v2(program, os.environ, start_dir)
    if harness == "opencode" and oc_v2 and args.fork:
        raise Usage(
            "OpenCode 2.x interactive CLI does not support --fork (only `opencode run --fork` "
            "does); omit --fork or fork non-interactively first"
        )
    preflight = sandbox_preflight(harness, agent=agent, allow_unsandboxed=allow_unsandboxed)
    if token is not None:
        warn_windows_sandbox(agent, harness)
        granted = ask_claude_grants(
            start_dir,
            token,
            evidence_dirs,
            uv_cache,
            preflight_overridden=preflight is not None and preflight.status == "overridden",
        )
    else:
        prepare_sandbox_caches(harness, uv_cache)
        granted = grants(harness, start_dir, None, uv_cache)
        if harness == "codex":
            say(
                "WARNING: Codex ask uses workspace-write grants. "
                "The launcher does not deny reads of the hub token."
            )
        else:
            say(
                "WARNING: OpenCode ask uses interactive tool permissions without a launcher "
                "sandbox or hub token read deny."
            )
    argv = interactive_resume(
        harness,
        program,
        model_flags(harness, model, effort, interactive=True, opencode_v2=oc_v2),
        granted,
        permissions(harness, args.safe_mode),
        extra,
        conversation,
        ask=True,
        fork=args.fork,
        opencode_v2=oc_v2,
    )
    env = common.launch_environment(
        start_dir,
        cleared_environment()
        | (
            opencode_environment(effort, safe=args.safe_mode, no_hub=True, model=model, v2=oc_v2)
            if harness == "opencode"
            else {}
        ),
    )
    print(
        f"Ask {label} ({harness}): conversation {conversation}; working directory {workdir}; "
        f"hub tools are unavailable; permissions: "
        f"{'safe-mode' if args.safe_mode else 'run permissions'}; harness arguments: {extra!a}.",
        flush=True,
    )
    try:
        return subprocess.call(argv, cwd=start_dir, env=env)
    except KeyboardInterrupt:
        return common.EXIT_INTERRUPTED


def ask(args: argparse.Namespace, extra: list[str], tools: Tools) -> int:
    """Open a saved conversation with its hub tools off; no hub, no run file changes."""

    if args.agent == "post-run":
        return ask_post_run(args, extra, tools)
    if args.run:
        raise Usage(
            "--run selects a run's post-run record; write `ask post-run --run RUN` for the "
            "review follow-up, or omit --run for a saved agent conversation."
        )
    sessions, hub = ask_location(args)
    log = log_path(sessions, args.agent)
    saved = saved_settings(log, args.agent)
    harness = str(saved["harness"])
    if harness not in ASK_HARNESSES:
        raise Usage(
            f"{harness} has no tested flag or variable that switches its robomate MCP server "
            "off for one launch, so asking would leave the hub tools live. Open the recorded "
            "conversation by hand with the robomate server absent from a separate profile, or "
            "stop the agent and use `resume` for hub work; see "
            "docs/development/agent-recovery.md#asking-an-agent"
        )
    try:
        # One harness per log: start sets an earlier harness's log aside.
        selected = saved_conversation(log, args.agent, harness, args.conversation_id)
    except ValueError as exc:
        raise Usage(str(exc)) from None
    workdir = Path(saved["workdir"])
    model, effort = str(saved.get("model") or ""), str(saved.get("effort") or "")
    start_dir = workdir if workdir.is_dir() else Path.cwd()
    claude_token = (
        ask_token_file(args, sessions, hub, saved.get("hub_id"))
        if harness == "claude-code"
        else None
    )
    evidence = (
        (sessions,)
        if claude_token is None or claude_token[1] is None
        else (sessions, claude_token[1])
    )
    return open_asked_conversation(
        args,
        extra,
        tools,
        agent=args.agent,
        label=args.agent,
        harness=harness,
        conversation=selected,
        workdir=workdir,
        start_dir=start_dir,
        model=model,
        effort=effort,
        token=claude_token[0] if claude_token is not None else None,
        evidence_dirs=evidence,
        uv_cache=saved_identity(saved, harness, model, effort).uv_cache,
        allow_unsandboxed=args.allow_unsandboxed,
    )


def ask_post_run(args: argparse.Namespace, extra: list[str], tools: Tools) -> int:
    """Open the conversation the run's post-run review ran in, with its hub tools off."""

    if args.conversation_id:
        raise Usage(
            "ask post-run takes no conversation ID: it reads the run's post-run/record.json. "
            "Use `ask <agent> <ID>` for a conversation you already know."
        )
    if args.hub_url or args.token_file or args.sessions_dir:
        raise Usage(
            "ask post-run reads the selected run's record; select the hub with --hub and the "
            "run with --run instead of --hub-url, --token-file or --sessions-dir."
        )
    hub, run_id, _, _ = resolve_local_hub_and_run(args, cleared_environment())
    run_dir = (hub.state_dir / "runs" / run_id).resolve()
    read_run_manifest(run_dir, run_id, hub.hub_id)
    hint = post_run_command(hub.checkout, run_id)
    record_path, record = read_post_run_record(run_dir, hint)
    harness = record.get("harness")
    agent = record.get("agent")
    known_agent = isinstance(agent, str) and agent in POST_RUN_AGENTS
    label = f"post-run reviewer ({agent})" if known_agent else "the post-run reviewer"
    if not isinstance(harness, str) or not harness:
        raise Usage(f"{record_path} records no harness; rerun {hint} and retry.")
    if harness not in ASK_HARNESSES:
        raise Usage(
            f"The post-run review used {harness}, which has no tested launch with its hub tools "
            f"off. Rerun `post-run --agent fresh --harness claude` (or codex), or open the "
            "conversation by hand in a separate profile; see "
            "docs/development/agent-recovery.md#asking-an-agent"
        )
    conversation = record.get("conversation_id")
    if not isinstance(conversation, str) or not conversation:
        note = record.get("conversation_note")
        detail = f" ({note})" if isinstance(note, str) and note.strip() else ""
        next_step = (
            f"ask {agent} <ID>"
            if known_agent
            else "ask <agent> <ID> after rerunning post-run with a saved agent"
        )
        raise Usage(
            f"The post-run record has no conversation ID{detail}. Rerun {hint} and retry, or "
            f"find the review's exact ID and use `{next_step}`."
        )
    if not exact_id(harness, conversation):
        raise Usage(
            f"The post-run record's conversation ID {conversation!r} is not an exact {harness} "
            f"ID. Rerun {hint}, or supply the exact ID with `ask <agent> <ID>`."
        )
    recorded_workdir = record.get("workdir")
    workdir = (
        Path(recorded_workdir).expanduser()
        if isinstance(recorded_workdir, str) and recorded_workdir.strip()
        else hub.checkout
    )
    start_dir = workdir if workdir.is_dir() else hub.checkout.resolve()
    model = record.get("model") if isinstance(record.get("model"), str) else ""
    effort = record.get("effort") if isinstance(record.get("effort"), str) else ""
    recorded_override = record.get("unsandboxed_override") is True or (
        record.get("isolation") == "unsandboxed"
    )
    return open_asked_conversation(
        args,
        extra,
        tools,
        agent=str(agent) if known_agent else "post-run",
        label=label,
        harness=harness,
        conversation=conversation,
        workdir=workdir,
        start_dir=start_dir,
        model=model,
        effort=effort,
        token=hub.token_file if harness == "claude-code" else None,
        evidence_dirs=(hub.state_dir, hub.state_dir / "sessions"),
        uv_cache=None,
        allow_unsandboxed=args.allow_unsandboxed or recorded_override,
    )


def codex_mcp_off_flags(
    argv: list[str], *, environment: dict[str, str], cwd: str, remedy: str
) -> list[str]:
    """Disable discovered servers and verify the effective config before startup.

    mcp_servers={} merges rather than clears on codex-cli 0.167.0 (#496).
    Probe in the same directory/environment with the same CLI settings as startup.
    Never print the returned config: transports may contain credentials.
    """

    def servers(flags: list[str]) -> list[dict[str, Any]]:
        try:
            response = subprocess.run(
                [*argv, *flags, "mcp", "list", "--json"],
                cwd=cwd,
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
                timeout=30,
            )
            entries = json.loads(response.stdout)
            if not isinstance(entries, list) or any(
                not isinstance(entry, dict)
                or not isinstance(entry.get("name"), str)
                or not entry["name"]
                or not isinstance(entry.get("enabled"), bool)
                for entry in entries
            ):
                raise ValueError("invalid MCP listing")
            return entries
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, IndexError) as exc:
            detail = f" ({type(exc).__name__})"
            if isinstance(exc, subprocess.CalledProcessError):
                stderr = exc.stderr if isinstance(exc.stderr, str) else ""
                excerpt = ascii(stderr[-200:])
                detail = f" (exit {exc.returncode}; stderr: {excerpt})"
            raise Usage(
                "Codex MCP configuration probe failed"
                + detail
                + "; check the Codex configuration and version; "
                + remedy
            ) from None

    flags = []
    table = []
    special = False
    for entry in servers([]):
        name = entry["name"]
        table.append(json.dumps(name, ensure_ascii=False) + "={enabled=false}")
        if re.fullmatch(r"[A-Za-z0-9_-]+", name):
            override = f"mcp_servers.{name}.enabled=false"
        else:
            # Codex splits dotted CLI keys literally, even inside quotes. A
            # quoted inline-table key preserves dots and other special characters.
            special = True
            continue
        flags += ["-c", override]
    if special:
        # Keep all names in this override: a whole-table assignment supersedes
        # earlier dotted overrides in the CLI layer before it merges user config.
        flags = ["-c", "mcp_servers={" + ",".join(table) + "}"]
    if any(entry["enabled"] for entry in servers(flags)):
        raise Usage(remedy)
    return flags


def doctor_codex_mcp_flags(argv: list[str], *, environment: dict[str, str], cwd: str) -> list[str]:
    return codex_mcp_off_flags(
        argv,
        environment=environment,
        cwd=cwd,
        remedy="cannot verify Codex has no enabled MCP servers; retry with --clean-login",
    )


def doctor_grant_path(value: str | Path) -> Path:
    """A consultation grant path; a wildcard would grant more than the named file."""
    path = Path(value)
    if "*" in path.as_posix() or "?" in path.as_posix():
        raise Usage("OpenCode consultation directory grants cannot contain wildcards")
    return path


def v2_path_asks(action: str, path: Path) -> list[dict[str, str]]:
    """Ask for ``action`` on a path and its descendants, after any earlier allow."""
    pattern = path.as_posix().rstrip("/")
    return [
        {"action": action, "resource": pattern, "effect": "ask"},
        {"action": action, "resource": f"{pattern}/*", "effect": "ask"},
    ]


def doctor_opencode_environment(
    environment: dict[str, str],
    profile: Path,
    write_roots: list[str],
    *,
    read_grants: Sequence[str] = (),
    model: str = "",
    effort: str = "",
    v2: bool = False,
) -> dict[str, str]:
    environment = {
        key: value for key, value in environment.items() if not key.startswith("OPENCODE_")
    }
    # Config and data are distinct in OpenCode. Isolate both to keep user,
    # project and account-level config away from this consultation.
    for name in ("CONFIG", "DATA", "STATE", "CACHE"):
        environment[f"XDG_{name}_HOME"] = str(profile / name.lower())
    environment["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
    environment["OPENCODE_DISABLE_CLAUDE_CODE"] = "1"
    if v2:
        from opencode_headless import V2_FS_TOOLS, v2_root_allows

        rules: list[dict[str, str]] = [{"action": "*", "resource": "*", "effect": "ask"}]
        for root in write_roots:
            path = doctor_grant_path(root)
            for tool in (*V2_FS_TOOLS, "external_directory"):
                rules.extend(v2_root_allows(tool, path))
        for grant in read_grants:
            # OpenCode gates an outside file on its parent directory (#881): the
            # external-directory resource is ``<dir>/*``. Allow that gate and
            # the read only; edit and write still ask.
            target = doctor_grant_path(grant)
            gate = target if target.is_dir() else target.parent
            rules.extend(v2_root_allows("external_directory", gate))
            rules.extend(v2_root_allows("read", target))
            # The grant can sit under an allowed write root, whose earlier allow
            # would otherwise make it writable; override exactly this path.
            for tool in ("edit", "write"):
                rules.extend(v2_path_asks(tool, target))
        for tool in (*V2_FS_TOOLS, "external_directory"):
            # After every allow, so a path that traverses out of a granted root
            # can never inherit it (#783).
            for traversal in ("..", "../*", "*/..", "*/../*"):
                rules.append({"action": tool, "resource": traversal, "effect": "ask"})
        content: dict[str, Any] = {
            "mcp": {"servers": {}},
            "agents": {"build": {"permissions": rules}},
        }
        if model:
            content["model"] = f"{model}#{effort}" if effort and "#" not in model else model
        environment["OPENCODE_CONFIG_CONTENT"] = json.dumps(content)
        return environment
    # OpenCode 1.x is deprecated (#518) and keeps its existing keyed grants.
    external = {"*": "ask"}
    for root in write_roots:
        pattern = doctor_grant_path(root).as_posix().rstrip("/")
        external[pattern] = external[f"{pattern}/*"] = "allow"
    environment["OPENCODE_CONFIG_CONTENT"] = json.dumps(
        {"mcp": {}, "permission": {"*": "ask", "external_directory": external}}
    )
    return environment


def doctor_opencode_sign_in(profile: Path, provider: str) -> str:
    """How the operator signs Denise's isolated OpenCode profile in."""
    return (
        "Fix or sign in to that profile: with XDG_CONFIG_HOME="
        f"{profile / 'config'}, XDG_DATA_HOME={profile / 'data'}, XDG_STATE_HOME="
        f"{profile / 'state'} and XDG_CACHE_HOME={profile / 'cache'} set, run `opencode "
        f"--standalone` and use /connect, or run `opencode auth login {provider}`; then run "
        "doctor again."
    )


def verify_doctor_opencode_model(
    program: list[str],
    environment: dict[str, str],
    workdir: Path,
    model: str,
    *,
    profile: Path,
    v2: bool,
) -> None:
    """Refuse before launch unless the per-run profile can use the requested model.

    OpenCode silently falls back to an available model when the requested one
    is not usable in the profile (#881). ``opencode models --standalone`` lists
    the models this isolated profile can actually run, so a requested model must
    be verified against that list before the consultation opens.
    """
    if not v2:
        # 1.x is deprecated (#518); its ``models`` probe has no ``--standalone``
        # and could consult the shared service instead of this profile.
        return
    wanted = model.split("#", 1)[0].strip()
    if "/" not in wanted:
        return
    provider = wanted.split("/", 1)[0]
    remedy = doctor_opencode_sign_in(profile, provider)
    try:
        probe = subprocess.run(
            [*program, "models", "--standalone"],
            cwd=workdir,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        raise Usage(
            f"could not verify that Denise's OpenCode profile {profile} can use model "
            f"{wanted!r}: `opencode models --standalone` failed or timed out. {remedy}"
        ) from None
    if probe.returncode != 0:
        raise Usage(
            f"could not verify that Denise's OpenCode profile {profile} can use model "
            f"{wanted!r}: `opencode models --standalone` exited {probe.returncode}. {remedy}"
        )
    listed = {
        entry
        for entry in (line.strip() for line in probe.stdout.splitlines())
        if "/" in entry and not any(character.isspace() for character in entry)
    }
    if not listed:
        raise Usage(
            f"could not verify that Denise's OpenCode profile {profile} can use model "
            f"{wanted!r}: `opencode models --standalone` listed no models. {remedy}"
        )
    if wanted in listed:
        return
    raise Usage(
        f"Denise's OpenCode profile {profile} cannot use model {wanted!r}: provider "
        f"{provider!r} did not list it. Check the model identifier and provider login. {remedy}"
    )


def verify_doctor_opencode_mcp(
    program: list[str],
    environment: dict[str, str],
    workdir: Path,
    *,
    v2: bool = False,
    context: str = "doctor",
) -> None:
    from opencode_headless import OpenCodeConfigError, read_config_with_version

    try:
        config, schema = read_config_with_version(program, environment, workdir, standalone=v2)
    except OpenCodeConfigError:
        raise Usage(
            "could not verify OpenCode's MCP config; check `opencode debug config` support"
        ) from None
    mcp = config.get("mcp", {})
    if not isinstance(mcp, dict):
        raise Usage(
            "OpenCode's effective config has enabled or unknown MCP entries; check managed "
            f"or {context} profile config, or choose another {context} harness"
        )
    if schema >= 2 or "servers" in mcp:
        servers = mcp.get("servers", {})
        bad = not isinstance(servers, dict) or any(
            not isinstance(server, dict) or server.get("disabled") is not True
            for server in servers.values()
        )
    else:
        bad = any(
            not isinstance(server, dict) or server.get("enabled") is not False
            for server in mcp.values()
        )
    if bad:
        raise Usage(
            "OpenCode's effective config has enabled or unknown MCP entries; check managed "
            f"or {context} profile config, or choose another {context} harness"
        )


def write_doctor_json(path: Path, contents: dict[str, Any]) -> None:
    """Replace a generated doctor profile file without exposing partial JSON."""
    path.parent.mkdir(parents=True, mode=agent_dir_mode(), exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as f:
        temporary = Path(f.name)
        json.dump(contents, f)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def doctor_remote_workers(values: list[str]) -> dict[str, str]:
    workers = {}
    for value in values:
        name, _, host = value.partition("=")
        try:
            validate_agent_name(name)
        except ValueError as exc:
            raise Usage(f"--remote-worker {exc}") from None
        if not host.strip() or name in workers:
            raise Usage("--remote-worker expects AGENT=HOST, once per remote worker")
        workers[name] = host.strip()
    return workers


def same_path(left: str | Path, right: str | Path) -> bool:
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))


def infer_run_directory(cwd: Path) -> tuple[Any, str, Path] | None:
    """Resolve ``(LocalHub, run_id, run_dir)`` when ``cwd`` is inside ``<state>/runs/<id>/``."""

    from agent_hub_common.discovery import (
        DiscoveryError,
        LocalHub,
        hub_checkout,
        is_legacy_state_dir,
        read_hub_json,
    )

    resolved = cwd.resolve()
    for candidate in (resolved, *resolved.parents):
        if candidate.parent.name != "runs" or not _RUN_ID.fullmatch(candidate.name):
            continue
        state_dir = candidate.parent.parent
        if not (state_dir / "hub.json").is_file():
            continue
        try:
            info = read_hub_json(state_dir)
        except DiscoveryError as exc:
            raise Usage(f"{exc}. Restore {state_dir / 'hub.json'} first.") from None
        if info is None:
            continue
        checkout = hub_checkout(info)
        if checkout is None and is_legacy_state_dir(state_dir):
            checkout = state_dir.parent
        if checkout is None:
            raise Usage(
                f"{state_dir / 'hub.json'} names no checkout; "
                "select a local hub with --hub <checkout>"
            )
        token = (
            state_dir / "token"
            if is_legacy_state_dir(state_dir)
            else state_dir.parent / "token" / "token"
        )
        return LocalHub(checkout, info, state_dir, token), candidate.name, candidate
    return None


def resolve_local_hub_and_run(
    args: argparse.Namespace, environment: Mapping[str, str]
) -> tuple[Any, str, dict[str, str], dict[str, str]]:
    """Resolve hub and run ID for an offline command, printing inferred choices."""

    from agent_hub_common.discovery import DiscoveryError, LocalHub, find_hub

    cwd = Path.cwd().resolve()
    inferred = infer_run_directory(cwd)
    if inferred is not None:
        inferred_hub, inferred_run, inferred_run_dir = inferred
        if args.hub:
            try:
                hub = find_hub(cwd, environment, selector=args.hub, list_hubs=False)
            except DiscoveryError as exc:
                raise Usage(
                    f"{exc}. Select a local hub with --hub <checkout>; "
                    "restore its local state if missing."
                ) from None
            assert isinstance(hub, LocalHub)
            id_mismatch = bool(
                hub.hub_id and inferred_hub.hub_id and hub.hub_id != inferred_hub.hub_id
            )
            if not same_path(hub.state_dir, inferred_hub.state_dir) or id_mismatch:
                raise Usage(
                    f"--hub {args.hub} selects {hub.label()} ({hub.state_dir}), which conflicts "
                    f"with the current run directory's {inferred_hub.label()} "
                    f"({inferred_hub.state_dir}); omit --hub or run from outside that run directory"
                )
            hub_selection = {"source": "explicit", "reason": f"--hub {args.hub}"}
        else:
            hub = inferred_hub
            reason = f"from run directory {cwd}"
            hub_selection = {"source": "cwd_run_dir", "reason": reason}
            print(f"{args.action}: using {hub.label()} ({reason})", flush=True)
        if args.run:
            if args.run != inferred_run:
                raise Usage(
                    f"--run {args.run} conflicts with the current run directory's run "
                    f"{inferred_run} ({inferred_run_dir}); pass --run {inferred_run} or run "
                    "from outside that run directory"
                )
            run_id = args.run
            run_selection = {"source": "explicit", "reason": f"--run {args.run}"}
        else:
            run_id = inferred_run
            reason = f"from current directory {cwd}"
            run_selection = {"source": "cwd_run_dir", "reason": reason}
            print(f"{args.action}: using run {run_id} ({reason})", flush=True)
    else:
        try:
            hub = find_hub(cwd, environment, selector=args.hub, list_hubs=False)
        except DiscoveryError as exc:
            raise Usage(
                f"{exc}. Select a local hub with --hub <checkout>; "
                "restore its local state if missing."
            ) from None
        assert isinstance(hub, LocalHub)
        hub_selection = (
            {"source": "explicit", "reason": f"--hub {args.hub}"}
            if args.hub
            else {"source": "checkout", "reason": f"from checkout {hub.checkout}"}
        )
        run_id = args.run or ""
        run_selection = {"source": "explicit", "reason": f"--run {run_id}"} if run_id else {}

    runs = hub.state_dir / "runs"
    available = (
        sorted(p.name for p in runs.iterdir() if (p / "manifest.json").is_file())
        if runs.is_dir()
        else []
    )
    if run_id:
        if not _RUN_ID.fullmatch(run_id) or run_id not in available:
            raise Usage(
                f"run {run_id!r} has no manifest in {runs}. Select one of this hub's runs with "
                f"--run: {', '.join(available) or '(none)'}. "
                f"The {args.action} command never creates a run."
            )
        return hub, run_id, hub_selection, run_selection

    if len(available) == 1:
        run_id = available[0]
        reason = f"the only run under {hub.label()}"
        print(f"{args.action}: using run {run_id} ({reason})", flush=True)
        return hub, run_id, hub_selection, {"source": "only_run", "reason": reason}

    if len(available) > 1:
        not_done: list[tuple[str, str]] = []
        for candidate in available:
            try:
                data = json.loads((runs / candidate / "manifest.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                not_done.append((candidate, "unreadable"))
                continue
            status = data.get("status") if isinstance(data, dict) else None
            if status not in ("done", "abandoned"):
                not_done.append((candidate, str(status or "unknown")))
        if len(not_done) == 1:
            run_id, status_label = not_done[0]
            reason = f"the only unfinished run under {hub.label()} (status {status_label})"
            print(f"{args.action}: using run {run_id} ({reason})", flush=True)
            return hub, run_id, hub_selection, {"source": "only_unfinished", "reason": reason}

    raise Usage(
        f"no --run given. Select one of this hub's runs with --run: "
        f"{', '.join(available) or '(none)'}. The {args.action} command never creates a run."
    )


def read_run_manifest(run_dir: Path, run_id: str, hub_id: str | None) -> dict[str, Any]:
    try:
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Usage(
            f"{run_dir / 'manifest.json'} is unreadable ({exc}); restore it first"
        ) from None
    if not isinstance(manifest, dict) or manifest.get("run_id") != run_id:
        raise Usage(f"{run_dir / 'manifest.json'} does not describe run {run_id}; restore it first")
    manifest_hub = manifest.get("hub")
    saved_id = manifest_hub.get("hub_id") if isinstance(manifest_hub, dict) else None
    if saved_id and hub_id and saved_id != hub_id:
        raise Usage(
            f"run {run_id} records hub {saved_id}, but the selected hub is {hub_id}; "
            "select the owning checkout with --hub or restore the matching manifest"
        )
    return manifest


class DoctorInterrupted(Exception):
    def __init__(self, signum: int) -> None:
        self.signum = signum


@contextmanager
def doctor_signals() -> Iterator[None]:
    previous = {}
    interrupted = False

    def interrupt(signum: int, _frame: Any) -> None:
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise DoctorInterrupted(signum)

    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)
    try:
        for signum in signals:
            previous[signum] = signal.signal(signum, interrupt)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def opencode_share_consent(data: Path, provider: str | None, skip_warning: bool) -> bool:
    print(
        f"OpenCode login: {provider or 'all stored integrations'}. "
        f"Ephemeral destination: {data}. Denise and processes running as your OS user "
        "can access the copy during this consultation. The launcher removes it on exit "
        "or sweeps it after a crash.",
        flush=True,
    )
    if skip_warning:
        return True
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise Usage(
            "OpenCode login sharing needs an interactive terminal. "
            "Use --no-warning-on-shared-credentials to share without prompting, or "
            "--clean-login to use a separate login."
        )
    try:
        return input(
            "Share this OpenCode login into Denise's ephemeral profile? [y/N] "
        ).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def doctor_credential_metadata(
    mode: str, provider: str | None = None, *, prompt_skipped: bool = False
) -> dict[str, Any]:
    return {
        "mode": mode,
        "provider": provider,
        "prompt_skipped": prompt_skipped,
        "consented_at": datetime.now(UTC).isoformat()
        if mode == "imported" and not prompt_skipped
        else None,
    }


@contextmanager
def doctor_shared_data(
    data: Path,
    provider: str | None,
    program: list[str],
    source: dict[str, str],
    environment: dict[str, str],
    workdir: Path,
) -> Iterator[None]:
    credentials: list[tuple[str, str]] = []
    try:
        doctor_cleanup.create_pending(data, provider)
    except OSError as exc:
        raise Usage(f"Could not prepare private OpenCode login storage at {data}: {exc}") from None
    try:
        environment["XDG_DATA_HOME"] = str(data)
        try:
            copied = doctor_auth.transfer_opencode_login(
                program, source, environment, workdir, provider
            )
        except (OSError, subprocess.SubprocessError):
            copied = False
        if not copied:
            raise Usage(
                "Could not share the OpenCode login. Check your OpenCode login or retry "
                "with --clean-login and sign in using /connect."
            )
        credentials = doctor_auth.imported_credentials(data)
        try:
            doctor_cleanup.write_pending(data, provider, [key for _, key in credentials])
        except OSError:
            raise Usage(f"Could not update the OpenCode cleanup marker at {data}.") from None
        yield
    finally:
        try:
            remaining = doctor_auth.imported_credentials(data)
            doctor_auth.logout_credentials(
                program, list(dict.fromkeys([*credentials, *remaining])), environment, workdir
            )
        finally:
            try:
                doctor_cleanup.remove_pending(data)
            except OSError:
                say(f"Could not remove OpenCode login storage {data}. Cleanup will retry later.")


def verify_doctor_agy_login(program: list[str], environment: dict[str, str], cwd: Path) -> None:
    try:
        status = subprocess.run(
            [*program, "login", "--status"],
            cwd=cwd,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        ).returncode
    except (OSError, subprocess.SubprocessError):
        status = 1
    if status:
        raise Usage(
            "AntiGravity login could not be verified. Run `agy login` or "
            "`agy login --no-browser`. On headless Linux, check D-Bus and the "
            "Secret Service keyring, or configure AGY_ADC_AUTH."
        )
    print(
        "AntiGravity uses the OS keyring for this consultation. No login files are copied.",
        flush=True,
    )


def call_shared_doctor(argv: list[str], cwd: str, environment: dict[str, str]) -> int:
    child = subprocess.Popen(argv, cwd=cwd, env=environment)
    try:
        return child.wait()
    except DoctorInterrupted:
        if child.poll() is None:
            if os.name == "nt":
                stop_post_run_child(child)
            else:
                identity = common.posix_process_identity(child.pid)
                descendants = common.collect_descendants(child.pid)
                with suppress(ProcessLookupError):
                    child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
                common.terminate_descendants(
                    descendants, root_pid=child.pid, root_identity=identity
                )
        raise


def doctor(args: argparse.Namespace, extra: list[str], tools: Tools) -> int:
    doctor_cleanup.sweep_pending()
    try:
        with ExitStack() as stack:
            return launch_doctor(args, extra, tools, stack)
    except DoctorInterrupted as exc:
        return 128 + exc.signum


def launch_doctor(
    args: argparse.Namespace, extra: list[str], tools: Tools, stack: ExitStack
) -> int:
    """Denise's optional entry: local reads only, no join, no MCP, no supervision."""

    if extra:
        raise Usage("doctor does not accept --harness-args; use --model, --effort or --clean-login")
    environment = cleared_environment()
    hub, run_id, hub_selection, run_selection = resolve_local_hub_and_run(args, environment)
    run_dir = hub.state_dir / "runs" / run_id
    manifest = read_run_manifest(run_dir, run_id, hub.hub_id)
    try:
        persisted = denise.load_joined_settings(run_dir)
    except ValueError as exc:
        if not args.harness:
            raise Usage(
                f"{exc}. Fix or remove it, or pass --harness claude|codex|opencode|antigravity."
            ) from None
        say(f"warning: ignoring unreadable saved Denise settings ({exc}); using explicit flags")
        persisted = None
    try:
        settings, used_persisted = denise.resolve_doctor_settings(
            persisted,
            harness=args.harness,
            model=args.model,
            effort=args.effort,
            clean_login=args.clean_login,
            no_warning_on_shared_credentials=args.no_warning_on_shared_credentials,
        )
    except ValueError as exc:
        raise Usage(str(exc)) from None
    if used_persisted:
        source = persisted.get("settings_from") if persisted else ""
        origin = f" (from {source})" if source and source != "none" else ""
        print(
            f"doctor: using saved Denise settings{origin}: {', '.join(used_persisted)}",
            flush=True,
        )
    if note := settings.get("effort_note"):
        print(f"doctor: {note}", flush=True)
    harness = settings["harness"]
    effective_clean_login = bool(settings["clean_login"])
    profile_name = "claude" if harness == "claude-code" else harness
    target = Path(args.target).expanduser().resolve() if args.target else hub.checkout.resolve()
    target_common = denise.git_common_dir(target) if target.is_dir() else None
    if args.target and not target_common:
        raise Usage(f"--target {target} is not a Git checkout; pass the actual checkout root")
    program = program_for(tools, harness)
    if not shutil.which(program[0], path=environment.get("PATH")):
        raise Usage(f"{program[0]} was not found; install {harness} or put it on PATH")
    oc_v2 = harness == "opencode" and is_opencode_v2(program, environment)
    if harness == "opencode" and settings["effort"]:
        effort = settings["effort"]
        if not oc_v2 or not settings["model"]:
            reason = "OpenCode is not 2.x" if not oc_v2 else "no model was supplied"
            settings["effort_note"] = (
                f"Denise uses the opencode default effort; the consultation omits effort "
                f"{effort!r} because {reason}"
            )
            settings["effort"] = ""
            print(f"doctor: {settings['effort_note']}", flush=True)
        elif "#" in settings["model"]:
            settings["effort_note"] = (
                f"the model already specifies a variant; omitting effort {effort!r}. "
                "The model variant is passed but not yet confirmed in an interactive session "
                "(see #783)"
            )
            settings["effort"] = ""
            print(f"doctor: {settings['effort_note']}", flush=True)
        else:
            print(
                "doctor: the effort variant is passed to OpenCode but is not yet confirmed "
                "in an interactive session (see #783)",
                flush=True,
            )
    context = denise.build_joined_context(
        manifest,
        run_dir=run_dir,
        state_dir=hub.state_dir,
        sessions_dir=Path(args.sessions_dir) if args.sessions_dir else hub.state_dir / "sessions",
        hub_checkout=hub.checkout,
        target=target,
        target_common=target_common,
        tooling_root=ROOT,
        settings=settings,
        remote_workers=doctor_remote_workers(args.remote_worker),
        run_selection=run_selection,
        hub_selection=hub_selection,
    )
    doctor_dir = context["doctor"]
    source_environment = environment
    environment = common.launch_environment(
        doctor_dir["workdir"],
        {
            key: value
            for key, value in environment.items()
            if key not in ("AGENT_NAME", "AGENT_RUNTIME") and not key.startswith("HUB_")
        },
    )
    environment |= {key: doctor_dir["tmp"] for key in ("TMPDIR", "TEMP", "TMP")}
    write_roots = [
        root["path"] for root in context["access_inventory"]["roots"] if root["mode"] == "write"
    ]
    # Denise's first actions read the guide and the run's logs, which sit outside
    # the write roots; grant those reads without granting their checkouts (#881).
    read_grants = [
        item["path"]
        for item in (context["tooling"]["guide"], context["run"].get("logs_dir") or {})
        if item.get("access") == "present" and item.get("path")
    ]
    login = ""
    if effective_clean_login or harness in denise.ISOLATED_HARNESSES:
        # Separate homes keep authentication and MCP configuration scoped to this run.
        profile = Path(doctor_dir["configs"]) / profile_name
        doctor_dir["profile"] = str(profile)
        profile.mkdir(parents=True, mode=agent_dir_mode(), exist_ok=True)
        if harness == "codex":
            (profile / "config.toml").write_text(
                "# Denise's clean doctor profile: no MCP servers or approval overrides.\n",
                encoding="utf-8",
            )
            environment["CODEX_HOME"] = str(profile)
            if not (profile / "auth.json").is_file():
                login = f"Log in to Denise's clean profile: CODEX_HOME={profile} codex login"
        elif harness == "claude-code":
            environment["CLAUDE_CONFIG_DIR"] = str(profile)
            login = f"Denise's clean Claude Code profile is {profile}: use /login to log in."
        elif harness == "opencode":
            environment = doctor_opencode_environment(
                environment,
                profile,
                write_roots,
                read_grants=read_grants,
                model=settings["model"],
                effort=settings["effort"],
                v2=oc_v2,
            )
            login = (
                f"Denise's OpenCode profile is {profile}. Use /connect if a provider needs login."
            )
            context["access_inventory"]["enforcement"] = (
                "OpenCode 2.x ordered tool permissions with --standalone profile isolation; "
                "the Denise guide and the run's logs are read-only grants; shell commands "
                "require operator review and retain OS access"
                if oc_v2
                else "OpenCode external directory tool grants; shell commands require operator "
                "review and retain OS access"
            )
        else:
            write_doctor_json(agy_mcp_path(profile), {"mcpServers": {}})
            write_doctor_json(
                profile / ".gemini" / "antigravity-cli" / "settings.json",
                {
                    "agentMode": "",
                    "toolPermission": "request-review",
                    "allowNonWorkspaceAccess": False,
                    "enableTerminalSandbox": True,
                    "permissions": {"deny": ["mcp(*)"]},
                },
            )
            environment.update({key: str(profile) for key in ("HOME", "USERPROFILE", "AGY_HOME")})
            login = f"Denise's AntiGravity home is {profile}. Follow the agy sign-in prompt."
    workdir = Path(doctor_dir["workdir"])
    workdir.mkdir(parents=True, mode=agent_dir_mode(), exist_ok=True)
    consultation_id = None
    sharing = oc_v2 and not effective_clean_login
    if sharing:
        provider, separator, _ = settings["model"].partition("/")
        provider = provider if separator else None
        if provider is not None and not doctor_auth.AUTH_ID.fullmatch(provider):
            raise Usage("Invalid provider in the requested OpenCode model.")
        consultation_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex
        try:
            data = doctor_cleanup.private_data_path(run_dir, consultation_id)
        except OSError as exc:
            raise Usage(str(exc)) from None
        skip_warning = settings["no_warning_on_shared_credentials"]
        if not opencode_share_consent(data, provider, skip_warning):
            context["credential_sharing"] = doctor_credential_metadata("declined", provider)
            denise.render_joined(context, consultation_id=consultation_id)
            print(
                doctor_opencode_sign_in(Path(doctor_dir["profile"]), provider or "")
                + " Use --clean-login to keep using the separate login.",
                flush=True,
            )
            return 0
        context["credential_sharing"] = doctor_credential_metadata(
            "imported", provider, prompt_skipped=skip_warning
        )
        stack.enter_context(doctor_signals())
        stack.enter_context(
            doctor_shared_data(data, provider, program, source_environment, environment, workdir)
        )
        login = ""
    elif harness == "antigravity":
        verify_doctor_agy_login(program, environment, workdir)
        context["credential_sharing"] = doctor_credential_metadata("keyring")
        login = ""
    elif effective_clean_login and (oc_v2 or harness != "opencode"):
        context["credential_sharing"] = doctor_credential_metadata("clean_login")
    if harness == "opencode" and settings["model"]:
        verify_doctor_opencode_model(
            program,
            environment,
            workdir,
            settings["model"],
            profile=Path(doctor_dir["profile"]),
            v2=oc_v2,
        )
    report = denise.render_joined(context, consultation_id=consultation_id)
    prompt = f"Read {doctor_dir['startup']} and follow the instructions in it"
    flags = model_flags(
        harness, settings["model"], settings["effort"], interactive=True, opencode_v2=oc_v2
    )
    directory_flags = [word for root in write_roots for word in ("--add-dir", root)]
    if harness == "codex":
        # No MCP server at all, and write grants only on the selected run's roots.
        argv = [*program, "-C", doctor_dir["workdir"], *flags]
        argv += ["-c", "sandbox_mode=workspace-write", "-c", "approval_policy=on-request"]
        argv += ["-c", "sandbox_workspace_write.writable_roots=" + json.dumps(write_roots)]
        argv += [
            "-c",
            "features.apps=false",
            "-c",
            "features.hooks=false",
            "-c",
            "features.plugins=false",
        ]
        if common.NATIVE_WINDOWS:
            argv += ["-c", "windows.sandbox=unelevated"]
        argv += doctor_codex_mcp_flags(argv, environment=environment, cwd=doctor_dir["workdir"])
        argv += [prompt]
    elif harness == "claude-code":
        argv = [
            *program,
            *flags,
            "--strict-mcp-config",
            "--permission-mode",
            "default",
            *directory_flags,
        ]
        # Claude Code's variadic --add-dir consumes a trailing bare prompt as
        # another directory (#513); -- keeps the startup prompt positional.
        argv += ["--", prompt]
    elif harness == "opencode":
        verify_doctor_opencode_mcp(program, environment, Path(doctor_dir["workdir"]), v2=oc_v2)
        standalone = ["--standalone"] if oc_v2 else []
        argv = [*program, *standalone, *flags, "--prompt", prompt]
    else:
        argv = [*program, *flags, *directory_flags, "--prompt-interactive", prompt]
    print(
        f"Denise ({harness}) for run {run_id}: no hub tools; context {doctor_dir['context']}; "
        f"report {report}; write roots: {', '.join(write_roots) or '(none)'}.",
        flush=True,
    )
    if login:
        print(login, flush=True)
    try:
        if sharing:
            return call_shared_doctor(argv, doctor_dir["workdir"], environment)
        return subprocess.call(argv, cwd=doctor_dir["workdir"], env=environment)
    except OSError as exc:
        raise Usage(f"could not start {harness}: {exc}. Check the harness installation.") from None


def post_run_session(
    manifest: Mapping[str, Any], log: Path, agent: str
) -> tuple[dict[str, Any], str]:
    """Pin the recorded conversation to this run, even if the log has newer runs."""

    def matches_run(row: Mapping[str, Any]) -> bool:
        run, workflow = row.get("run_id"), row.get("workflow_id")
        return (
            bool(run or workflow)
            and (not run or run == manifest["run_id"])
            and (not workflow or workflow == manifest.get("workflow_id"))
        )

    remedy = "Use --agent fresh to start a new review."
    try:
        rows = [row for row in saved_rows(log) if row.get("agent") == agent]
    except (OSError, ValueError, common.Stop) as exc:
        raise Usage(f"Cannot read the saved conversation for {agent}: {exc} {remedy}") from None
    for row in reversed(rows):
        conversation = row.get("conversation_id")
        harness = row.get("harness")
        if not matches_run(row) or not isinstance(conversation, str):
            continue
        if not isinstance(harness, str) or not exact_id(harness, conversation):
            raise Usage(f"Invalid saved conversation ID for {agent}. {remedy}")
        for launch in reversed(rows):
            if (
                launch.get("event") in LAUNCH_EVENTS
                and launch.get("harness") == harness
                and (
                    matches_run(launch)
                    or (
                        not (launch.get("run_id") or launch.get("workflow_id"))
                        and launch.get("conversation_id") == conversation
                    )
                )
            ):
                return launch, conversation
        break
    raise Usage(f"No saved conversation for {agent} in run {manifest['run_id']}. {remedy}")


def issue_reference(value: str) -> str:
    """Render a bare issue number with its ``#``, leaving other references unchanged."""
    text = value.strip()
    return f"#{text}" if text.isascii() and text.isdigit() else value


POST_RUN_LEDGER = (
    "git --no-pager show --no-ext-diff --no-textconv origin/main:docs/development/lessons.md"
)
# The post-run sandbox can hide SSH keys, so the remote branch check uses the
# forge API through the operator's existing CLI login instead of `git ls-remote`.
POST_RUN_ORIGIN_SCP = re.compile(r"(?:[^@/:]+@)?(?P<host>[^@/:]+):(?P<path>[^/].*)")
POST_RUN_HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?")
POST_RUN_OWNER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
POST_RUN_REPO_RE = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*")
POST_RUN_PROJECT_SEGMENT_RE = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*")
POST_RUN_BRANCH_PLACEHOLDER = "<branch>"


def _post_run_origin(origin: str) -> tuple[str, tuple[str, ...]] | None:
    """Split a GitHub/GitLab origin into its host and project path segments.

    Origin credentials are never returned, so a URL with a token cannot leak
    into the prompt or the generated allow rule.
    """
    text = origin.strip()
    if not text:
        return None
    if "://" in text:
        try:
            parts = urlsplit(text)
            hostname = parts.hostname
            port = parts.port
        except ValueError:
            return None
        scheme = parts.scheme.lower()
        if scheme not in ("https", "ssh") or port not in (
            None,
            443 if scheme == "https" else 22,
        ):
            return None
        path = parts.path.lstrip("/")
    else:
        match = POST_RUN_ORIGIN_SCP.fullmatch(text)
        if match is None:
            return None
        hostname, path = match.group("host"), match.group("path")
    host = (hostname or "").lower().rstrip(".")
    if not POST_RUN_HOST_RE.fullmatch(host):
        return None
    path = path.rstrip("/").removesuffix(".git")
    segments = tuple(path.split("/"))
    if len(segments) < 2 or any(
        segment in (".", "..") or not POST_RUN_PROJECT_SEGMENT_RE.fullmatch(segment)
        for segment in segments
    ):
        return None
    return host, segments


def post_run_remote_heads_command(manifest: Mapping[str, Any]) -> str | None:
    """The sandbox-safe forge API branch check for a run's origin (#945).

    The returned command carries a literal ``<branch>`` placeholder for the
    reviewer to replace with the exact remote branch name. A local or unknown
    origin has no API check and returns ``None``.
    """
    hub = manifest.get("hub")
    if not isinstance(hub, Mapping):
        return None
    parsed = _post_run_origin(str(hub.get("origin") or ""))
    if parsed is None:
        return None
    host, segments = parsed
    forge = str(hub.get("forge") or "").strip().lower()
    if forge in ("", "unknown"):
        forge = "github" if host == "github.com" else "gitlab" if host == "gitlab.com" else ""
    if forge == "github":
        if (
            len(segments) != 2
            or not POST_RUN_OWNER_RE.fullmatch(segments[0])
            or not POST_RUN_REPO_RE.fullmatch(segments[1])
            or segments[1] in (".", "..")
        ):
            return None
        hostname = "" if host == "github.com" else f"--hostname={host} "
        return (
            f"gh api {hostname}repos/{segments[0]}/{segments[1]}"
            f"/git/matching-refs/heads/{POST_RUN_BRANCH_PLACEHOLDER} --method GET"
        )
    if forge == "gitlab":
        project = quote("/".join(segments), safe="")
        return (
            f"glab api --hostname {host} projects/{project}"
            f"/repository/branches/{POST_RUN_BRANCH_PLACEHOLDER} --method GET"
        )
    return None


def post_run_remote_heads_allow_rule(command: str | None) -> str | None:
    """The read-only Claude Code allow rule for the forge API branch check."""
    if not command or POST_RUN_BRANCH_PLACEHOLDER not in command:
        return None
    return f"Bash({command.replace(POST_RUN_BRANCH_PLACEHOLDER, '*')})"


def post_run_artifact_commands(run_dir: Path) -> list[str]:
    """Produce literal reads for the run's exported evidence."""
    files = [run_dir / "manifest.json", run_dir / "report.md"]
    closeout = run_dir / "closeout"
    if not closeout.is_symlink():
        files.append(closeout / "index.json")
        files.extend(
            path
            for path in sorted(closeout.glob("report-*.md"))
            if re.fullmatch(r"report-[0-9]+\.md", path.name)
        )
    # Claude treats a literal '*' as a permission wildcard. Only emit exact
    # rules, and skip links so a file outside the run never gains a rule.
    return [
        shlex.join(["cat", "--", path.as_posix()])
        for path in files
        if not path.is_symlink() and path.is_file() and not re.search(r"[*\r\n]", path.as_posix())
    ]


def post_run_hub_log(state_dir: Path) -> Path:
    """The hub log path the post-run prompt lists."""
    hub_log = state_dir / "logs" / "hub.log"
    if not hub_log.is_file() and (state_dir / "hub.log").is_file():
        hub_log = state_dir / "hub.log"
    return hub_log


def post_run_files(paths: Iterable[Path]) -> str:
    """List the evidence files present on this host when the prompt is generated."""

    available = []
    for path in paths:
        with suppress(OSError):
            if path.is_file():
                available.append(str(path))
    return ", ".join(available) or "Unavailable."


def post_run_agent_evidence(
    agents: Iterable[str], logs_dir: Path, sessions: Path
) -> tuple[str, str]:
    launcher_logs = []
    session_logs = []
    for agent in agents:
        launcher = post_run_files(
            logs_dir / f"{agent}{suffix}" for suffix in (".log", ".out.log", ".err.log")
        )
        launcher_logs.append(f"- {agent}: {launcher}")
        earlier = [
            path
            for path in sorted(sessions.glob(f"{agent}.[0-9]*.jsonl"))
            if path.stem.rsplit(".", 1)[-1].isdigit()
        ]
        launcher_session = post_run_files([log_path(sessions, agent), *earlier])
        bridge = post_run_files([sessions / f"{agent}-bridge.jsonl"])
        session_logs.extend(
            (
                f"- {agent} launcher session: {launcher_session}",
                f"- {agent} bridge telemetry: {bridge}",
            )
        )
    return "\n".join(launcher_logs), "\n".join(session_logs)


def post_run_evidence_dirs(
    state: Path,
    token_file: Path,
    logs_dir: Path,
    sessions_dir: Path,
) -> list[Path]:
    """Evidence directories the post-run prompt lists, for Claude Code --add-dir.

    The legacy layout stores the token file inside the hub state directory, so
    add the narrower evidence subdirectories instead of the state directory
    itself; a legacy top-level hub log stays outside the added directories
    because its directory is the token directory. Never add the token
    directory, an ancestor of it, or (when it is separate from the evidence
    state) a directory inside it.
    """
    state = state.resolve()
    token_dir = token_file.resolve().parent
    shared_state = state == token_dir or token_dir.is_relative_to(state)
    candidates = [state / "runs", post_run_hub_log(state).parent] if shared_state else [state]
    candidates.append(logs_dir.resolve())
    evidence: list[Path] = []

    def add(candidate: Path) -> None:
        resolved = candidate.resolve()
        if token_dir.is_relative_to(resolved) or (
            not shared_state and resolved.is_relative_to(token_dir)
        ):
            return
        if resolved not in evidence:
            evidence.append(resolved)

    for candidate in candidates:
        add(candidate)
    sessions = sessions_dir.resolve()
    if not any(sessions == root or sessions.is_relative_to(root) for root in evidence):
        add(sessions)
    return evidence


def post_run_prompt(
    args: argparse.Namespace,
    manifest: Mapping[str, Any],
    run_dir: Path,
    artifact_commands: Sequence[str] = (),
) -> tuple[str, Path]:
    try:
        settings = denise.load_joined_settings(run_dir) or {}
    except ValueError:
        settings = {}
    logs_dir = Path(settings.get("logs_dir") or run_dir / "logs").resolve()
    state_dir = run_dir.parent.parent
    closeout = run_dir / "closeout"
    closeout_status = (
        "Reports available." if any(closeout.glob("report-*.md")) else "No closeout reports saved."
    )
    source = str(manifest.get("statement_source") or "")
    goal = str(manifest.get("goal") or "")
    issue_ref = re.search(r"(?:[\w.-]+/[\w.-]+)?#\d+", goal)
    issue = manifest.get("issue") or (
        source if source.startswith("https://") else issue_ref.group() if issue_ref else None
    )
    hub = manifest.get("hub")
    origin = hub.get("origin") if isinstance(hub, dict) else None
    agents = dict.fromkeys(POST_RUN_AGENTS)
    for entry in manifest.get("agents") or []:
        name = entry.get("name") if isinstance(entry, dict) else None
        if isinstance(name, str):
            with suppress(ValueError):
                validate_agent_name(name)
                agents[name] = None
    sessions = Path(args.sessions_dir).resolve() if args.sessions_dir else state_dir / "sessions"
    agent_logs, agent_sessions = post_run_agent_evidence(agents, logs_dir, sessions)
    hub_log = post_run_hub_log(state_dir)
    optional = []
    if args.lessons_issue:
        lessons = issue_reference(args.lessons_issue)
        optional.append(
            f"## Lessons\n\nPropose an addition or update to {lessons} only when this run's "
            "closeout reports, review, or logs surface a candidate lesson. Otherwise write "
            "`None warranted.` and do not fetch the issue. When a candidate is surfaced, "
            "recommend the entry and keep duplicate checking to a low-cost search for the same "
            f"term; separate triage for {lessons} owns full deduplication.\n"
        )
    if args.nits_issue:
        nits = issue_reference(args.nits_issue)
        optional.append(
            f"## Minor nits\n\nPropose an addition or update to {nits} only when this run's "
            "closeout reports, review, or logs surface a candidate minor nit. Otherwise write "
            "`None warranted.` and do not fetch the issue. When a candidate is surfaced, "
            "recommend the entry and keep duplicate checking to a low-cost search for the same "
            f"term; separate triage for {nits} owns full deduplication.\n"
        )
    if args.live_validation_issue:
        live = issue_reference(args.live_validation_issue)
        optional.append(
            f"## Live-run validation\n\nRe-fetch {live} and check every visible entry against "
            "the served `git_revision` and this run's evidence. `git_revision` is the robomate "
            "code's revision, not the target repository's; the counting commit is in robomate's "
            "history and must be at or before it. Make no changes to the issue or "
            "its comments. On GitHub use `gh issue view` with `--json title,body,comments`. "
            "The comment data includes the GraphQL field `isMinimized`. Assess entries with "
            "`isMinimized: false`. If the field is missing, report that visibility could not "
            "be verified.\n\n"
            "- For each entry, report one result (pass, fail or not exercised) in a postable "
            "Evidence line for the batch review. Include the date, run ID, PR, observed fact "
            "(times, counts or links), and who checked. Note any unusual circumstances. Use "
            "not exercised if the run did not reach the case or its `git_revision` does not "
            "include the counting commit, including when that commit is blank.\n"
            "- For a guide-dependent entry, the guide text the agents received is what counts. "
            "Tie each bridge `get_role_guide` event to the manifest's "
            "`robomate.guides.digests` by its `role` and `guide_sha256` (with `page` when "
            "given); do not judge from a guides checkout read after the run. "
            "If an agent's manifest `bridge` revision differs from the hub's `git_revision`, "
            "judge against the served digest, not the hub's checkout.\n"
            "- If an entry checks the post-run review itself (for example, it depends on "
            "`post-run/record.json`), report what you did without assigning a result. Leave "
            "that result to the batch review.\n"
            "- Propose a new entry, using the issue's template and anchored on durable post-run "
            "artifacts (not discarded temporary logs), when this run's PR introduces a live "
            "check whose failure would be silent and that ordinary runs can hit.\n"
        )
    remote_heads_command = post_run_remote_heads_command(manifest)
    remote_heads_instruction = (
        "Use the forge API: "
        f"`{remote_heads_command}` (replace `{POST_RUN_BRANCH_PLACEHOLDER}` with the "
        "exact branch name; on GitLab URL-encode `/` as `%2F`). A successful "
        "response naming the exact branch or exact `refs/heads/` ref means the "
        "branch still exists. A definite 404, or a successful GitHub "
        "matching-refs response without that exact ref, confirms it is absent. "
        "On GitLab a 404 may appear in the response body even when `glab api` "
        "exits 0. Any other lookup failure is unverified, not deleted."
        if remote_heads_command
        else "No forge API check is available for this origin; say the check cannot be verified."
    )
    values = {
        "run_id": manifest["run_id"],
        "status": manifest["status"],
        "issue": issue or "No issue recorded.",
        "pr": manifest.get("pr_url") or "No PR/MR recorded.",
        "merge_sha": manifest.get("merged_sha") or "No merge SHA recorded.",
        "branch": manifest.get("branch") or "Resolve the exact head ref from the PR/MR, if any.",
        "manifest": run_dir / "manifest.json",
        "run_report": run_dir / "report.md",
        "closeout": closeout,
        "closeout_status": closeout_status,
        "artifact_commands": (
            "Read the exported evidence with these commands, one at a time:\n\n"
            + "\n".join(f"    {command}" for command in artifact_commands)
            if artifact_commands
            else ""
        ),
        "ledger_command": POST_RUN_LEDGER,
        "remote_heads_command": remote_heads_command
        or "unavailable (no GitHub or GitLab origin recorded)",
        "remote_heads_instruction": remote_heads_instruction,
        "hub_log": post_run_files([hub_log]),
        "launcher_hub_log": post_run_files([logs_dir / "hub.log"]),
        "agent_logs": agent_logs,
        "agent_sessions": agent_sessions,
        "sessions_dir": sessions,
        "origin": denise.safe_origin(str(origin or "")) or "No origin recorded.",
        "optional_sections": "\n".join(optional),
    }
    template = args.prompt_file or ROOT / "guides" / "post-run-prompt.md"
    try:
        # Preserve the override's newlines, including CRLF.
        prompt = Template(template.read_bytes().decode("utf-8")).substitute(values)
    except (OSError, ValueError, KeyError) as exc:
        raise Usage(f"Could not render post-run prompt {template}: {exc}") from None
    if not prompt.strip():
        raise Usage("The post-run prompt is empty; supply a nonempty --prompt-file.")
    return prompt, logs_dir


def post_run_claude_argv(
    program: list[str],
    workdir: Path,
    checkout: Path,
    state: Path,
    token_file: Path,
    logs_dir: Path,
    sessions_dir: Path,
    model: str,
    effort: str,
    conversation: str | None,
    *,
    session_id: str,
    unsandboxed: bool,
    artifact_commands: Sequence[str],
    remote_heads_command: str | None,
) -> list[str]:
    # Legacy state stores the token beside the evidence, so deny that file only.
    token_deny = token_file if token_file.parent == state else token_file.parent
    evidence_dirs = post_run_evidence_dirs(state, token_file, logs_dir, sessions_dir)
    settings_flag, raw = grants("claude-code", checkout, token_file)
    settings = json.loads(raw)
    remote_heads_rule = post_run_remote_heads_allow_rule(remote_heads_command)
    settings["permissions"] = {
        "allow": [
            *(f"Bash({command})" for command in artifact_commands),
            f"Bash({POST_RUN_LEDGER})",
            *([remote_heads_rule] if remote_heads_rule else []),
            "Bash(gh issue view *)",
            "Bash(gh issue list *)",
            "Bash(gh pr view *)",
            "Bash(gh pr checks *)",
            "Bash(gh pr diff *)",
            "Bash(gh run view *)",
            "Bash(gh search issues *)",
        ]
    }
    sandbox = settings["sandbox"]
    sandbox["failIfUnavailable"] = not unsandboxed
    sandbox["allowUnsandboxedCommands"] = False
    sandbox["autoAllowBashIfSandboxed"] = True
    filesystem = sandbox["filesystem"]
    filesystem["denyRead"] = [
        str(token_deny),
        *(str(state / f"hub.db{suffix}") for suffix in ("", "-wal", "-shm", "-journal")),
    ]
    git_common = git_text(workdir, "rev-parse", "--path-format=absolute", "--git-common-dir")
    deny_write = [
        str(workdir),
        str(checkout),
        str(state),
        str(logs_dir),
        *([git_common] if git_common else []),
    ]
    # --add-dir is also Claude Code's write-root mechanism, so deny writes to
    # any added evidence directory not already covered by the existing rules.
    for directory in evidence_dirs:
        if not any(directory.is_relative_to(Path(root)) for root in deny_write):
            deny_write.append(str(directory))
    filesystem["denyWrite"] = list(dict.fromkeys(deny_write))
    flags = model_flags("claude-code", model, effort, interactive=False)
    directory_flags = [
        word for directory in evidence_dirs for word in ("--add-dir", str(directory))
    ]
    # A saved review keeps its resumed conversation. A fresh review takes the
    # launcher's exact new session ID, so the follow-up can reopen it, and
    # without --no-session-persistence it stays resumable (#913).
    opened = (
        ["--resume", conversation, "--fork-session"]
        if conversation
        else ["--session-id", session_id]
    )
    return [
        *program,
        *flags,
        *opened,
        "--restricted",
        "--tools",
        "Bash",
        "--strict-mcp-config",
        "--disallowedTools",
        "mcp__*",
        "--permission-mode",
        "dontAsk",
        *directory_flags,
        settings_flag,
        json.dumps(settings, separators=(",", ":")),
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "-p",
    ]


def check_post_run_codex_policy(
    base: list[str], environment: dict[str, str], workdir: Path, profile: str
) -> None:
    # Codex can replace a disallowed CLI profile with a managed default.
    try:
        probe = subprocess.run(
            [*base, "app-server", "--print-startup-config"],
            cwd=workdir,
            env=environment,
            capture_output=True,
            check=True,
            timeout=30,
        )
        requirements = json.loads(probe.stdout)["configRequirements"]["requirements"]
        if requirements is None:
            return
        allowed_profiles = requirements.get("allowedPermissionProfiles")
        allowed_modes = requirements.get("allowedSandboxModes")
        allowed_approvals = requirements.get("allowedApprovalPolicies")
        allowed = (
            (allowed_profiles is None or allowed_profiles.get(profile) is True)
            and (allowed_modes is None or "read-only" in allowed_modes)
            and (allowed_approvals is None or "never" in allowed_approvals)
        )
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, AttributeError, TypeError):
        raise Usage(
            "Could not verify Codex's post-run sandbox policy. "
            "Use a Codex version with named permission profiles and startup configuration probing."
        ) from None
    if not allowed:
        raise Usage(
            "Managed Codex policy disallows the read-only post-run profile. "
            "Use --agent fresh --harness claude on a host with the Claude Code sandbox."
        )


def post_run_codex_argv(
    program: list[str],
    environment: dict[str, str],
    workdir: Path,
    model: str,
    effort: str,
    conversation: str | None,
) -> list[str]:
    # Legacy read-only mode blocks networking. Select a profile with the same
    # filesystem policy and network access for forge commands.
    profile = "robomate_post_run_" + uuid.uuid4().hex
    base = [
        *program,
        "-c",
        "sandbox_mode=read-only",
        "-c",
        f"default_permissions={profile}",
        "-c",
        f"permissions.{profile}.filesystem.:root=read",
        "-c",
        f"permissions.{profile}.network.enabled=true",
        "-c",
        "approval_policy=never",
        "-c",
        "features.apps=false",
        "-c",
        "features.hooks=false",
        "-c",
        "features.plugins=false",
    ]
    if common.NATIVE_WINDOWS:
        # A filesystem profile does not select the native Windows sandbox
        # backend. Use the restricted-token backend without an elevation prompt.
        base += ["-c", "windows.sandbox=unelevated"]
    check_post_run_codex_policy(base, environment, workdir, profile)
    base += codex_mcp_off_flags(
        base,
        environment=environment,
        cwd=str(workdir),
        remedy="cannot verify Codex has no enabled MCP servers; check its post-run configuration",
    )
    resume = ["resume", conversation] if conversation else []
    flags = model_flags("codex", model, effort, interactive=False)
    # Without --ephemeral the exec rollout is saved under CODEX_HOME, so the
    # recorded thread ID can be reopened for the follow-up (#913).
    return [*base, "exec", "--json", *flags, *resume, "-"]


def post_run_opencode_argv(
    program: list[str],
    environment: dict[str, str],
    workdir: Path,
    model: str,
    effort: str,
    conversation: str | None,
) -> list[str]:
    from opencode_headless import OpenCodeConfigError, read_config_with_version

    v2 = is_opencode_v2(program, environment, workdir)
    try:
        config, schema = read_config_with_version(program, environment, workdir, standalone=v2)
    except OpenCodeConfigError:
        raise Usage("Could not read OpenCode's effective MCP config for post-run.") from None
    v2 = v2 or schema >= 2
    mcp = config.get("mcp", {})
    if v2 and isinstance(mcp, dict):
        mcp = mcp.get("servers", {})
    if not isinstance(mcp, dict):
        raise Usage("OpenCode's effective MCP config has an unknown format.")
    if v2:
        overlay = {
            "servers": {
                name: {"type": "local", "command": ["false"], "disabled": True} for name in mcp
            }
        }
    else:
        overlay = {name: {"enabled": False} for name in mcp}
    environment["OPENCODE_CONFIG_CONTENT"] = json.dumps({"mcp": overlay})
    verify_doctor_opencode_mcp(program, environment, workdir, v2=v2, context="post-run")
    standalone = ["--standalone"] if v2 else []
    resume = ["--session", conversation, "--fork"] if conversation else []
    flags = model_flags("opencode", model, effort, interactive=False, opencode_v2=v2)
    return [*program, "run", *standalone, "--format", "json", *flags, *resume]


def post_run_events(output: BinaryIO) -> Iterator[dict[str, Any]]:
    output.seek(0)
    for line in output:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


@dataclass
class PostRunMessage:
    final: str
    partial: str
    model: str | None = None
    denied_tool_calls: int = 0
    denied_commands: tuple[str, ...] = ()
    conversation: str | None = None


def post_run_claude_message(output: BinaryIO) -> PostRunMessage:
    """Read final and partial assistant text from Claude's stream, excluding tool output."""
    partial: list[str] = []
    streaming: list[str] = []
    final = ""
    model = None
    conversation = None
    denied_tool_calls = 0
    denied_commands: list[str] = []
    for event in post_run_events(output):
        if event.get("type") == "system" and event.get("subtype") == "init":
            if isinstance(event.get("model"), str):
                model = event["model"]
            if isinstance(session := event.get("session_id"), str) and session:
                conversation = session
        elif event.get("type") == "result":
            if isinstance(session := event.get("session_id"), str) and session:
                conversation = session
            denials = event.get("permission_denials")
            if isinstance(denials, list):
                denied_tool_calls = len(denials)
                denied_commands.clear()
                for denial in denials:
                    tool_input = denial.get("tool_input") if isinstance(denial, dict) else None
                    command = tool_input.get("command") if isinstance(tool_input, dict) else None
                    if isinstance(command, str):
                        denied_commands.append(command)
            result = event.get("result")
            if not event.get("is_error") and isinstance(result, str):
                final = result.strip()
        elif event.get("type") == "assistant" and isinstance(event.get("message"), dict):
            streaming.clear()
            blocks = event["message"].get("content")
            if isinstance(blocks, list):
                for block in blocks:
                    if (
                        isinstance(block, dict)
                        and block.get("type") == "text"
                        and isinstance(block.get("text"), str)
                    ):
                        partial.append(block["text"])
        elif event.get("type") == "stream_event" and isinstance(event.get("event"), dict):
            stream_event = event["event"]
            delta = stream_event.get("delta")
            if stream_event.get("type") == "message_start":
                streaming.clear()
            elif (
                stream_event.get("type") == "content_block_delta"
                and isinstance(delta, dict)
                and delta.get("type") == "text_delta"
                and isinstance(delta.get("text"), str)
            ):
                streaming.append(delta["text"])
    if streaming:
        partial.append("".join(streaming))
    return PostRunMessage(
        final, "\n\n".join(partial), model, denied_tool_calls, tuple(denied_commands), conversation
    )


def post_run_codex_message(output: BinaryIO) -> PostRunMessage:
    messages: dict[str, str] = {}
    completed = False
    conversation = None
    for event in post_run_events(output):
        kind = event.get("type")
        if kind == "thread.started" and isinstance(thread := event.get("thread_id"), str):
            conversation = thread
        elif kind in ("item.updated", "item.completed"):
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                item_id, text = item.get("id"), item.get("text")
                if isinstance(item_id, str) and isinstance(text, str):
                    messages[item_id] = text
        elif kind == "turn.completed":
            completed = True
    texts = list(messages.values())
    return PostRunMessage(
        texts[-1].strip() if completed and texts else "",
        "\n\n".join(texts),
        conversation=conversation,
    )


def post_run_opencode_message(output: BinaryIO) -> PostRunMessage:
    messages: dict[str, list[str]] = {}
    failed = False
    conversation = None
    for event in post_run_events(output):
        if isinstance(session := event.get("sessionID"), str) and session:
            conversation = session
        if event.get("type") == "error":
            failed = True
        elif event.get("type") == "text" and isinstance(part := event.get("part"), dict):
            message_id, text = part.get("messageID"), part.get("text")
            if isinstance(message_id, str) and isinstance(text, str):
                messages.setdefault(message_id, []).append(text)
    texts = ["\n\n".join(parts) for parts in messages.values()]
    return PostRunMessage(
        texts[-1].strip() if texts and not failed else "",
        "\n\n".join(texts),
        conversation=conversation,
    )


def stop_post_run_child(child: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        # A Windows harness can be a launcher shim with a child interpreter.
        with suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(
                ["taskkill", "/PID", str(child.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        if child.poll() is None:
            child.kill()
    else:
        leader_identity = common.posix_process_identity(child.pid)
        descendants = common.collect_descendants(child.pid)
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        common.terminate_descendants(descendants, root_pid=child.pid, root_identity=leader_identity)
    child.wait()


def write_post_run_file(path: Path, contents: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(contents.encode("utf-8"))


def post_run_conversation_record(
    harness: str, *, chosen: str | None, reported: str | None, saved: str | None
) -> tuple[str | None, str | None, str | None]:
    """The follow-up conversation, its source, and why an unknown one is unknown (#913)."""

    if chosen:
        return chosen, "launcher", None
    if reported:
        return reported, "harness", None
    if saved:
        return saved, "saved", None
    labels = {"claude-code": "Claude Code", "codex": "Codex", "opencode": "OpenCode"}
    label = labels.get(harness, harness)
    return (
        None,
        None,
        f"{label} did not report its conversation ID; find the review's session in the "
        "harness's own session list and pass it to `agent-launcher.py ask`.",
    )


def _create_post_run_rerun_dir(parent: Path) -> Path:
    """Create a unique `rerun-*` directory using `agent_dir_mode()`.

    `tempfile.mkdtemp()` hardcodes `mode=0o700`, which sets a protected
    `OWNER RIGHTS` DACL on Python 3.12.4+ Windows (#1064).
    """
    mode = agent_dir_mode()
    for _ in range(32):
        candidate = parent / f"rerun-{uuid.uuid4().hex[:8]}"
        try:
            candidate.mkdir(mode=mode)
        except FileExistsError:
            continue
        if os.name == "posix":
            candidate.chmod(mode)
        return candidate
    raise Usage(f"Could not create a unique rerun directory under {parent}.")


def launcher_lock_message(log: Path) -> str:
    return f"The {log.stem} launcher holds its lock. Wait for it to exit and retry."


def wait_for_launcher_locks(lock_logs: Sequence[Path], wait_s: float) -> None:
    """Wait up to ``wait_s`` for the team's launcher locks to clear (#1024)."""

    if wait_s <= 0:
        for log in lock_logs:
            if launcher_attached(log):
                raise Usage(launcher_lock_message(log))
        return
    started = time.monotonic()
    deadline = started + wait_s
    next_progress = started
    attached: list[Path] = []
    try:
        while True:
            attached = [log for log in lock_logs if launcher_attached(log)]
            if not attached:
                return
            now = time.monotonic()
            if now >= next_progress:
                names = ", ".join(log.stem for log in attached)
                print(
                    f"post-run: waiting for {names} to exit "
                    f"({int(now - started)} s of {wait_s:g} s)",
                    flush=True,
                )
                next_progress = now + POST_RUN_LAUNCHER_PROGRESS_S
            if now >= deadline:
                raise Usage(launcher_lock_message(attached[0]))
            time.sleep(min(POST_RUN_LAUNCHER_POLL_S, max(0.0, deadline - now)))
    except KeyboardInterrupt:
        held = attached[0] if attached else lock_logs[0]
        raise common.Stop(
            common.EXIT_INTERRUPTED, "interrupted", launcher_lock_message(held)
        ) from None


def post_run(args: argparse.Namespace, extra: list[str], tools: Tools) -> int:
    """Run one offline, report-only review of a terminal workflow."""
    doctor_cleanup.sweep_pending()
    if extra:
        raise Usage("post-run does not accept --harness-args.")
    if not math.isfinite(args.timeout_s) or args.timeout_s <= 0:
        raise Usage("--timeout-s must be a finite positive number.")
    if not math.isfinite(args.launcher_wait_s) or args.launcher_wait_s < 0:
        raise Usage("--launcher-wait-s must be a finite, non-negative number of seconds.")
    if args.agent != "fresh" and (args.harness or args.model or args.effort):
        raise Usage("--harness, --model and --effort require --agent fresh.")
    env = {
        key: value
        for key, value in cleared_environment().items()
        if not key.startswith(("HUB_", "ROBOMATE_", "AGENT_"))
        and key not in ("CLAUDECODE", "OPENCODE_CONFIG_CONTENT")
    }
    hub, run_id, _, _ = resolve_local_hub_and_run(args, env)
    run_dir = (hub.state_dir / "runs" / run_id).resolve()
    manifest = read_run_manifest(run_dir, run_id, hub.hub_id)
    if manifest.get("status") not in ("done", "abandoned"):
        raise Usage(
            f"Run {run_id} is {manifest.get('status') or 'unknown'}. "
            "Wait for the workflow to end before running post-run."
        )
    sessions = (
        Path(args.sessions_dir).resolve() if args.sessions_dir else hub.state_dir / "sessions"
    )
    lock_logs = [log_path(sessions, agent) for agent in POST_RUN_AGENTS]
    wait_for_launcher_locks(lock_logs, args.launcher_wait_s)

    checkout = hub.checkout.resolve()
    workdir = checkout
    conversation = None
    session_id = ""
    if args.agent == "fresh":
        profiles = {
            agent["name"]: {
                key: str(agent.get(key) or "") for key in ("harness", "model", "effort")
            }
            for agent in manifest.get("agents") or []
            if isinstance(agent, dict) and agent.get("name") in POST_RUN_AGENTS
        }
        charlie_harness = profiles.get("charlie", {}).get("harness", "").strip().lower()
        selected = common.post_run_fresh_harness(charlie_harness, args.harness.strip().lower())
        harness = denise.HARNESS_NAMES.get(selected, selected)
        try:
            isolation = common.post_run_isolation(harness, allow_unsandboxed=args.allow_unsandboxed)
            settings = denise.resolve_settings(
                profiles,
                settings_from="charlie" if "charlie" in profiles else "none",
                harness=harness,
                model=args.model,
                effort="" if harness == "opencode" else args.effort,
            )
        except ValueError as exc:
            remedy = "Use --harness codex."
            if harness in ("opencode", "claude-code") and not args.allow_unsandboxed:
                remedy += " Or pass --allow-unsandboxed if this harness requires it."
            raise Usage(f"{exc} {remedy}") from None
        model, effort = settings["model"], args.effort or settings["effort"]
        # Claude Code takes the launcher's exact new session ID, so a fresh
        # review's conversation is known even before the harness reports it.
        session_id = str(uuid.uuid4()) if harness == "claude-code" else ""
    else:
        saved, conversation = post_run_session(manifest, log_path(sessions, args.agent), args.agent)
        harness = saved["harness"]
        try:
            isolation = common.post_run_isolation(harness, allow_unsandboxed=args.allow_unsandboxed)
        except ValueError as exc:
            remedy = "Use --agent fresh --harness codex."
            if harness in ("opencode", "claude-code"):
                remedy += " Or pass --allow-unsandboxed."
            raise Usage(f"{exc} {remedy}") from None
        if harness == "claude-code":
            # Claude's exact-ID resume searches across project directories.
            profile = Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
            if not any(
                path.is_file() for path in (profile / "projects").glob(f"*/{conversation}.jsonl")
            ):
                raise Usage(f"No local Claude Code transcript for {args.agent}. Use --agent fresh.")
        if isinstance(saved.get("workdir"), str) and Path(saved["workdir"]).is_dir():
            workdir = Path(saved["workdir"]).resolve()
        model, effort = str(saved.get("model") or ""), str(saved.get("effort") or "")

    preflight = sandbox_preflight(harness, agent=args.agent)
    if isolation == "read-only":
        say(
            "WARNING: Codex post-run uses a read-only shell sandbox with network access "
            "and no per-path denyRead. The OS sandbox does not block reads of the hub "
            "token directory or hub.db."
        )
    elif isolation == "unsandboxed":
        say(
            f"WARNING: --allow-unsandboxed permits {harness} post-run without OS-level "
            "shell read/write sandboxing. Treat checkout files and run state as accessible."
        )
    artifact_commands = post_run_artifact_commands(run_dir)
    prompt, logs_dir = post_run_prompt(args, manifest, run_dir, artifact_commands)
    program = program_for(tools, harness)
    env = common.launch_environment(workdir, env)
    if harness == "codex":
        argv = post_run_codex_argv(program, env, workdir, model, effort, conversation)
        read_message = post_run_codex_message
    elif harness == "opencode":
        argv = post_run_opencode_argv(program, env, workdir, model, effort, conversation)
        read_message = post_run_opencode_message
    else:
        prepare_sandbox_caches("claude-code", None)
        argv = post_run_claude_argv(
            program,
            workdir,
            checkout,
            hub.state_dir.resolve(),
            hub.token_file.resolve(),
            logs_dir,
            sessions,
            model,
            effort,
            conversation,
            session_id=session_id,
            unsandboxed=isolation == "unsandboxed",
            artifact_commands=artifact_commands,
            remote_heads_command=post_run_remote_heads_command(manifest),
        )
        read_message = post_run_claude_message
    directory = run_dir / "post-run"
    try:
        mode = agent_dir_mode()
        directory.mkdir(mode=mode)
        if os.name == "posix":
            directory.chmod(mode)
    except FileExistsError:
        if directory.is_symlink() or not directory.is_dir():
            raise Usage(f"{directory} must be a directory inside the selected run.") from None
        directory = _create_post_run_rerun_dir(directory)
    prompt_path = directory / "prompt.md"
    write_post_run_file(prompt_path, prompt)
    started = datetime.now(UTC).isoformat()
    outcome, code = "failed", 1
    detail = "The harness returned no successful final message."
    with prompt_path.open("rb") as input_file, tempfile.TemporaryFile(dir=directory) as output:
        try:
            child = subprocess.Popen(
                argv,
                cwd=workdir,
                env=env,
                stdin=input_file,
                stdout=output,
                stderr=subprocess.DEVNULL,
                start_new_session=os.name != "nt",
            )
        except OSError as exc:
            detail = f"Could not start {harness}: {exc}"
        else:
            try:
                code = child.wait(timeout=args.timeout_s)
            except subprocess.TimeoutExpired:
                stop_post_run_child(child)
                outcome, code = "timed_out", POST_RUN_TIMEOUT_EXIT
                detail = f"The review reached the {args.timeout_s:g}s limit."
            except KeyboardInterrupt:
                stop_post_run_child(child)
                outcome, code = "interrupted", common.EXIT_INTERRUPTED
                detail = "The review was interrupted."
        message = read_message(output)
    if code == 0 and message.final:
        outcome = "completed_with_denials" if message.denied_tool_calls else "completed"
        report = message.final
    else:
        if outcome == "failed":
            code = 1
        report = f"# Incomplete post-run review\n\n{detail}\n\n{message.final or message.partial}"
        if outcome == "failed" and conversation:
            say("If the saved conversation is unavailable, retry with --agent fresh.")
    report_path = directory / "report.md"
    write_post_run_file(report_path, report.rstrip() + "\n")
    conversation_id, conversation_source, conversation_note = post_run_conversation_record(
        harness,
        chosen=session_id,
        reported=message.conversation,
        saved=conversation,
    )
    record = {
        "agent": args.agent,
        "harness": harness,
        "model": message.model or model or None,
        "effort": effort or None,
        "workdir": str(workdir),
        "conversation_id": conversation_id,
        "conversation_source": conversation_source,
        "start": started,
        "end": datetime.now(UTC).isoformat(),
        "outcome": outcome,
        "denied_tool_calls": message.denied_tool_calls,
        "denied_commands": message.denied_commands,
        "isolation": isolation,
        "unsandboxed_override": isolation == "unsandboxed",
        **(preflight.row() if preflight is not None else {}),
    }
    if conversation_note is not None:
        record["conversation_note"] = conversation_note
    write_post_run_file(directory / "record.json", json.dumps(record, indent=2) + "\n")
    if message.denied_tool_calls:
        # start-run.py inherits the review child's stdout after shutdown.
        print(
            f"WARNING: post-run review had {message.denied_tool_calls} permission denials. "
            f"See {directory / 'record.json'}.",
            flush=True,
        )
    say(f"post-run {outcome}. Report: {report_path}")
    if conversation_id is not None:
        say(
            "follow up with the reviewer: "
            + command_line(
                [
                    "uv",
                    "run",
                    "--locked",
                    "--project",
                    str(ROOT),
                    "python",
                    str(SCRIPTS / "agent-launcher.py"),
                    "ask",
                    "post-run",
                    "--hub",
                    str(hub.checkout),
                    "--run",
                    run_id,
                ]
            )
        )
    return code


# -- arguments ------------------------------------------------------------------------


def hub_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--hub", metavar="NAME|HUB_ID|CHECKOUT", help="the hub to use")
    parser.add_argument("--hub-url", help="a remote host's hub URL (with --token-file)")
    parser.add_argument("--token-file", help="a remote host's hub bearer token file")
    parser.add_argument(
        "--sessions-dir", help="where <agent>.jsonl lives (default: the hub's state sessions/)"
    )


def backoff_options(parser: argparse.ArgumentParser, *, worker_reads: bool = True) -> None:
    parser.add_argument("--max-resumes", type=int, default=common.DEFAULT_MAX_RESUMES)
    parser.add_argument("--resume-delay-s", type=float, default=common.DEFAULT_RESUME_DELAY_S)
    parser.add_argument(
        "--resume-max-delay-s", type=float, default=common.DEFAULT_RESUME_MAX_DELAY_S
    )
    parser.add_argument("--resume-total-s", type=float, default=common.DEFAULT_RESUME_TOTAL_S)
    parser.add_argument(
        "--resume-series-reset-s", type=float, default=common.DEFAULT_RESUME_SERIES_RESET_S
    )
    parser.add_argument("--warn-series-resets", type=int, default=common.DEFAULT_WARN_SERIES_RESETS)
    parser.add_argument("--max-series-resets", type=int, default=common.DEFAULT_MAX_SERIES_RESETS)
    parser.add_argument("--fast-exit-max-s", type=float, default=common.DEFAULT_FAST_EXIT_MAX_S)
    parser.add_argument("--warn-fast-exits", type=int, default=common.DEFAULT_WARN_FAST_EXITS)
    parser.add_argument("--max-fast-exits", type=int, default=common.DEFAULT_MAX_FAST_EXITS)
    parser.add_argument("--read-retries", type=int)
    parser.add_argument(
        "--read-retry-delay-s", type=float, default=common.DEFAULT_READ_RETRY_DELAY_S
    )
    parser.add_argument("--predecessor-wait-s", type=float, default=300.0)
    parser.add_argument("--predecessor-poll-s", type=float, default=2.0)


def interactive_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--interactive", action="store_true", help="no automatic resume; still recorded (#222)"
    )
    parser.add_argument(
        "--safe-mode", action="store_true", help="interactive: prompting defaults (#335)"
    )


def local_run_options(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--hub",
        metavar="NAME|HUB_ID|CHECKOUT",
        help="the hub to read (default: current run directory or git checkout)",
    )
    command.add_argument(
        "--run",
        help="the run ID under the hub's runs/ "
        "(default: current run directory, only run, or only unfinished run)",
    )
    command.add_argument("--sessions-dir", help=argparse.SUPPRESS)


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog="agent-launcher.py",
        description="Start, resume or ask a joined agent; Denise's doctor entry.",
        epilog="Supervision is per workflow: done and release stops name a fresh start for the "
        "next run, and a queued or new run needs new launchers. Except for doctor, words after "
        "--harness-args go to the harness verbatim.",
        allow_abbrev=False,
    )
    commands = top.add_subparsers(dest="action", required=True)
    begin = commands.add_parser("start", help="start an agent in its worktree with its join line")
    begin.add_argument("agent")
    begin.add_argument("--role", required=True, choices=ROLES)
    begin.add_argument("--harness", required=True, choices=common.HARNESSES)
    begin.add_argument("--model", default="")
    begin.add_argument("--effort", default="")
    begin.add_argument("--workdir", help="a remote host's clone from robomate workspace --clone")
    begin.add_argument(
        "--harness-version",
        default="",
        help="the harness CLI's own --version, declared to the hub as HUB_HARNESS_VERSION",
    )
    begin.add_argument("--uv-cache-dir", help="the agent's own isolated UV_CACHE_DIR (#285)")
    begin.add_argument(
        "--launcher-log", type=Path, help="also append launcher diagnostics to this file"
    )
    begin.add_argument(
        "--workspace-setup",
        default=common.WORKSPACE_SETUP_AUTO,
        help="shell command to prepare the worktree before launch; 'auto' (the default, "
        "as is '') syncs a uv project, 'none' disables setup",
    )
    begin.add_argument(
        "--lane-tmp-dir",
        help="the agent's explicitly assigned temporary root; Claude Code on Linux allows "
        f"at most {common.CLAUDE_LANE_TMP_LIMIT} bytes",
    )
    begin.add_argument(
        "--pytest-workers",
        type=int,
        help="the agent's PYTEST_XDIST_AUTO_NUM_WORKERS; 0 clears an inherited one",
    )
    begin.add_argument(
        "--allow-unsandboxed",
        action="store_true",
        help="Linux only: continue if sandbox preflight fails for this agent only "
        "(runs without proper sandboxing and may not work at all; not inherited by resume)",
    )
    hub_options(begin)
    interactive_options(begin)
    backoff_options(begin)
    again = commands.add_parser("resume", help="resume the saved conversation, with guards")
    again.add_argument("agent")
    again.add_argument(
        "--model",
        default=None,
        help="switch to this model on the same harness while keeping the saved conversation "
        "(pass '' to clear a saved model)",
    )
    again.add_argument(
        "--effort",
        default=None,
        help="switch to this reasoning effort on the same harness (pass '' to clear)",
    )
    again.add_argument("--resume-session", help="the exact saved conversation ID")
    again.add_argument("--hub-id", help="expected hub ID when saved metadata is missing")
    again.add_argument("--workflow-id", help="expected workflow ID when saved metadata is missing")
    again.add_argument("--stopped-at", help="known old process stop time, ISO 8601 with timezone")
    again.add_argument("--confirm-stopped", action="store_true")
    again.add_argument("--force", action="store_true", help="override advisories only")
    again.add_argument(
        "--lane-tmp-dir",
        help="replace the saved lane tmp directory; Claude Code on Linux allows at most "
        f"{common.CLAUDE_LANE_TMP_LIMIT} bytes",
    )
    again.add_argument(
        "--log-file",
        type=Path,
        help="append the resumed output to this file when the run records no log directory; "
        "the run's recorded <logs_dir>/<agent>.log is preferred",
    )
    again.add_argument(
        "--allow-unsandboxed",
        action="store_true",
        help="Linux only: continue if sandbox preflight fails for this agent only "
        "(runs without proper sandboxing and may not work at all; not inherited across resumes)",
    )
    hub_options(again)
    interactive_options(again)
    backoff_options(again)
    halt = commands.add_parser(
        "stop", help="stop the agent's attached launcher or its recorded harness"
    )
    halt.add_argument("agent")
    hub_options(halt)
    question = commands.add_parser(
        "ask", help="ask a saved conversation, or a run's post-run reviewer, questions; no hub"
    )
    question.add_argument("agent", help="a saved agent, or 'post-run' for the review follow-up")
    question.add_argument("conversation_id", nargs="?")
    question.add_argument("--fork", action="store_true", help="ask in a new conversation")
    question.add_argument("--safe-mode", action="store_true")
    question.add_argument(
        "--allow-unsandboxed",
        action="store_true",
        help="Linux only: continue if sandbox preflight fails for this ask (prints a warning)",
    )
    question.add_argument(
        "--run", help="the run whose post-run review to reopen (with agent 'post-run')"
    )
    hub_options(question)
    check = commands.add_parser("doctor", help="consult Denise about a run; no join, no hub")
    local_run_options(check)
    check.add_argument(
        "--harness",
        default="",
        choices=("claude", *denise.DOCTOR_HARNESSES, "agy"),
        help="doctor harness override (default: run's saved Denise settings)",
    )
    check.add_argument(
        "--clean-login",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="use a separate Claude Code, Codex or OpenCode login "
        "(default: run's saved Denise settings, else false)",
    )
    warning = check.add_mutually_exclusive_group()
    warning.add_argument(
        "--no-warning-on-shared-credentials",
        action="store_true",
        default=None,
        help="share OpenCode 2.x credentials without prompting",
    )
    warning.add_argument(
        "--warning-on-shared-credentials",
        action="store_false",
        dest="no_warning_on_shared_credentials",
    )
    check.add_argument("--model", default="")
    check.add_argument(
        "--effort",
        default="",
        help="reasoning effort override (OpenCode requires version 2.x and a model).",
    )
    check.add_argument(
        "--remote-worker",
        metavar="AGENT=HOST",
        action="append",
        default=[],
        help="attribute a worker's evidence to its host (repeatable)",
    )
    check.add_argument("--target", help="the target checkout (default: the hub's checkout)")
    review = commands.add_parser("post-run", help="write a headless review of a finished run")
    local_run_options(review)
    review.add_argument("--agent", choices=(*POST_RUN_AGENTS, "fresh"), default="charlie")
    review.add_argument(
        "--harness", default="", help="fresh reviewer harness (Claude Code, Codex or OpenCode)"
    )
    review.add_argument("--model", default="", help="model override for --agent fresh")
    review.add_argument("--effort", default="", help="effort override for --agent fresh")
    review.add_argument(
        "--allow-unsandboxed",
        action="store_true",
        help="allow OpenCode or native Windows Claude Code without an OS shell sandbox",
    )
    review.add_argument("--prompt-file", type=Path, help="UTF-8 review prompt template override")
    review.add_argument("--lessons-issue", default="", help="issue to check for related lessons")
    review.add_argument("--nits-issue", default="", help="issue to check for related nits")
    review.add_argument("--live-validation-issue", default="", help="live-run validation issue")
    review.add_argument(
        "--timeout-s",
        type=float,
        default=POST_RUN_TIMEOUT_S,
        help="maximum review time in seconds (default: 3600)",
    )
    review.add_argument(
        "--launcher-wait-s",
        type=float,
        default=0.0,
        help="seconds to wait for the agent launchers' locks to clear before refusing "
        "(default: 0, refuse at once)",
    )
    return top


def parse(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    words, extra = split_arguments(argv)
    args = parser().parse_args(words)
    if args.action not in ("doctor", "post-run"):
        try:
            validate_agent_name(args.agent)
        except ValueError as exc:
            raise Usage(str(exc)) from None
    for key in ("max_resumes", "read_retries"):
        value = getattr(args, key, None)
        if value is not None and value < (0 if key == "max_resumes" else 1):
            raise Usage(f"--{key.replace('_', '-')} is out of range")
    if args.action in ("start", "resume"):
        role = getattr(args, "role", None)
        if args.read_retries is None:
            args.read_retries = (
                common.DEFAULT_READ_RETRIES
                if role == "orchestrator"
                else common.DEFAULT_WORKER_READ_RETRIES
            )
        for key in (
            "resume_delay_s",
            "resume_max_delay_s",
            "resume_total_s",
            "resume_series_reset_s",
            "warn_series_resets",
            "max_series_resets",
            "fast_exit_max_s",
            "warn_fast_exits",
            "max_fast_exits",
            "read_retry_delay_s",
            "predecessor_wait_s",
        ):
            if not getattr(args, key) >= 0:
                raise Usage(f"--{key.replace('_', '-')} must not be negative")
        if (
            args.max_series_resets > 0
            and args.warn_series_resets
            and args.warn_series_resets >= args.max_series_resets
        ):
            raise Usage(
                "--warn-series-resets must be less than --max-series-resets "
                "(use 0 to disable the warning)"
            )
        if (
            args.max_fast_exits > 0
            and args.warn_fast_exits
            and args.warn_fast_exits >= args.max_fast_exits
        ):
            raise Usage(
                "--warn-fast-exits must be less than --max-fast-exits "
                "(use 0 to disable the warning)"
            )
        if not args.predecessor_poll_s > 0:
            raise Usage("--predecessor-poll-s must be positive")
        if args.safe_mode and not args.interactive:
            raise Usage("--safe-mode applies to --interactive launches")
    if args.action == "start":
        if args.pytest_workers is not None and args.pytest_workers < 0:
            raise Usage("--pytest-workers must not be negative (0 means CPU count)")
        args.harness_version = args.harness_version.strip()
    return args, extra


def main(
    argv: list[str] | None = None,
    *,
    programs: Programs | None = None,
    reader: common.HubReader | None = None,
    workspace: Callable[[str, str | None], Path] | None = None,
) -> int:
    common.safe_output_streams()
    log_append.install_stdout_locking()
    tools = Tools(programs or {}, reader, workspace or robomate_workspace)
    with ExitStack() as stack:
        try:
            args, extra = parse(sys.argv[1:] if argv is None else argv)
            if args.action == "start" and args.launcher_log is not None:
                stack.enter_context(appended_output(RunLog.open(args.launcher_log, args.agent)))
            action = {
                "start": start,
                "resume": resume,
                "stop": stop_agent,
                "ask": ask,
                "doctor": doctor,
                "post-run": post_run,
            }[args.action]
            return action(args, extra, tools)
        except Usage as exc:
            say(str(exc))
            return 2
        except common.Stop as stop:
            say(str(stop))
            return stop.code


if __name__ == "__main__":
    sys.exit(main())
