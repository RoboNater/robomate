"""Keep the repository's index and checkout attributes portable (#590)."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=True).stdout


def test_tracked_text_has_lf_in_index() -> None:
    entries = git("ls-files", "--eol", "-z").split(b"\0")
    bad = []
    for entry in filter(None, entries):
        metadata, path = entry.split(b"\t", 1)
        index = metadata.split()[0]
        if not path.lower().endswith((b".cmd", b".bat")) and index not in (
            b"i/lf",
            b"i/none",
            b"i/-text",
        ):
            bad.append(entry)
    assert not bad, bad


def test_checkout_attributes() -> None:
    paths = ["example.txt", "example.cmd", "example.bat", "example.png"]
    lines = git("check-attr", "text", "eol", "--", *paths).decode("utf-8").splitlines()
    assert lines == [
        "example.txt: text: auto",
        "example.txt: eol: lf",
        "example.cmd: text: set",
        "example.cmd: eol: crlf",
        "example.bat: text: set",
        "example.bat: eol: crlf",
        "example.png: text: unset",
        "example.png: eol: lf",
    ]
