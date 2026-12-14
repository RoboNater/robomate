# Contributing to robomate

## Set up a development checkout

Install Git and [uv](https://docs.astral.sh/uv/getting-started/installation/).
The project requires Python 3.12 or later. Run these commands from the directory
where you want your checkout to live.

```sh
git clone https://github.com/RoboNater/robomate.git
cd robomate
uv sync --locked --all-packages --dev --compile-bytecode
```

`uv run --locked` runs commands in the workspace environment using the checked-in
lockfile. If you lack write access to the repository, fork it and push your
contribution branch to your fork.

## From issue to pull request

1. Find or open an issue that describes the problem, the current behavior, and
   the intended result. For a bug, include the reproduction steps and relevant
   environment details. Under **Tests**, give the exact commands a reviewer
   should run and the result they should expect.
2. Create a branch from an up-to-date `main`. While iterating, run the test file
   that covers the affected behavior with `uv run --locked pytest` followed by
   its path. Use a pytest node ID to run a single test while narrowing down a
   problem.
3. Run the [validation checks](#validate-your-change), push your branch, and
   open a PR against `main`. Explain what changed and why, link the issue with
   `Closes #<issue-number>` if the PR resolves it, and list the commands you ran
   and their outcomes. Include any checks still pending or that you couldn't run.

### Example contribution

Suppose you want to add an example to `.env.example` showing where a relative
`HUB_DB_PATH` is resolved. In the issue, explain that someone setting
`HUB_DB_PATH=state.sqlite` needs to know where that file will be created. Ask for
an example showing that on Linux, `HUB_STATE_DIR=/var/lib/robomate` gives a
database path of `/var/lib/robomate/state.sqlite`.

Under **Tests**, ask the reviewer to read the new example in `.env.example` and
run the configuration test below. The test should pass and confirm that the
database and token paths are resolved under the configured state directory.

```sh
uv run --locked pytest tests/test_config.py::test_relative_state_paths_resolve_against_the_state_directory
```

Run `uv run --locked pytest tests/test_config.py` while working on the change.
In the PR, say that you added an example of the existing path resolution rule,
include the closing reference for the issue, and record the focused test and
test-file commands and their results alongside the rest of your validation.

## Validate your change

```sh
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked mypy
uv run --locked pytest -n auto
```

Exercise each script or entry point you change and record the command and what
you observed. For CLI or hub changes, use tests that start and stop their own
hub. If you also run a manual smoke check, follow the
[isolated hub smoke procedure](docs/development/smoke-hub.md).

See [Validation in AGENTS.md](AGENTS.md#validation) for the complete CI commands
and platform-specific requirements. The [testing patterns](docs/development/testing-patterns.md)
cover tests that must work across platforms, and the
[Windows CI notes](docs/development/ci-windows-step-logs.md) show how to confirm
the relevant tests ran on native Windows. If your change adds or upgrades a
dependency, follow the [dependency licensing policy](docs/dependency-licenses.md).
