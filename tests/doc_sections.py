"""Locate a Markdown section for document pins (#888).

A pin that searches a whole document can pass while the copy it means to
protect is gone, because another copy of the rule satisfies the same fragment
(PR #788). ``section`` limits a pin to the heading that should carry the rule.
"""

from __future__ import annotations

import re

# ATX heading: up to three leading spaces, one to six hashes, a space, the
# title, and an optional closing run of hashes introduced by whitespace.
_ATX_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(?P<title>.*?)(?:[ \t]+#+)?[ \t]*$")
# A fenced code block opener or closer: three or more backticks or tildes.
_FENCE = re.compile(r"^[ \t]*(?P<marker>`{3,}|~{3,})")


def _headings(text: str) -> list[tuple[int, int, str]]:
    """The offset, level and title of each ATX heading outside a fence."""
    headings: list[tuple[int, int, str]] = []
    fence: str | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        fence_match = _FENCE.match(line)
        if fence is None:
            if fence_match:
                fence = fence_match.group("marker")
            else:
                heading = _ATX_HEADING.match(line.rstrip("\r\n"))
                if heading is not None:
                    headings.append((offset, len(heading.group(1)), heading.group("title").strip()))
        elif (
            fence_match is not None
            and fence_match.group("marker")[0] == fence[0]
            and len(fence_match.group("marker")) >= len(fence)
        ):
            fence = None
        offset += len(line)
    return headings


def section(text: str, heading: str, level: int | None = None) -> str:
    """Return the section titled ``heading`` as it appears in ``text``.

    Only ATX headings (``#`` through ``######``) are recognized; a heading-looking
    line inside a fenced code block is ignored. The returned text starts at the
    heading line and stops at the next heading of the same or a higher level
    (fewer hashes), or at the end of the text. Subheadings are included.
    ``heading`` is the title without its hashes; ``level`` requires that heading
    level when given.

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
