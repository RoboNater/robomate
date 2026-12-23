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

The third check (#1051) walks ``packages/*/src``, ``internal/`` and
``scripts/`` (excluding the frozen ``scripts/poc/``) and fails when a
subprocess-spawning call starts with a bare ``gh`` or ``glab`` literal.
Windows CreateProcessW resolves only ``.exe`` for a bare name, so such a call
cannot start a ``.cmd`` shim on PATH.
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


# Windows CreateProcessW resolves only `.exe` for a bare program name, so a
# subprocess call that starts with literal `gh`/`glab` fails to run a `.cmd`
# shim on native Windows (#1051). The check covers scripts that packages don't
# import as well; frozen scripts/poc is out of scope.
FORGE_COMMANDS = frozenset({"gh", "glab"})
FORGE_SOURCES = sorted(
    [
        *PACKAGE_SOURCES,
        *(ROOT / "internal").rglob("*.py"),
        *(
            path
            for path in (ROOT / "scripts").rglob("*.py")
            if path.relative_to(ROOT / "scripts").parts[0] != "poc"
        ),
    ]
)


def _scope_assignments(nodes: list[ast.stmt]) -> dict[str, list[ast.expr]]:
    """Values assigned to each local name in one scope, ignoring nested scopes."""

    values: dict[str, list[ast.expr]] = {}

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    values.setdefault(target.id, []).append(node.value)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            if isinstance(node.target, ast.Name):
                values.setdefault(node.target.id, []).append(node.value)
        elif isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            values.setdefault(node.target.id, []).append(node.value)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            visit(child)

    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        visit(node)
    return values


def _scope_calls(
    nodes: list[ast.stmt], modules: dict[str, str], functions: dict[str, str]
) -> list[ast.Call]:
    """Spawner calls directly in one scope, leaving nested scopes to their own pass."""

    calls: list[ast.Call] = []

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.Call) and _spawning_target(node, modules, functions) is not None:
            calls.append(node)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            visit(child)

    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        visit(node)
    return calls


def _nested_scopes(
    nodes: list[ast.stmt],
) -> list[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef]:
    """Functions and classes defined directly in this scope, not inside them."""

    found: list[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef] = []

    def visit(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                found.append(child)
            elif not isinstance(child, ast.Lambda):
                visit(child)

    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.append(node)
        else:
            visit(node)
    return found


def _scope_params(arguments: ast.arguments) -> frozenset[str]:
    params = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
    if arguments.vararg is not None:
        params.append(arguments.vararg)
    if arguments.kwarg is not None:
        params.append(arguments.kwarg)
    return frozenset(param.arg for param in params)


def _command_argument(call: ast.Call) -> ast.expr | None:
    if call.args:
        return call.args[0]
    for keyword in call.keywords:
        if keyword.arg in ("args", "cmd"):
            return keyword.value
    return None


def _bare_forge_programs(
    expr: ast.expr,
    assignments: dict[str, list[ast.expr]],
    seen: frozenset[str] = frozenset(),
) -> set[str]:
    """Bare forge command literals an executable or argv expression starts with."""

    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return {expr.value} & FORGE_COMMANDS
    if isinstance(expr, ast.Name):
        if expr.id in seen:
            return set()
        next_seen = seen | {expr.id}
        found: set[str] = set()
        for value in assignments.get(expr.id, ()):
            found |= _bare_forge_programs(value, assignments, next_seen)
        return found
    if isinstance(expr, ast.IfExp):
        return _bare_forge_programs(expr.body, assignments, seen) | _bare_forge_programs(
            expr.orelse, assignments, seen
        )
    if isinstance(expr, (ast.List, ast.Tuple)) and expr.elts:
        return _bare_forge_programs(expr.elts[0], assignments, seen)
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id in ("list", "tuple")
        and expr.args
    ):
        return _bare_forge_programs(expr.args[0], assignments, seen)
    return set()


def bare_forge_calls(source: str) -> list[tuple[int, str]]:
    """``(line, command)`` for each spawner in ``source`` with a bare forge CLI literal."""

    tree = ast.parse(source)
    modules, functions = _spawning_targets(tree)
    offenders: list[tuple[int, str]] = []

    def check_scope(
        nodes: list[ast.stmt],
        inherited: dict[str, list[ast.expr]],
        params: frozenset[str] = frozenset(),
    ) -> None:
        own = _scope_assignments(nodes)
        combined = {name: values for name, values in inherited.items() if name not in params}
        combined.update(own)
        for call in _scope_calls(nodes, modules, functions):
            argument = _command_argument(call)
            if argument is None:
                continue
            for program in sorted(_bare_forge_programs(argument, combined)):
                offenders.append((call.lineno, program))
        for child in _nested_scopes(nodes):
            if isinstance(child, ast.ClassDef):
                check_scope(child.body, combined)
            else:
                check_scope(child.body, combined, _scope_params(child.args))

    check_scope(tree.body, {})
    return sorted(offenders)


def bare_forge_calls_in_file(path: Path) -> list[str]:
    relative = path.relative_to(ROOT).as_posix()
    return [
        f"{relative}:{lineno}: subprocess starts with bare {program!r}"
        for lineno, program in bare_forge_calls(path.read_text(encoding="utf-8"))
    ]


def test_bare_forge_cli_checker_flags_only_unresolved_literals() -> None:
    source = """\
import shutil
import subprocess

subprocess.run(["gh", "api", "user"])
command = ["glab", "api", "user"]
subprocess.run(command)
argv = (["gh", "api"] if True else ["glab", "api"])
subprocess.run(argv)


def resolved() -> None:
    executable = shutil.which("gh")
    subprocess.run([executable, "api"])
    subprocess.run([shutil.which("glab") or "glab", "api"])
    subprocess.run(["git", "status"])


def missing() -> None:
    other = "gh"
    subprocess.run([other, "api"])


def parameter(command: list[str]) -> None:
    subprocess.run(command)
"""
    assert bare_forge_calls(source) == [
        (4, "gh"),
        (6, "glab"),
        (8, "gh"),
        (8, "glab"),
        (20, "gh"),
    ]


def test_no_production_subprocess_call_passes_bare_forge_cli() -> None:
    """Resolve gh/glab with shutil.which before subprocess so Windows .cmd works (#1051)."""

    offenders = [offender for path in FORGE_SOURCES for offender in bare_forge_calls_in_file(path)]
    assert not offenders, (
        "subprocess call starts with bare 'gh' or 'glab'; resolve the executable "
        "with shutil.which first so Windows .cmd shims work (#1051):\n" + "\n".join(offenders)
    )
