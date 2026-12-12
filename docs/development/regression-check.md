# Regression-check recipe (#737)

How to show that a new regression test actually catches the fix: remove the fix
in a scratch copy of the checkout, confirm the test fails, restore the fix, and
confirm the test passes. This is robomate's concrete recipe. The generic rule
lives in the served role guides: the implementer demonstrates that each new
regression test fails without the fix, and the reviewer independently confirms
at least one.

## The rule

A regression test that passes with and without the fix is vacuous. Every
mutation check ends with a control run in the same copy with the fix restored:
it must pass, and the failure without the fix must come from the test's own
assertion, not from an environment error. Name in the change request what was
reverted and the failure it produced.

## Minimal mutation

Prefer patching the fix's behaviour out on the branch head over restoring base
files: a restored base file also reverts unrelated changes the test depends
on, so a failure can come from setup rather than the test's assertion. When you
do restore base files, restore every file the tests depend on — helpers,
fixtures and fakes too — and keep the PR head's new names and test-facing
signatures, so the test still calls what it expects. Treat `KeyError`,
`ImportError`, `AttributeError`, a `TypeError` on a signature, or a timeout
from a missing parameter as inconclusive: the mutation broke the checkout, so
run a narrower mutation instead.

Inputs must reach each check: give fixtures values that exercise the check
under mutation, so no default bypasses it.

## Scratch copy

Commit the increment first, then make an absolute scratch copy of the branch
head:

```sh
M=$(mktemp -d)
git archive <sha> | tar -x -C "$M"
# Only if restoring base files (see Minimal mutation); otherwise patch the
# fix's behaviour out in "$M". Restore every file the tests depend on —
# helpers, fixtures and fakes too — not only the pre-fix changed files:
git archive <base> <path> | tar -x -C "$M"
```

Run the test from `$M` with the workspace venv, putting the copy's sources
first on the import path:

```sh
PYTHONPATH="$(ls -d "$M"/packages/*/src | paste -sd:)" <workspace>/.venv/bin/python -m pytest …
```

```powershell
$env:PYTHONPATH = (Get-ChildItem "$M/packages/*/src").FullName -join ';'; <workspace>/.venv/Scripts/python.exe -m pytest …
```

The entries come before `site-packages`, so the copy's packages win. That
matters because the workspace venv's editable installs still point at the
workspace; a fresh scratch copy cannot `uv sync` in the sandbox by default,
since PyPI is blocked. Some harnesses can widen a single command's network
access (Claude Code auto mode did, with `pypi.org` and
`files.pythonhosted.org` allowed), but do not rely on it: the workspace-venv
recipe above is the default and needs no network. Before the mutation run,
confirm for each package the change touches
that Python loads the copy, and stop if it does not:

```sh
PYTHONPATH="$(ls -d "$M"/packages/*/src | paste -sd:)" <workspace>/.venv/bin/python -c 'import importlib, sys; m = importlib.import_module(sys.argv[2]); sys.exit(0 if m.__file__.startswith(sys.argv[1]) else 1)' "$M" agent_hub || exit 1
```

This turns a silent false pass into a stop if a harness ever strips `PYTHON*`
variables, or editable installs move to import hooks. The recipe is valid
unless the change alters dependencies, entry points or the set of workspace
packages (the venv would need rebuilding), or the test under check removes
`PYTHONPATH` from a child process (for example the nested-pytest tests
`test_isolated_machine_state_strips_launcher_identity` in
`tests/test_conftest.py` and `test_no_cwd_bridge_ignores_lane_clone_identity`
in `tests/test_workspace.py`). Those cases fall back to `git worktree add`
outside the sandbox; everything run in that worktree then also runs outside the
sandbox.

A test reading repository files must find them relative to its own file (as
`CHECKED_IN_GUIDES` does) or to the imported package; both then resolve into
`$M`. A test that reads a fixed workspace path is not checked by the copy. A
`git archive` copy has no `.git`, so a test that runs git against the checkout
(for example `test_role_principle_and_decision_ownership_across_docs_and_guides`,
which runs `git grep` with `cwd=ROOT`) finds no repository, or a different one
above `$M`; such tests also use the `git worktree add` fallback.

A subprocess-hub mutation run is slow: with the fix removed, a test such as
`tests/test_main.py`'s may fail only by waiting out its bound (about 60 s per
test, about 2 minutes for the `bb72365` pair). That is the expected failure,
not a hang, so budget for it rather than abandoning the run.

## Recipe safety rules

- use an absolute scratch path;
- before any edit, run `set -e`, `cd "$M" || exit 1` and
  `[ "$(pwd)" = "$M" ] || exit 1`;
- never `cd "$TMPDIR/…"` in a command whose sandbox mode differs from the one
  that created the directory;
- after the check, confirm `git status --porcelain --untracked-files=no` in your
  own worktree is empty, so no mutation was committed or left tracked.

Temporary edits in such a scratch copy are allowed and are not "altering
production files" as long as nothing is committed or pushed; when a production
file must stay untouched, use a test-only `sitecustomize.py` shim in a scratch
directory on `PYTHONPATH`, gated by an environment variable, that patches the
fix out at interpreter start instead (see #4).

## A test that something does not happen

For a test whose point is that something does not occur — no loss, no expiry,
no event — removing the protection is the only way to show that it reaches the
case it guards. Run the test with the protection removed and confirm it fails.
If it still passes, it is vacuous: change what it waits for or counts until the
mutation fails it. Isolate the layer the test claims to cover: a negative case
needs input that is valid except for the rule under test, and with overlapping
safeguards the fallback must be neutralized. The repair checklist in
[`testing-time-and-waits.md`](testing-time-and-waits.md#reproduce-first-the-slow-host-probe-or-the-failing-host)
has the full sequence.
