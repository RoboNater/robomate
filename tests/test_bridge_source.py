"""Bridge source identity (#814): validation and hub/bridge revision warnings."""

import pytest
from agent_hub.bridge_source import bridge_revision_warning, sanitize_bridge_source


def test_known_fields_are_kept_and_unknown_fields_ignored() -> None:
    source = sanitize_bridge_source(
        {
            "version": "0.1.0",
            "checkout": "/src/robomate",
            "revision": "a" * 40,
            "dirty": True,
            "installation": "/venv/worker_mcp",
            "skills": "/src/robomate/skills",
        }
    )

    assert source == {
        "version": "0.1.0",
        "checkout": "/src/robomate",
        "revision": "a" * 40,
        "dirty": True,
        "installation": "/venv/worker_mcp",
    }


def test_an_empty_report_is_none() -> None:
    assert sanitize_bridge_source(None) is None
    assert sanitize_bridge_source({}) is None
    assert sanitize_bridge_source({"skills": "/src/robomate/skills"}) is None


@pytest.mark.parametrize(
    "value",
    [
        "not-an-object",
        {"revision": 40},
        {"revision": "a" * 1025},
        {"dirty": "yes"},
    ],
)
def test_a_malformed_report_is_refused(value: object) -> None:
    with pytest.raises(ValueError, match="bridge source"):
        sanitize_bridge_source(value)


def test_a_different_commit_warns_and_the_same_one_does_not() -> None:
    warning = bridge_revision_warning({"revision": "B" * 40}, "a" * 40)

    assert warning == f"bridge revision mismatch (bridge {'b' * 40}, hub {'a' * 40})"
    assert bridge_revision_warning({"revision": "A" * 40}, "a" * 40) is None
    assert bridge_revision_warning({"revision": "unknown"}, "a" * 40) is None
    assert bridge_revision_warning(None, "unknown") is None
