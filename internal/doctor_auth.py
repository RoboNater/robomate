"""Credential transfer through OpenCode's CLI and removal from its isolated profile."""

from __future__ import annotations

import re
import sqlite3
import subprocess
from contextlib import closing, suppress
from pathlib import Path

AUTH_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]*")


def transfer_opencode_login(
    program: list[str],
    source: dict[str, str],
    target: dict[str, str],
    cwd: Path,
    provider: str | None,
) -> bool:
    export = [*program, "auth", "export", "--standalone"]
    if provider:
        export.append(provider)
    # Auth command output can contain sensitive fields, including on failure.
    with subprocess.Popen(
        export,
        env=source,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as exporter:
        try:
            assert exporter.stdout is not None
            with exporter.stdout as stream:
                imported = subprocess.run(
                    [*program, "auth", "import", "--standalone"],
                    cwd=cwd,
                    env=target,
                    stdin=stream,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                    check=False,
                )
            return exporter.wait(timeout=60) == 0 and imported.returncode == 0
        finally:
            if exporter.poll() is None:
                exporter.kill()


def imported_credentials(data: Path) -> list[tuple[str, str]]:
    """Read only integration and credential IDs from Denise's copy."""
    db = data / "opencode" / "opencode.db"
    if not db.is_file():
        return []
    try:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
            return [
                (integration, credential)
                for integration, credential in connection.execute(
                    "SELECT integration_id, id FROM credential"
                )
                if isinstance(integration, str)
                and isinstance(credential, str)
                and AUTH_ID.fullmatch(integration)
                and AUTH_ID.fullmatch(credential)
            ]
    except sqlite3.Error:
        return []


def logout_credentials(
    program: list[str],
    credentials: list[tuple[str, str]],
    environment: dict[str, str],
    cwd: Path,
) -> None:
    for integration, credential in credentials:
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [*program, "auth", "logout", "--standalone", integration, credential],
                cwd=cwd,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
