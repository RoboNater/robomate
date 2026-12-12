"""OpenCode headless policy probes decode their text output as UTF-8 (#871)."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "internal"))
HEADLESS = importlib.import_module("opencode_headless")


def test_detect_major_version_reads_utf8_from_a_real_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cp1252 parent must not decode the child's UTF-8 version banner (#871)."""

    child = tmp_path / "opencode"
    child.write_text(
        "import sys\n"
        "sys.stdout.buffer.write('opencode v2.4.1 \\u201cquoted\\u201d\\n'.encode('utf-8'))\n",
        encoding="utf-8",
    )
    # Model a Windows cp1252 parent even when this test runs on a UTF-8 host.
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: "cp1252")

    assert (
        HEADLESS.detect_major_version([sys.executable, str(child)], dict(os.environ), tmp_path) == 2
    )


def test_read_build_permissions_v2_reads_utf8_json_from_a_real_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parsed JSON keeps its non-ASCII resources from a cp1252 parent (#871)."""

    permissions = [{"action": "read", "resource": "docs/\u201cquoted\u201d", "effect": "allow"}]
    child = tmp_path / "opencode"
    listing = json.dumps([{"id": "build", "permissions": permissions}], ensure_ascii=False)
    child.write_text(
        f"import sys\nsys.stdout.buffer.write({listing!r}.encode('utf-8'))\n",
        encoding="utf-8",
    )
    # Model a Windows cp1252 parent even when this test runs on a UTF-8 host.
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: "cp1252")

    assert (
        HEADLESS.read_build_permissions_v2([sys.executable, str(child)], dict(os.environ), tmp_path)
        == permissions
    )


def test_read_build_permissions_v2_falls_back_when_the_probe_is_undecodable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strict decoding joins the existing probe-failure fallback (#871).

    POSIX raises UnicodeDecodeError from the probe; Windows reports the same
    failure in the pipe reader as a successful run with no stdout.
    """

    def decodable(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(subprocess, "run", decodable)
    assert HEADLESS.read_build_permissions_v2([sys.executable], dict(os.environ), tmp_path) is None

    def windows_decode_failure(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        return subprocess.CompletedProcess(args, 0, None, "")

    monkeypatch.setattr(subprocess, "run", windows_decode_failure)
    assert HEADLESS.read_build_permissions_v2([sys.executable], dict(os.environ), tmp_path) is None
