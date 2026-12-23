"""Temporary forge CLI shims for subprocess tests (#1051).

On native Windows a temp fake CLI must be a ``.cmd`` shim, which bare ``gh`` or
``glab`` cannot start; on POSIX it is an executable script named after the CLI.
"""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path


def install_forge_shim(bin_dir: Path, name: str, body: str) -> Path:
    """Write a fake ``gh``/``glab`` running Python source ``body`` into ``bin_dir``."""

    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / f"{name}_shim.py"
    script.write_text(body, encoding="utf-8")
    if os.name == "nt":
        shim = bin_dir / f"{name}.cmd"
        shim.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        shim = bin_dir / name
        shim.write_text(
            f'#!/bin/sh\nexec {shlex.join([sys.executable, str(script)])} "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(0o700)
    return shim


RECORD_ARGS = """\
import json
import os
import sys
from pathlib import Path

Path(os.environ["FORGE_SHIM_LOG"]).write_text(
    json.dumps(sys.argv[1:]), encoding="utf-8"
)
"""
