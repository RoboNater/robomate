"""Locate a Markdown section for document pins (#888).

A pin that searches a whole document can pass while the copy it means to
protect is gone, because another copy of the rule satisfies the same fragment
(PR #788). ``section`` limits a pin to the heading that should carry the rule.
"""

from __future__ import annotations

import re

# ATX heading: up to three leading spaces, one to six hashes, then a space, a
# tab, or the end of the line. The title may end with a closing hash run.
_ATX_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*))?$")
_CLOSING_HASHES = re.compile(r"(?:^|[ \t])#+$")
# A fenced code block opener: three or more backticks or tildes, then an info
# string. A closer is the same marker followed by whitespace only. A backtick
# fence's info string may not contain a backtick (CommonMark).
_FENCE_OPEN = re.compile(r"^ {0,3}(?P<marker>`{3,}|~{3,})(?P<info>.*)$")
_FENCE_CLOSE = re.compile(r"^ {0,3}(?P<marker>`{3,}|~{3,})[ \t]*$")


def _fence_opener(line: str) -> str | None:
    """The opening marker, or None when the line does not open a fence."""
    match = _FENCE_OPEN.match(line)
    if match is None:
        return None
    marker = match.group("marker")
    if marker[0] == "`" and "`" in match.group("info"):
        return None
    return marker


def _atx_heading(line: str) -> tuple[int, str] | None:
    """The level and title of an ATX heading line, or None."""
    match = _ATX_HEADING.match(line)
    if match is None:
        return None
    title = (match.group(2) or "").rstrip(" \t")
    closing = _CLOSING_HASHES.search(title)
    if closing is not None:
        title = title[: closing.start()].rstrip(" \t")
    return len(match.group(1)), title


def _headings(text: str) -> list[tuple[int, int, str]]:
    """The offset, level and title of each ATX heading outside a fence."""
    headings: list[tuple[int, int, str]] = []
    fence: str | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if fence is None:
            opener = _fence_opener(stripped)
            if opener is not None:
                fence = opener
            else:
                heading = _atx_heading(stripped)
                if heading is not None:
                    headings.append((offset, heading[0], heading[1]))
        else:
            closer = _FENCE_CLOSE.match(stripped)
            if (
                closer is not None
                and closer.group("marker")[0] == fence[0]
                and len(closer.group("marker")) >= len(fence)
            ):
                fence = None
        offset += len(line)
    return headings


def section(text: str, heading: str, level: int | None = None) -> str:
    """Return the section titled ``heading`` as it appears in ``text``.

    Only ATX headings (``#`` through ``######``) are recognized; a heading-looking
    line inside a fenced code block is ignored, and a closing fence is only the
    marker followed by whitespace. The returned text starts at the heading line
    and stops at the next heading of the same or a higher level (fewer hashes),
    or at the end of the text. Subheadings are included. ``heading`` is the
    title without its hashes; an empty heading such as ``##`` has the empty
    title. ``level`` requires that heading level when given.

    Raises ``ValueError`` when no heading has that title at that level, when the
    title appears more than once, or when ``level`` is outside 1-6.
    """
    if level is not None and not 1 <= level <= 6:
        raise ValueError(f"heading level must be 1-6, not {level}")

    headings = _headings(text)
    matches = [
        (offset, matched_level)
        for offset, matched_level, title in headings
        if title == heading and (level is None or matched_level == level)
    ]
    if not matches:
        wanted = f"level {level} heading" if level is not None else "heading"
        raise ValueError(f"missing {wanted} {heading!r}")
    if len(matches) > 1:
        raise ValueError(f"heading {heading!r} appears {len(matches)} times")

    start, matched_level = matches[0]
    end = len(text)
    for offset, other_level, _ in headings:
        if offset > start and other_level <= matched_level:
            end = offset
            break
    return text[start:end]
