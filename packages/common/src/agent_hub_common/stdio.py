"""Standard stream management for console and MCP processes."""

from __future__ import annotations

import io
import re
import sys
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from typing import TextIO

# Standard ANSI / ECMA-48 terminal control sequences:
# OSC (BEL/ST), 8-bit OSC, DCS/SOS/PM/APC (ST), CSI, 8-bit CSI, charset select,
# and standard 2-byte ESC sequences (excluding unterminated introducers).
_ANSI_SEQUENCE_RE = re.compile(
    r"(?:"
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x9d[^\x07\x9c]*(?:\x07|\x9c)"
    r"|\x1b[PX^_][^\x1b]*(?:\x1b\\)"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x9b[0-?]*[ -/]*[@-~]"
    r"|\x1b[()*+][ -~]"
    r"|\x1b[@-OQ-WYZ\\=>78c]"
    r")"
)


def escape_terminal_controls(text: str) -> str:
    """Escape control and format characters in untrusted text before terminal output.

    Preserves ``\\n`` and ``\\t``; every other Unicode category ``C`` character
    (C0/C1 controls including ESC/BEL/CR/NUL, bidi overrides, format controls)
    is replaced with its printable ASCII ``unicode_escape`` representation.
    """
    return "".join(
        char
        if char in "\n\t" or not unicodedata.category(char).startswith("C")
        else char.encode("unicode_escape").decode("ascii")
        for char in text
    )


def strip_terminal_sequences(text: str) -> str:
    """Strip ANSI/ECMA-48 escape sequences, then escape any remaining controls."""
    return escape_terminal_controls(_ANSI_SEQUENCE_RE.sub("", text))


def escape_unencodable_output() -> None:
    """Escape text a redirected console stream's encoding cannot represent.

    stderr matters as much as stdout now that logging writes hub startup lines
    there: an unencodable state path must not turn a line into a logging error.
    """
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")


@contextmanager
def reserve_stdout() -> Iterator[TextIO]:
    """Keep the original stream for MCP; send ordinary Python output to stderr.

    The MCP transport receives the yielded stream explicitly instead of
    discovering the redirected sys.stdout.
    This guards Python stream writes, not native writes to file descriptor 1
    or deliberate writes through sys.__stdout__.
    """
    protocol_stdout = sys.stdout
    with redirect_stdout(sys.stderr):
        yield protocol_stdout
