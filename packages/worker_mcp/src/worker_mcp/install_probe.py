"""Source identity for the local, unjoined installer probe."""

from __future__ import annotations

import json
import subprocess
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path

PROBE_ENV = "ROBOMATE_INSTALL_PROBE"
PROBE_CAPABILITY = "robomate.install"


def source_identity() -> dict[str, str]:
    """Identify the code serving MCP, including editable and Git tool installs."""
    package = Path(__file__).resolve().parent
    identity = {"version": version("worker-mcp")}
    for root in package.parents:
        if not (root / "uv.lock").is_file() or package != (
            root / "packages" / "worker_mcp" / "src" / "worker_mcp"
        ):
            continue
        identity["checkout"] = str(root)
        try:
            head = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=5,
                check=True,
            )
            identity["revision"] = head.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        return identity

    try:
        metadata = distribution("robomate").read_text("direct_url.json")
        commit = json.loads(metadata or "{}").get("vcs_info", {}).get("commit_id")
        if isinstance(commit, str):
            identity["revision"] = commit
    except (PackageNotFoundError, OSError, ValueError):
        pass
    if "revision" not in identity:
        identity["installation"] = str(package)
    return identity
