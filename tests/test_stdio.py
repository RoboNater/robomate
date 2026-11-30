"""Console escaping preserves encodings and leaves non-console streams alone."""

import io
import sys

import pytest
from agent_hub_common.stdio import (
    escape_terminal_controls,
    escape_unencodable_output,
    strip_terminal_sequences,
)


def test_console_output_preserves_encoding_and_escapes_unencodable_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (
        io.BytesIO() as buffer,
        io.TextIOWrapper(buffer, encoding="cp1252", newline="\n") as stdout,
    ):
        monkeypatch.setattr(sys, "stdout", stdout)
        escape_unencodable_output()
        print("drivér → ā", flush=True)
        assert stdout.encoding == "cp1252"
        assert buffer.getvalue() == b"driv\xe9r \\u2192 \\u0101\n"


def test_console_error_output_escapes_unencodable_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#377: logging writes the hub's startup lines to stderr."""

    with (
        io.BytesIO() as buffer,
        io.TextIOWrapper(buffer, encoding="cp1252", newline="\n") as stderr,
    ):
        monkeypatch.setattr(sys, "stderr", stderr)
        escape_unencodable_output()
        print("drivér → ā", file=stderr, flush=True)
        assert buffer.getvalue() == b"driv\xe9r \\u2192 \\u0101\n"


def test_console_output_allows_non_file_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    with io.StringIO() as stdout:
        monkeypatch.setattr(sys, "stdout", stdout)
        escape_unencodable_output()
        print("→ ā")
        assert stdout.getvalue() == "→ ā\n"


def test_escape_terminal_controls_escapes_controls_and_preserves_newlines() -> None:
    raw = "ok\tline\n\x1b[31mred\x1b[0m \u202ebidi\x07"
    escaped = escape_terminal_controls(raw)
    assert "\x1b" not in escaped
    assert "\x07" not in escaped
    assert "\u202e" not in escaped
    assert escaped == "ok\tline\n\\x1b[31mred\\x1b[0m \\u202ebidi\\x07"


def test_strip_terminal_sequences_removes_ansi_and_escapes_leftovers() -> None:
    raw = (
        "\x1b[Kplain \x1b[31mred\x1b[0m \x1b]0;title\x07 \x1b]8;;https://example\x1b\\link"
        " \u202ebidi \x1b]0;unterminated → done"
    )
    cleaned = strip_terminal_sequences(raw)
    assert "\x1b" not in cleaned
    assert "\x07" not in cleaned
    assert "\u202e" not in cleaned
    assert "[31m" not in cleaned
    assert "[0m" not in cleaned
    assert "[K" not in cleaned
    assert "title" not in cleaned
    assert cleaned == "plain red  link \\u202ebidi \\x1b]0;unterminated → done"
