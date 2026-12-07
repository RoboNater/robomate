"""Source identity for the local, unjoined installer probe."""

from __future__ import annotations

import json
import os
import subprocess
import sysconfig
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path
from typing import Any

PROBE_ENV = "ROBOMATE_INSTALL_PROBE"
PROBE_CAPABILITY = "robomate.install"

# Also checked by scripts/install-tool.py before a pinned tool install is accepted.
PYWIN32_FILES = (
    "adodbapi",
    "pythonwin",
    "pywin32_system32",
    "pywin32.pth",
    "win32",
    "win32com",
    "win32comext",
)


def pywin32_problem() -> str | None:
    if os.name != "nt":
        return None
    try:
        distribution("pywin32")
    except PackageNotFoundError:
        sites = {Path(sysconfig.get_path(key)) for key in ("purelib", "platlib")}
        if not any((site / name).exists() for site in sites for name in PYWIN32_FILES):
            return None
    return (
        "pywin32 is present; reinstall with scripts/install-tool.py "
        "(uv run --no-project) to exclude pywin32"
    )


def source_identity() -> dict[str, Any]:
    """Identify the code serving MCP, including editable and Git tool installs."""
    package = Path(__file__).resolve().parent
    identity: dict[str, Any] = {"version": version("worker-mcp")}
    for root in package.parents:
        if not (root / "uv.lock").is_file() or package != (
            root / "packages" / "worker_mcp" / "src" / "worker_mcp"
        ):
            continue
        identity["checkout"] = str(root)
        identity["skills"] = str(root / "skills")
        try:
            head = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                stdin=subprocess.DEVNULL,
                timeout=5,
                check=True,
            )
            identity["revision"] = head.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            status = subprocess.run(
                ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                stdin=subprocess.DEVNULL,
                timeout=5,
                check=True,
            )
            identity["dirty"] = bool(status.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            pass
        return identity

    try:
        tool = distribution("robomate")
        identity["skills"] = str(Path(str(tool.locate_file("robomate_assets/skills"))).resolve())
        if problem := pywin32_problem():
            identity["problem"] = problem
        metadata = tool.read_text("direct_url.json")
        commit = json.loads(metadata or "{}").get("vcs_info", {}).get("commit_id")
        if isinstance(commit, str):
            identity["revision"] = commit
    except (PackageNotFoundError, OSError, ValueError):
        pass
    identity["installation"] = str(package)
    return identity
