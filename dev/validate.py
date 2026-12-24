#!/usr/bin/env python3
"""Run the AGENTS.md validation steps in order, one log per step.

The step list reproduces the Validation block in AGENTS.md; a test compares the
two so they cannot drift. Each step writes its command output to its own log in
a new temporary directory and the outcome is printed as
``<step> exit <code> log <path>``. The first failing step ends the run: the end
of its log is printed and the exit status is nonzero.

    uv run --locked python dev/validate.py
    uv run --locked python dev/validate.py --skip pytest
    uv run --locked python dev/validate.py --only ruff-check --only mypy
"""

from __future__ import annotations

import argparse
import io
import os
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

from agent_hub_common.agent_dirs import agent_dir_mode

ROOT = Path(__file__).resolve().parents[1]
TAIL_LINES = 80

# One step may run several commands, as the license update diff does in
# AGENTS.md with `... --update && git diff --exit-code docs/`.
Step = tuple[str, tuple[tuple[str, ...], ...]]

STEPS: tuple[Step, ...] = (
    (
        "sync",
        (("uv", "sync", "--locked", "--all-packages", "--dev", "--compile-bytecode"),),
    ),
    ("ruff-check", (("uv", "run", "--locked", "ruff", "check", "."),)),
    ("ruff-format", (("uv", "run", "--locked", "ruff", "format", "--check", "."),)),
    ("mypy", (("uv", "run", "--locked", "mypy"),)),
    ("pytest", (("uv", "run", "--locked", "pytest", "-n", "auto"),)),
    (
        "license-check",
        (("uv", "run", "--locked", "python", "dev/dependency-licenses.py", "--check"),),
    ),
    (
        "license-update",
        (
            ("uv", "run", "--locked", "python", "dev/dependency-licenses.py", "--update"),
            ("git", "diff", "--exit-code", "docs/"),
        ),
    ),
)


def keep_console_printable() -> None:
    """Escape text a redirected console stream's encoding cannot represent."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")


def step_environment() -> dict[str, str]:
    """Run each step as if it came from the caller's shell, not a nested uv run.

    This script is normally started with ``uv run``, which marks its own
    recursion and activation and adds the project venv to ``PATH``. A step's
    ``uv run`` would then add that entry a second time and see
    ``UV_RUN_RECURSION_DEPTH=2``; code under test treats a higher depth as an
    uncertain PATH and drops only one entry
    (``agent_hub_common.launch_env.harness_path``), so the installer and
    launcher tests see a different environment than a shell run does.
    ``internal/launcher_common.launch_environment`` clears the same markers for
    the same reason; dropping the wrapper's venv entry leaves the one the
    step's own ``uv run`` adds.
    """
    environment = dict(os.environ)
    venv = environment.pop("VIRTUAL_ENV", None)
    environment.pop("UV_RUN_RECURSION_DEPTH", None)
    if venv and "PATH" in environment:
        bin_dir = os.path.normcase(
            os.path.realpath(os.path.join(venv, "Scripts" if os.name == "nt" else "bin"))
        )
        entries = [
            entry
            for entry in environment["PATH"].split(os.pathsep)
            if os.path.normcase(os.path.realpath(entry)) != bin_dir
        ]
        environment["PATH"] = os.pathsep.join(entries)
    return environment


def run_step(commands: Sequence[Sequence[str]], log_path: Path) -> int:
    """Run one step's commands in order, appending everything to its log."""
    with log_path.open("wb") as log:
        for command in commands:
            log.write(f"$ {' '.join(command)}\n".encode())
            log.flush()
            try:
                result = subprocess.run(
                    list(command),
                    cwd=ROOT,
                    env=step_environment(),
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
            except OSError as exc:
                log.write(f"could not run {command[0]}: {exc}\n".encode())
                return 127
            if result.returncode:
                # Keep the status meaningful to a shell; Windows crash codes and
                # POSIX signal codes are not 0..255 exit statuses.
                return result.returncode if 0 < result.returncode < 256 else 1
    return 0


def log_tail(log_path: Path) -> str:
    text = log_path.read_text(encoding="utf-8", errors="replace")
    tail = "".join(text.splitlines(keepends=True)[-TAIL_LINES:])
    return tail or "(the log is empty)\n"


def main(argv: Sequence[str] | None = None) -> int:
    keep_console_printable()
    names = [name for name, _ in STEPS]
    parser = argparse.ArgumentParser(
        description="Run the AGENTS.md validation steps, one log per step.",
    )
    parser.add_argument(
        "--only",
        action="append",
        choices=names,
        metavar="STEP",
        help="run only this step; repeat for more than one",
    )
    parser.add_argument(
        "--skip",
        action="append",
        choices=names,
        metavar="STEP",
        help="do not run this step; repeat for more than one",
    )
    args = parser.parse_args(argv)

    selected = [step for step in STEPS if not args.only or step[0] in args.only]
    selected = [step for step in selected if step[0] not in (args.skip or ())]
    if not selected:
        print(
            "error: no validation steps selected (the --only/--skip filters "
            "cancelled out); nothing to run",
            file=sys.stderr,
            flush=True,
        )
        return 2
    directory = Path(tempfile.gettempdir()) / f"robomate-validate-{uuid4().hex}"
    directory.mkdir(mode=agent_dir_mode())
    print(f"logs {directory}", flush=True)
    for name, commands in selected:
        log_path = directory / f"{name}.log"
        print(f"{name} running log {log_path}", flush=True)
        code = run_step(commands, log_path)
        print(f"{name} exit {code} log {log_path}", flush=True)
        if code:
            print(f"--- {name} log tail (last {TAIL_LINES} lines) ---", flush=True)
            sys.stdout.write(log_tail(log_path))
            sys.stdout.flush()
            return code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
