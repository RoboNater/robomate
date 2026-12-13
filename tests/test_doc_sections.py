"""#888: `section()` scopes a document pin to the heading that carries a rule."""

from __future__ import annotations

import pytest
from doc_sections import section

TEXT = (
    "# Guide\n"
    "\n"
    "intro\n"
    "\n"
    "## First\n"
    "\n"
    "first body\n"
    "\n"
    "### Nested\n"
    "\n"
    "nested body\n"
    "\n"
    "## Second\n"
    "\n"
    "second body\n"
)


def test_section_runs_to_the_next_heading_of_the_same_or_higher_level() -> None:
    assert section(TEXT, "First") == "## First\n\nfirst body\n\n### Nested\n\nnested body\n\n"
    assert section(TEXT, "Second") == "## Second\n\nsecond body\n"


def test_a_section_includes_its_subheadings() -> None:
    assert section(TEXT, "Nested") == "### Nested\n\nnested body\n\n"


def test_a_level_stops_a_subsection_at_the_next_higher_heading() -> None:
    assert section(TEXT, "Nested", level=3) == "### Nested\n\nnested body\n\n"


def test_a_missing_heading_raises() -> None:
    with pytest.raises(ValueError, match=r"missing heading 'Absent'"):
        section(TEXT, "Absent")


def test_a_heading_counted_twice_raises() -> None:
    text = "## Rule\n\nfirst copy\n\n## Rule\n\nsecond copy\n"

    with pytest.raises(ValueError, match=r"heading 'Rule' appears 2 times"):
        section(text, "Rule")
    with pytest.raises(ValueError, match=r"heading 'Rule' appears 2 times"):
        section(text, "Rule", level=2)


def test_a_level_selects_one_of_two_same_titled_headings() -> None:
    text = "# Overview\n\n## Detail\n\nlevel two\n\n### Detail\n\nlevel three\n\n## End\n"

    assert section(text, "Detail", level=2) == (
        "## Detail\n\nlevel two\n\n### Detail\n\nlevel three\n\n"
    )
    assert section(text, "Detail", level=3) == "### Detail\n\nlevel three\n\n"
    with pytest.raises(ValueError, match=r"heading 'Detail' appears 2 times"):
        section(text, "Detail")


def test_a_level_that_matches_no_heading_raises() -> None:
    with pytest.raises(ValueError, match=r"missing level 4 heading 'Nested'"):
        section(TEXT, "Nested", level=4)


@pytest.mark.parametrize("level", [0, 7, -1])
def test_an_out_of_range_level_raises(level: int) -> None:
    with pytest.raises(ValueError, match="heading level must be 1-6"):
        section(TEXT, "First", level=level)


def test_a_fenced_heading_is_code_not_a_section() -> None:
    text = "## Before\n\n```markdown\n## Not a heading\n```\n\n## Real\n\nbody\n"

    with pytest.raises(ValueError, match=r"missing heading 'Not a heading'"):
        section(text, "Not a heading")
    assert section(text, "Before") == ("## Before\n\n```markdown\n## Not a heading\n```\n\n")


def test_a_fence_closer_must_be_the_marker_alone() -> None:
    """#888 r1-2: a marker with suffix text is code, not a closing fence."""

    text = "## A\n\n```\n```with-suffix\n## A\n```\n\n## B\n\nbody\n"

    assert section(text, "A") == "## A\n\n```\n```with-suffix\n## A\n```\n\n"


def test_a_backtick_fence_opener_cannot_carry_a_backtick() -> None:
    """#888 r2-1: inline code after three backticks is not a fence opener."""

    text = "## A\n\n```Run `make` locally.```\n\n## B\n\nmoved text\n"

    assert section(text, "A") == "## A\n\n```Run `make` locally.```\n\n"


def test_a_fence_closer_may_be_indented_and_carry_trailing_spaces() -> None:
    text = "## A\n\n  ```python\n  code\n   ```   \n\n## B\n"

    assert section(text, "A") == "## A\n\n  ```python\n  code\n   ```   \n\n"


def test_a_tilde_fence_hides_headings_too() -> None:
    text = "## A\n\n~~~\n## Not a heading\n~~~\n\n## B\n"

    with pytest.raises(ValueError, match=r"missing heading 'Not a heading'"):
        section(text, "Not a heading")


def test_a_bare_heading_is_an_empty_section_boundary() -> None:
    """#888 r1-2: `##` closes the previous section like any other heading."""

    text = "## A\n\nbody\n\n##\n\nother\n\n## C\n\nlast\n"

    assert section(text, "A") == "## A\n\nbody\n\n"
    assert section(text, "") == "##\n\nother\n\n"


def test_only_the_whole_heading_title_matches() -> None:
    with pytest.raises(ValueError, match=r"missing heading 'Fir'"):
        section(TEXT, "Fir")


def test_closing_hashes_are_not_part_of_the_title() -> None:
    assert section("## Closed ##\n\nbody\n", "Closed") == "## Closed ##\n\nbody\n"


def test_crlf_line_endings_keep_their_offsets() -> None:
    text = "## A\r\n\r\nbody\r\n\r\n## B\r\n"

    assert section(text, "A") == "## A\r\n\r\nbody\r\n\r\n"
