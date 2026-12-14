"""Permissions for directories an agent's sandbox must be able to enter."""

import os


def agent_dir_mode() -> int:
    """Preserve inherited Windows ACLs while keeping POSIX directories private."""
    return 0o777 if os.name == "nt" else 0o700
