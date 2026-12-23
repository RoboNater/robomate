"""Test hygiene: no test roots scratch work at a hard-coded ``/tmp`` (#889).

A worker sandbox can mount ``/tmp`` read-only, so a test that creates its
scratch root there errors only in that environment while CI stays green
(#769, PR #793). The one place allowed to name that root is the shared
``short_lane_tmp`` fixture in ``conftest.py``: it probes writability and skips
with the reason. This check walks every test module's AST, so a new literal is
found by search rather than a hand-kept list, and it names the file and line.

The second check here (#950) walks the AST of every module under
``packages/*/src`` and fails for each subprocess-spawning call without a
``stdin`` keyword. A child started from inside a live MCP stdio process
otherwise inherits that process's stdin pipe, which blocks on native Windows
(the #864 hang reached from bridge join). ``internal/`` and ``scripts/`` are
out of scope: nothing in ``packages/`` imports them, and their many calls
without ``stdin`` are a separate decision.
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
PACKAGE_SOURCES = sorted((ROOT / "packages").glob("*/src/**/*.py"))

SUBPROCESS_CALLS = frozenset({"run", "Popen", "check_output", "check_call", "call"})
ASYNCIO_CALLS = frozenset({"create_subprocess_exec", "create_subprocess_shell"})
# ``path:line`` -> one-line reason. Keyed by line so a moved call fails the
# test (as a stale entry) instead of silently staying exempt. An ``input=``
# keyword never substitutes for ``stdin=`` here: ``run(input=payload)`` only
# forces ``stdin=PIPE`` when ``payload`` is not None at runtime, and
# ``check_call``/``call``/``Popen`` reject ``input=`` outright (r1-1).
STDIN_EXEMPTIONS = {
    "packages/cli/src/robomate/certify.py:244": (
        "`input=body` with `body: bytes` makes `subprocess.run` set "
        "`stdin=PIPE`; passing `stdin=` alongside `input=` is a ValueError"
    ),
    "packages/cli/src/robomate/cli.py:2540": (
        "operator-only `agent replace --relaunch` runs from the operator "
        "terminal, never inside the MCP stdio bridge, and inherits that "
        "terminal for the launcher session"
    ),
}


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


def _spawning_targets(tree: ast.Module) -> tuple[dict[str, str], dict[str, str]]:
    """Local names for the watched modules and for from-imported spawners."""

    modules: dict[str, str] = {}
    functions: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ("subprocess", "asyncio"):
                    modules[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module in ("subprocess", "asyncio"):
            allowed = SUBPROCESS_CALLS if node.module == "subprocess" else ASYNCIO_CALLS
            for alias in node.names:
                if alias.name in allowed:
                    functions[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return modules, functions


def _spawning_target(
    node: ast.Call, modules: dict[str, str], functions: dict[str, str]
) -> str | None:
    """The qualified spawner ``node`` calls, or None if it is not one."""

    if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
        module = modules.get(node.func.value.id)
        if module == "subprocess" and node.func.attr in SUBPROCESS_CALLS:
            return f"subprocess.{node.func.attr}"
        if module == "asyncio" and node.func.attr in ASYNCIO_CALLS:
            return f"asyncio.{node.func.attr}"
    elif isinstance(node.func, ast.Name):
        return functions.get(node.func.id)
    return None


def _is_none_constant(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def missing_stdin_calls(source: str) -> list[tuple[int, str]]:
    """``(line, qualified target)`` for spawners in ``source`` with no stdin supplied.

    ``stdin=`` must be visible at the call site: ``stdin=None`` inherits the
    parent's stdin and a ``**`` unpacking proves nothing, so neither counts.
    An ``input=`` keyword never counts either (r1-1): ``run(input=payload)``
    forces ``stdin=PIPE`` only when ``payload`` is not None at runtime, and
    ``check_call``/``call``/``Popen`` reject ``input=`` outright. A call that
    legitimately cannot take ``stdin=`` belongs in ``STDIN_EXEMPTIONS``.
    """

    tree = ast.parse(source)
    modules, functions = _spawning_targets(tree)
    missing: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = _spawning_target(node, modules, functions)
        if target is None:
            continue
        supplied = {
            keyword.arg: keyword.value for keyword in node.keywords if keyword.arg is not None
        }
        if "stdin" in supplied and not _is_none_constant(supplied["stdin"]):
            continue
        missing.append((node.lineno, target))
    return missing


def test_missing_stdin_calls_flags_each_spawner_without_stdin() -> None:
    """The checker flags bare, aliased and from-imported spawners, and only those."""

    source = """\
import asyncio as aio
import subprocess
from subprocess import Popen


subprocess.run(["x"])
subprocess.run(["x"], stdin=subprocess.DEVNULL)
subprocess.run(["x"], stdin=None)
subprocess.run(["x"], **options)
subprocess.run(["x"], input=b"data")
subprocess.run(["x"], input=payload)
subprocess.check_output(["x"], input="data")
subprocess.check_call(["x"], input=b"data")
subprocess.run(["x"], input=None)
subprocess.call(["x"], input=b"data")
Popen(["x"])
Popen(["x"], stdin=subprocess.DEVNULL)
aio.create_subprocess_exec(["x"])
aio.create_subprocess_shell("x", stdin=subprocess.DEVNULL)
something.run(["x"])
run(["x"])
"""
    assert missing_stdin_calls(source) == [
        (6, "subprocess.run"),
        (8, "subprocess.run"),
        (9, "subprocess.run"),
        (10, "subprocess.run"),
        (11, "subprocess.run"),
        (12, "subprocess.check_output"),
        (13, "subprocess.check_call"),
        (14, "subprocess.run"),
        (15, "subprocess.call"),
        (16, "subprocess.Popen"),
        (18, "asyncio.create_subprocess_exec"),
    ]


def package_calls_without_stdin(path: Path) -> list[str]:
    """``path:line: target without stdin=`` for each offending call in ``path``."""

    relative = path.relative_to(ROOT).as_posix()
    return [
        f"{relative}:{lineno}: {target} without stdin="
        for lineno, target in missing_stdin_calls(path.read_text(encoding="utf-8"))
    ]


def test_every_package_subprocess_call_passes_stdin() -> None:
    """Package code must not let a child inherit the MCP stdio stdin (#950)."""

    raw = [offender for path in PACKAGE_SOURCES for offender in package_calls_without_stdin(path)]
    locations = {offender.split(": ", 1)[0] for offender in raw}
    stale = [
        f"stale stdin exemption {location}: {reason}"
        for location, reason in sorted(STDIN_EXEMPTIONS.items())
        if location not in locations
    ]
    offenders = [offender for offender in raw if offender.split(": ", 1)[0] not in STDIN_EXEMPTIONS]
    assert not offenders and not stale, (
        "subprocess call in packages/*/src without stdin=; pass "
        "stdin=subprocess.DEVNULL, or record a one-line "
        "exemption in STDIN_EXEMPTIONS (#950):\n" + "\n".join([*offenders, *stale])
    )
