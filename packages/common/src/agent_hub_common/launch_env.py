"""PATH discovery shared by the installer and joined launchers."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path


def harness_path(environment: Mapping[str, str]) -> tuple[str | None, str | None]:
    """Return the child PATH and any uncertainty about which entries uv added.

    Direct launches keep the caller PATH, including an explicitly activated venv.
    The single-uv route removes one added entry, even if an intermediate launcher
    prepended another directory. A higher or unfamiliar depth is not a count of
    entries: it may have been inherited. Exclude every copy of the current uv
    environment's executable directory in that case.
    """
    path = environment.get("PATH")
    venv = environment.get("VIRTUAL_ENV")
    depth = environment.get("UV_RUN_RECURSION_DEPTH")
    if path is None or not venv or not depth:
        return path, None
    bin_dir = (Path(venv) / ("Scripts" if os.name == "nt" else "bin")).resolve()
    single = depth == "1"
    kept = []
    removed = False
    for entry in path.split(os.pathsep):
        if (not single or not removed) and Path(entry).resolve() == bin_dir:
            removed = True
        else:
            kept.append(entry)
    uncertainty = None
    if removed and not single:
        uncertainty = f"cannot tell which entries for {bin_dir} were on the caller PATH before uv"
    return os.pathsep.join(kept) if kept else None, uncertainty
