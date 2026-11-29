"""PATH discovery shared by the installer and joined launchers."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path


def path_before_uv_run(environment: Mapping[str, str]) -> str | None:
    """Remove the single leading venv bin entry that uv run adds to PATH."""
    path = environment.get("PATH")
    venv = environment.get("VIRTUAL_ENV")
    if path is None or not venv or not environment.get("UV_RUN_RECURSION_DEPTH"):
        return path
    entries = path.split(os.pathsep)
    bin_dir = Path(venv) / ("Scripts" if os.name == "nt" else "bin")
    if Path(entries[0]).resolve() != bin_dir.resolve():
        return path
    return os.pathsep.join(entries[1:]) if len(entries) > 1 else None
