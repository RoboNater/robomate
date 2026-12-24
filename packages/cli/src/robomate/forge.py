"""Authorized forge CLI utility (`robomate forge`, #974 / #404).

A narrow, robomate-owned wrapper for read-only forge authentication checks so a
sandboxed harness can exclude only `robomate forge` in
`sandbox.excludedCommands` without exposing raw `gh`/`glab` flags or weakening
`denyRead` on the hub token directory. Claude Code's Linux sandbox refuses an
outbound connection to a host that resolves to loopback, link-local or one of
the machine's own addresses (its SSRF guard), even when the host is in
`sandbox.network.allowedDomains`; a co-located or corporate GitLab host needs
this top-level escape hatch (#974, #404).

Extension points for scoped forge read/write operations toward #404: add an
allowlisted parser in `add_subparser` and a handler in `HANDLERS`. A handler
receives no raw passthrough flags, validates its forge with `FORGES` and its
host with `validate_hostname`, and routes every path through
`resolve_workspace_output` so it stays inside the working directory. Raw API
responses are discarded, never echoed or logged.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
FORGES = ("github", "gitlab")
EXIT_OK = 0
EXIT_AUTH_FAILED = 1
EXIT_USAGE = 2
_TOKEN_ENV_VARS = ("ROBOMATE_TOKEN_FILE", "HUB_TOKEN_FILE")


def validate_hostname(host: str) -> str:
    """Validate an ASCII forge hostname, rejecting schemes, paths and look-alikes.

    The host must be a bare DNS name: ASCII letters, digits, hyphens and dots,
    each label starting and ending with an alphanumeric character and at most 63
    characters long. Schemes, ports, paths, query strings, whitespace, flags and
    non-ASCII look-alike characters are all rejected. Ports are not accepted
    because the underlying forge CLIs use their own configured transport.
    """

    if not isinstance(host, str) or not host or len(host) > 253:
        raise ValueError(f"invalid forge hostname {host!r}")
    if host != host.strip() or not HOSTNAME_RE.fullmatch(host):
        raise ValueError(f"invalid forge hostname {host!r}")
    return host


def _token_directories() -> list[Path]:
    """The hub token directories named by this environment, if any."""

    directories: list[Path] = []
    for name in _TOKEN_ENV_VARS:
        raw = os.environ.get(name)
        if not raw:
            continue
        try:
            token = Path(raw).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        directories.append(token.parent)
    return directories


def resolve_workspace_output(raw_path: str, cwd: Path | None = None) -> Path:
    """Resolve a relative output path strictly inside `cwd`, never in a token directory.

    The path must be relative, must not contain a `..` component, its parent
    directory must exist, and no parent symlink may resolve outside `cwd`. The
    final component may not be a symlink, so a write cannot follow one. The
    resolved target may not fall inside a hub token directory named by
    `ROBOMATE_TOKEN_FILE` or `HUB_TOKEN_FILE`.
    """

    base = (cwd or Path.cwd()).resolve()
    if not raw_path:
        raise ValueError("output path must be relative to the workspace: ''")
    candidate = Path(raw_path)
    if candidate.is_absolute() or candidate.anchor or ".." in candidate.parts:
        raise ValueError(f"output path must be relative to the workspace: {raw_path!r}")
    target = base / candidate
    if target == base:
        raise ValueError(f"output path names the workspace directory: {raw_path!r}")
    if target.is_symlink():
        raise ValueError(f"output path must not be a symlink: {raw_path!r}")
    if target.is_dir():
        raise ValueError(f"output path names a directory: {raw_path!r}")
    try:
        resolved_parent = target.parent.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError(f"output directory does not exist: {raw_path!r}") from None
    if not resolved_parent.is_relative_to(base):
        raise ValueError(f"output path escapes workspace: {raw_path!r}")
    resolved = resolved_parent / target.name
    if any(resolved.is_relative_to(directory) for directory in _token_directories()):
        raise ValueError("output path must not target the hub token directory")
    return resolved


def _write_output(path: Path, rendered: str) -> None:
    """Write compact JSON without following a symlink planted after validation."""

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(rendered.encode("utf-8"))


def check_auth(forge: str, host: str, *, timeout_s: float = 45.0) -> bool:
    """Run a read-only authenticated user probe for `forge` on `host`.

    Only the exit status is used: stdout and stderr are discarded so no token,
    account detail or raw API response can reach this process's output.
    """

    if forge not in FORGES:
        raise ValueError(f"unsupported forge {forge!r}")
    if timeout_s <= 0:
        raise ValueError("auth-check timeout must be positive")
    validated_host = validate_hostname(host)
    program = "gh" if forge == "github" else "glab"
    executable = shutil.which(program)
    if executable is None:
        # A missing CLI means the host is not authenticated for this process.
        return False
    argv = [executable, "api", "--hostname", validated_host, "user"]
    env = dict(os.environ)
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GH_PROMPT_DISABLED="1",
        GH_NO_UPDATE_NOTIFIER="1",
        NO_COLOR="1",
        CLICOLOR="0",
    )
    try:
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        # A missing CLI, an unusable executable or a hung network probe all
        # mean the host is not authenticated for this process.
        return False
    return result.returncode == 0


def _write_compact_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _auth_check(args: argparse.Namespace) -> int:
    """`auth-check`: verify read-only authenticated access to one forge host."""

    if args.forge not in FORGES:
        raise ValueError(f"unsupported forge {args.forge!r}")
    host = validate_hostname(args.host)
    output = resolve_workspace_output(args.output) if args.output is not None else None
    ok = check_auth(args.forge, host)
    rendered = _write_compact_json({"forge": args.forge, "host": host, "ok": ok})
    if output is not None:
        _write_output(output, rendered + "\n")
    print(rendered, flush=True)
    return EXIT_OK if ok else EXIT_AUTH_FAILED


# Extension point (#404): one allowlisted handler per subcommand. A handler
# must validate its forge and host and may write files only through
# `resolve_workspace_output`.
HANDLERS: dict[str, Callable[[argparse.Namespace], int]] = {"auth-check": _auth_check}
SUBCOMMANDS = tuple(HANDLERS)


def add_subparser(commands: Any) -> None:
    """Register `robomate forge` and its allowlisted subcommands on the CLI."""

    forge = commands.add_parser(
        "forge",
        help="run allowlisted, robomate-owned forge checks (#974 / #404)",
        description=(
            "Allowlisted forge operations that stay safe to exclude by name from a "
            "harness sandbox: hosts are validated and file arguments stay inside the "
            "working directory."
        ),
    )
    sub = forge.add_subparsers(dest="forge_command", metavar="SUBCOMMAND", required=True)
    auth = sub.add_parser(
        "auth-check",
        help="verify authenticated read-only API access to a GitHub or GitLab host",
        description=(
            "Run one read-only authenticated API probe, discard its output, and print "
            'compact JSON: {"forge": ..., "host": ..., "ok": ...}. Exit 0 when '
            "authenticated, 1 when it is not, and 2 on invalid input."
        ),
    )
    auth.add_argument("--forge", choices=FORGES, required=True, help="target forge kind")
    auth.add_argument("--host", required=True, help="target forge hostname")
    auth.add_argument(
        "--output",
        help="optional workspace-relative path to write the compact JSON result",
    )


def run(args: argparse.Namespace) -> int:
    """Dispatch an allowlisted `robomate forge` subcommand.

    Usage and boundary errors print to stderr and return 2; a completed check
    prints its compact JSON to stdout and returns 0 or 1.
    """

    try:
        command = getattr(args, "forge_command", None)
        handler = HANDLERS.get(command) if isinstance(command, str) else None
        if handler is None:
            raise ValueError(f"unsupported forge subcommand {command!r}")
        return handler(args)
    except (ValueError, OSError) as exc:
        print(f"robomate: {exc}", file=sys.stderr)
        return EXIT_USAGE
