"""Proof-of-concept authorized forge CLI utility (`robomate forge`, #974 / #404).

Provides a narrow, robomate-owned wrapper for read-only forge authentication
checks so sandboxed harnesses (such as Claude Code on Linux with a co-located
or corporate GitLab host) can exclude only `robomate forge` in
`sandbox.excludedCommands` without exposing raw `gh`/`glab` flags or weakening
`denyRead` on the hub token directory.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
FORGES = ("github", "gitlab")


def validate_hostname(host: str) -> str:
    """Validate an ASCII forge hostname (rejects schemes, paths, flags, whitespace)."""

    cleaned = host.strip()
    if not cleaned or len(cleaned) > 253 or not HOSTNAME_RE.fullmatch(cleaned):
        raise ValueError(f"invalid forge hostname {host!r}")
    return cleaned


def resolve_workspace_output(raw_path: str, cwd: Path | None = None) -> Path:
    """Resolve a relative output path strictly inside `cwd`, never in a token directory."""

    base = (cwd or Path.cwd()).resolve()
    candidate = Path(raw_path)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"output path must be relative to the workspace: {raw_path!r}")
    target = base / candidate
    # Reject existing symlinks on the target itself or any parent escaping cwd.
    if target.is_symlink():
        raise ValueError(f"output path must not be a symlink: {raw_path!r}")
    resolved_parent = target.parent.resolve()
    if not resolved_parent.is_relative_to(base):
        raise ValueError(f"output path escapes workspace: {raw_path!r}")
    resolved = resolved_parent / target.name
    token_env = os.environ.get("ROBOMATE_TOKEN_FILE")
    if token_env:
        token_dir = Path(token_env).resolve().parent
        if resolved.is_relative_to(token_dir):
            raise ValueError("output path must not target the hub token directory")
    return resolved


def check_auth(forge: str, host: str, *, timeout_s: float = 45.0) -> bool:
    """Run a read-only authenticated user probe for `forge` on `host`."""

    if forge not in FORGES:
        raise ValueError(f"unsupported forge {forge!r}")
    validated_host = validate_hostname(host)
    argv = (
        ["gh", "api", "--hostname", validated_host, "user"]
        if forge == "github"
        else ["glab", "api", "--hostname", validated_host, "user"]
    )
    env = dict(os.environ)
    env.update(GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1")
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
        return False
    return result.returncode == 0


def add_subparser(commands: Any) -> None:
    """Register `robomate forge` on the main CLI subparsers."""

    forge = commands.add_parser(
        "forge",
        help="run scoped, read-only forge checks (proof of concept, #974 / #404)",
    )
    sub = forge.add_subparsers(dest="forge_command", required=True)
    auth = sub.add_parser(
        "auth-check",
        help="verify authenticated read-only API access to a GitHub or GitLab host",
    )
    auth.add_argument("--forge", choices=FORGES, required=True, help="target forge kind")
    auth.add_argument("--host", required=True, help="target forge hostname")
    auth.add_argument(
        "--output",
        help="optional workspace-relative path to write the compact JSON result",
    )


def run(args: argparse.Namespace) -> int:
    """Dispatch `robomate forge` subcommands."""

    if args.forge_command != "auth-check":
        raise ValueError(f"unsupported forge subcommand {args.forge_command!r}")
    host = validate_hostname(args.host)
    output_path = resolve_workspace_output(args.output) if args.output else None
    ok = check_auth(args.forge, host)
    payload = {"forge": args.forge, "host": host, "ok": ok}
    rendered = json.dumps(payload, sort_keys=True)
    if output_path is not None:
        output_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered, flush=True)
    return 0 if ok else 1
