"""Bound guide pages by their JSON-escaped size for MCP clients."""

import json

PAGE_MINIMUM_ERROR = (
    "page must be at least 1; start at page=1 and follow the page count in the guide"
)


def unchanged_guide_text(role: str, sha256: str) -> str:
    """The compact reply for a guide the hub confirmed unchanged this session (#22 Step 4)."""

    return (
        f"unchanged ({sha256}): the copy you received earlier in this session still applies; "
        f"call get_role_guide(role={role}, force=True) if your context was compacted"
    )


def guide_page(guide: str, page: int) -> str:
    """Return a numbered page; its JSON-escaped content is at most 18 KB."""
    if page < 1:
        raise ValueError(PAGE_MINIMUM_ERROR)
    pages: list[str] = []
    start = 0
    size = 0
    for index, char in enumerate(guide):
        char_size = len(json.dumps(char, ensure_ascii=True)) - 2
        if size + char_size > 18000:
            pages.append(guide[start:index])
            start = index
            size = 0
        size += char_size
    pages.append(guide[start:])
    if page > len(pages):
        raise ValueError(f"page exceeds guide page count ({len(pages)})")
    return f"Page {page}/{len(pages)}\n" + pages[page - 1]
