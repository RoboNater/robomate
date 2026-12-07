"""Bridge and hub compatibility information for worker registration."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from functools import cache
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path
from typing import TYPE_CHECKING

from .constants import UNKNOWN

if TYPE_CHECKING:
    from pydantic import BaseModel


@cache
def installed_version(distribution: str) -> str:
    try:
        return version(distribution)
    except PackageNotFoundError:
        return UNKNOWN


def source_revision(root: Path | None) -> str:
    """Read the checkout HEAD, or the installed tool's recorded Git commit."""
    if root is not None and (root / ".git").exists() and (root / "pyproject.toml").is_file():
        try:
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                stdin=subprocess.DEVNULL,
                timeout=5,
                check=True,
            )
            revision = result.stdout.strip().lower()
            if re.fullmatch(r"[0-9a-f]{40}", revision):
                return revision
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        data = json.loads(distribution("robomate").read_text("direct_url.json") or "{}")
        commit = data.get("vcs_info", {}).get("commit_id")
        if isinstance(commit, str) and re.fullmatch(r"[0-9a-fA-F]{40}", commit):
            return commit.lower()
    except (PackageNotFoundError, OSError, ValueError, AttributeError, TypeError):
        pass
    return UNKNOWN


@cache
def result_schema_fingerprint(*models: type[BaseModel]) -> str:
    """Hash the complete result schemas, independent of model and key order."""
    schemas = sorted(
        json.dumps(model.model_json_schema(), sort_keys=True, separators=(",", ":"))
        for model in models
    )
    return hashlib.sha256("\n".join(schemas).encode("utf-8")).hexdigest()
