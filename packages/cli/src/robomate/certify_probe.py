"""Standalone shell probe copied into an isolated certification worktree."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def run(*args: str) -> bool:
    env = dict(os.environ)
    if args[0] == "git":
        env = {key: value for key, value in env.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1")
    program = args[0]
    if program in ("gh", "glab"):
        executable = shutil.which(program)
        if executable is None:
            return False
        program = executable
    try:
        result = subprocess.run(
            (program, *args[1:]),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=45,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _read_prechecked_gitlab_auth(gitlab_host: str) -> bool | None:
    """Read `certification-gitlab-auth.json` written by `robomate forge auth-check` (#974)."""

    record = Path("certification-gitlab-auth.json")
    if not record.exists() or record.is_symlink():
        return None
    try:
        if record.stat().st_size > 1024:
            return None
        data = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        isinstance(data, dict)
        and data.get("forge") == "gitlab"
        and data.get("host") == gitlab_host
        and isinstance(data.get("ok"), bool)
    ):
        return bool(data["ok"])
    return None


def main(identity: str, gitlab_host: str, token_probe: str, synthetic: str) -> None:
    # Endpoints require authenticated users. Discard all identity and error output.
    prechecked_gitlab = _read_prechecked_gitlab_auth(gitlab_host)
    gitlab_auth = (
        prechecked_gitlab
        if prechecked_gitlab is not None
        else run("glab", "api", "--hostname", gitlab_host, "user")
    )
    checks = {
        "github_auth": run("gh", "api", "--hostname", "github.com", "user"),
        "gitlab_auth": gitlab_auth,
    }
    if token_probe == "shell-deny":
        try:
            with Path(synthetic).open("rb"):
                checks["shell_read_denied"] = False
        except (PermissionError, FileNotFoundError):
            # Some harnesses mask denied paths; the driver checks it exists.
            checks["shell_read_denied"] = True
        except OSError:
            checks["shell_read_denied"] = False
    Path("certification-commit.txt").write_bytes(identity.encode("ascii") + b"\n")
    branch = f"certify/{identity}"
    checks["commit"] = (
        run("git", "switch", "--no-track", "-c", branch, "origin/main")
        and run("git", "add", "--", "certification-commit.txt")
        and run("git", "commit", "-m", f"Certification canary {identity}")
    )
    checks["push"] = checks["commit"] and run("git", "push", "origin", f"HEAD:refs/heads/{branch}")
    Path("certification-checks.json").write_text(json.dumps(checks), encoding="utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:])
