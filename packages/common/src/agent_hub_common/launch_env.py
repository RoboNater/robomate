"""PATH discovery shared by the installer and joined launchers."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path


def path_before_uv_run(environment: Mapping[str, str]) -> str | None:
    """Remove the single venv bin entry that uv run adds to PATH.

    An intermediate launcher can prepend its own tool directory after uv.
    Keep any later copy of the venv bin that was already in the caller PATH.
    """
    path = environment.get("PATH")
    venv = environment.get("VIRTUAL_ENV")
    if path is None or not venv or not environment.get("UV_RUN_RECURSION_DEPTH"):
        return path
    entries = path.split(os.pathsep)
    bin_dir = Path(venv) / ("Scripts" if os.name == "nt" else "bin")
    bin_dir = bin_dir.resolve()
    for index, entry in enumerate(entries):
        if Path(entry).resolve() == bin_dir:
            del entries[index]
            return os.pathsep.join(entries) if entries else None
    return path
