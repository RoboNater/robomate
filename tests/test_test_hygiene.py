"""Test hygiene: no test roots scratch work at a hard-coded ``/tmp`` (#889).

A worker sandbox can mount ``/tmp`` read-only, so a test that creates its
scratch root there errors only in that environment while CI stays green
(#769, PR #793). The one place allowed to name that root is the shared
``short_lane_tmp`` fixture in ``conftest.py``: it probes writability and skips
with the reason. This check walks every test module's AST, so a new literal is
found by search rather than a hand-kept list, and it names the file and line.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
SHARED_FIXTURE_FILE = TESTS / "conftest.py"
SHARED_FIXTURE_NAME = "short_lane_tmp"
# Spelled from parts: this module is scanned too, and a literal "/tmp" here
# would flag the checker itself.
TMP_ROOT = "/" + "tmp"


def _shared_fixture_constants(tree: ast.Module) -> set[int]:
    """Ids of the string constants inside the one fixture allowed to name the root."""

    allowed: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == SHARED_FIXTURE_NAME:
            for child in ast.walk(node):
                allowed.add(id(child))
    return allowed


def hard_coded_tmp_constants(path: Path) -> list[str]:
    """``path:line`` for each string constant equal to or starting with the root."""

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    allowed = _shared_fixture_constants(tree) if path == SHARED_FIXTURE_FILE else set()
    return [
        f"{path.relative_to(ROOT).as_posix()}:{node.lineno}: {node.value!r}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith(TMP_ROOT)
        and id(node) not in allowed
    ]


def test_no_test_roots_scratch_at_a_hard_coded_tmp() -> None:
    """Every test but the shared fixture must use ``tmp_path`` or stub the check."""

    offenders = [
        offender
        for path in sorted(TESTS.rglob("*.py"))
        for offender in hard_coded_tmp_constants(path)
    ]
    assert not offenders, (
        "hard-coded /tmp root in a test; use pytest's tmp_path, or the shared "
        "short_lane_tmp fixture, which probes writability and skips with the "
        "reason (#889):\n" + "\n".join(offenders)
    )
