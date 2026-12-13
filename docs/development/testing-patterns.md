# Testing patterns (#589)

Short recipes for recurring test situations in `tests/`: Windows process
identity and liveness, child environments and launcher preflights, nested
pytest sessions, Windows text decoding, Windows handles, appends and sockets,
and document pins. For clocks, condition waits, holds and the slow-host
latency probe, see [`testing-time-and-waits.md`](testing-time-and-waits.md).

Each recipe states its **trigger**, a **working example** or a link to a
current test on `main`, and the **failure it catches**.

## 1. Windows process identity and liveness

### Venv `python.exe` starts the real interpreter as a child

- **Trigger:** a test launches a Python script or console entry point with
  `sys.executable` (or a uv console-script `.exe`) on Windows and checks the
  process ID or tracks the child for cleanup.
- **Example:** have the child record its own `os.getpid()` (and creation
  timestamp on Windows) and key PID checks on that recorded PID, as
  `CHILD_PID_RECORD` in [`tests/fake_harness.py`](../../tests/fake_harness.py)
  and `test_windows_child_records_creation_time` in
  [`tests/test_agent_launcher.py`](../../tests/test_agent_launcher.py) do — or
  accept a live child PID alongside `process.pid` when waiting for a daemon, as
  `await_hub` in [`tests/test_cli.py`](../../tests/test_cli.py) does (or launch
  with `getattr(sys, "_base_executable", sys.executable)` when a direct
  interpreter handle is appropriate):

  ```python
  parts = fake_supervision.pids.read_text(encoding="utf-8").strip().split("\t")
  recorded_pid = int(parts[0])
  assert int(parts[2]) == fake_harness._windows_creation_time(recorded_pid)
  assert fake_harness.live_own_pids(fake_supervision.pids) == [recorded_pid]
  ```
- **Failure it catches:** in a uv virtual environment on Windows,
  `.venv\Scripts\python.exe` (and any console-script `.exe`) is a small
  launcher that spawns the base interpreter as a second process. `Popen.pid` is
  the launcher shim, while `os.getpid()` inside the child is the real
  interpreter. Asserting `recorded_pid == process.pid` fails on Windows CI, and
  relying on the `Popen` handle to keep the child's PID reserved leaves the
  second process's PID unreserved once it exits (#40 / PR #57, PR #86, #473 /
  PR #476).

### `os.kill(pid, 0)` is `CTRL_C_EVENT` on Windows; use `process_alive`

- **Trigger:** a test or cleanup helper checks whether a process ID is still
  running.
- **Example:** call `agent_hub_common.registry.process_alive` (or
  `fake_harness.process_alive`, which queries `OpenProcess` +
  `GetExitCodeProcess == STILL_ACTIVE` on Windows), and test the Windows branch
  on any platform by stubbing `WinDLL` and `os.kill`, as
  `test_windows_liveness_uses_still_active_query` and
  `test_windows_supervision_never_sends_console_ctrl_c` in
  [`tests/test_agent_launcher.py`](../../tests/test_agent_launcher.py) do:

  ```python
  from agent_hub_common.registry import process_alive

  assert process_alive(pid)
  ```
- **Failure it catches:** on Windows `signal.CTRL_C_EVENT == 0`. Python routes
  `os.kill(pid, 0)` to `GenerateConsoleCtrlEvent`, which sends Ctrl-C to the
  console group and aborts the Windows CI runner with `KeyboardInterrupt`
  (#464 / PR #472).

### `os.kill(pid, SIGTERM)` exits with code 15 on Windows

- **Trigger:** a test terminates a child with `os.kill(pid, signal.SIGTERM)` (or
  `process.terminate()`), checks its exit code, or diagnoses an unexpected exit
  code `15` on Windows CI.
- **Example:** `terminate_own` in
  [`tests/fake_harness.py`](../../tests/fake_harness.py) and
  `test_windows_supervision_never_sends_console_ctrl_c` in
  [`tests/test_agent_launcher.py`](../../tests/test_agent_launcher.py) use
  specific-PID `signal.SIGTERM` on Windows; tests for POSIX graceful-SIGTERM
  handlers skip Windows explicitly
  (`test_without_auto_start_it_prints_the_starts_and_sigterm_stops_its_hub` in
  [`tests/test_start_run.py`](../../tests/test_start_run.py)).
- **Failure it catches:** Windows has no POSIX `SIGTERM` delivery;
  `os.kill(pid, signal.SIGTERM)` calls `TerminateProcess(handle, SIGTERM)`,
  killing the target immediately with exit code `15` (`signal.SIGTERM`). A test
  that expects a child's `SIGTERM` signal handler or `finally` block to run on
  Windows will fail, and an unexplained exit code `15` in Windows CI logs is a
  signature that `os.kill(..., SIGTERM)` (such as a test cleanup sweep) killed
  the process (#464 / PR #472, #475).

<a id="2-testing-the-real-child-environment"></a>

## 2. Testing the real path and child environment

### Assert the environment and profile the fake child receives, not only `argv`

- **Trigger:** a test exercises a launcher, recovery wrapper, or supervisor
  (`scripts/agent-launcher.py`, `scripts/start-run.py`) that spawns a harness or tool subprocess.
- **Example:** have the fake child dump selected `os.environ` keys, `os.getcwd()`
  and generated profile files alongside `sys.argv[1:]`, and assert what the
  child actually received — including when conflicting ambient variables are set
  in the parent environment — as `FAKE_HARNESS` and
  `test_doctor_login_and_no_inherited_hub_selection` in
  [`tests/test_agent_launcher.py`](../../tests/test_agent_launcher.py) do:

  ```python
  (launch,) = launches(area)
  env = launch["env"]
  assert env["ROBOMATE_HUB_URL"] is None and env["ROBOMATE_TOKEN"] is None
  assert env[variable] == str(profile) and profile.is_dir()
  ```
- **Failure it catches:** a launcher can compute a hub selection, strip list or
  profile path in-process and still fail to pass it to the child, or let
  ambient caller variables (`ROBOMATE_HUB_URL`, `ROBOMATE_TOKEN_FILE`,
  `CODEX_HOME`, `CLAUDE_CONFIG_DIR`) leak into an isolated or interactive doctor
  child. Checking only `argv` misses environment leaks and missing profile files
  (#247 / PR #463).

### Stub a new launcher preflight in every subprocess test

- **Trigger:** you add a host or environment preflight check (such as a sandbox
  verifier or forge preflight) to a launcher or CLI command that existing tests
  run as a real subprocess.
- **Example:** prepend a scratch directory containing a scoped
  `sitecustomize.py` to the subprocess environment's `PYTHONPATH` so the stub
  loads in every child Python process without editing production code, as the
  `smoke` fixture in
  [`tests/test_start_run.py`](../../tests/test_start_run.py) does:

  ```python
  hooks = tmp_path / "hooks"
  hooks.mkdir()
  (hooks / "sitecustomize.py").write_text(
      "import subprocess\n"
      "_run = subprocess.run\n"
      "def run(args, *a, **kw):\n"
      "    if isinstance(args, list) and args and str(args[0]).endswith('verify-sandboxes.sh'):\n"
      "        return subprocess.CompletedProcess(args, 0, '', '')\n"
      "    return _run(args, *a, **kw)\n"
      "subprocess.run = run\n",
      encoding="utf-8",
  )
  env["PYTHONPATH"] = str(hooks) + os.pathsep + env.get("PYTHONPATH", "")
  ```
- **Failure it catches:** in-process `monkeypatch.setattr` never reaches a child
  process spawned by `subprocess.run` or `Popen`, and the outer test host (or CI
  container / agent sandbox) may lack the host capability or fake binary for the
  new check, failing unrelated end-to-end subprocess tests (#498 / PR #550).

### Don't re-root a fixture to dodge a host-path preflight

- **Trigger:** a test needs a filesystem path that a launcher preflight exposes
  as unsuitable — a length limit, or a root that must be writable — and the
  quick fix is to move the fixture's scratch under a host root such as `/tmp`.
- **Example:** leave the real check to one test that probes the capability and
  skips with the reason. The shared `short_lane_tmp` fixture in
  [`tests/conftest.py`](../../tests/conftest.py) tries `mkdtemp` under the short
  root and calls `pytest.skip(...)` with the reason when it cannot; the real
  socket-bind test uses it, and so does the scripted-run lane-tmp test. Every
  other test stubs the check (the recipe above) or uses pytest's `tmp_path`.
  Do not gate a re-root on `Path("/tmp").is_dir()`: existence is not
  writability, and a worker sandbox mounts `/tmp` read-only. A test that names
  such a root outside the fixture fails
  `test_no_test_roots_scratch_at_a_hard_coded_tmp` in
  [`tests/test_test_hygiene.py`](../../tests/test_test_hygiene.py), which scans
  every test module's AST and reports the file and line. When a fix stubs a
  check, list in the change request which tests still run the real one.
- **Failure it catches:** #769's first version re-rooted a fixture with
  `mkdtemp(dir="/tmp")` after `Path("/tmp").is_dir()`; in a Claude Code worker
  sandbox `/tmp` is read-only, so 14 tests errored while all four required CI
  checks were green (#889 / PR #793).

### Resolve a harness's config-directory override

- **Trigger:** code or a test inspects, writes, or isolates a harness's
  user-level configuration (`claude-code`, `codex`, `opencode`), or checks what
  counts as a registered MCP server entry.
- **Example:** resolve `CLAUDE_CONFIG_DIR` (falling back to `HOME`),
  `CODEX_HOME` (falling back to `HOME/.codex`), and `XDG_CONFIG_HOME` (falling
  back to `HOME/.config`), and test both the override and the fallback — plus,
  for Codex TOML, require `command` or `url` on `[mcp_servers.robomate]` — as
  `check` in [`internal/mcp_preflight.py`](../../internal/mcp_preflight.py) and
  `test_user_level_mcp_presence`,
  `test_claude_config_dir_overrides_home`, and
  `test_codex_nested_settings_alone_are_not_a_server` in
  [`tests/test_start_run.py`](../../tests/test_start_run.py) do.
- **Failure it catches:** launchers forward `CLAUDE_CONFIG_DIR`, `CODEX_HOME`,
  and `XDG_CONFIG_HOME` to agents. Reading `~/.claude.json` or `~/.codex`
  unconditionally rejects a valid relocated config and accepts a stale home
  config while the agent starts without robomate tools. In Codex TOML, nested
  tables such as `[mcp_servers.robomate.tools.join]` or `-c
  mcp_servers.robomate.env...` create an implicit parent dict without a
  transport, which Codex rejects at startup if treated as a server entry (#485 /
  PR #535).

### Set up state through the path production takes

- **Trigger:** a test needs hub state a real path writes — a join, a
  registration, a session start — and a store helper, fixture, or direct row
  write would create only part of it.
- **Example:** join through the `/rpc` `join` route the bridge uses, make a real
  call, then assert what a reader shows, as
  `test_status_activity_is_one_line_for_an_orchestrator_joined_through_the_real_join_path`
  in [`tests/test_cli.py`](../../tests/test_cli.py) does:

  ```python
  joined = await client.post("/rpc", json=conftest.rpc("join", {"name": "alice"}))
  assert joined.status_code == 200 and "result" in joined.json()
  state = await client.post("/rpc", json=conftest.rpc("get_state", {}))
  assert state.status_code == 200 and "result" in state.json()
  ```
- **Failure it catches:** the real join also writes an agent row with
  `standing_role='orchestrator'`. A store shortcut that notes only the session
  left that row out, so the test saw one `alice` activity line while
  `robomate status --activity` listed her twice (#786 / PR #806).

### Leave a derived identity variable unset in at least one case

- **Trigger:** a test asserts an identity field the code should derive — an
  agent name, hub ID, or workspace — and the test environment or fixture may
  already supply that value.
- **Example:** build the client from an environment without `AGENT_NAME`, then
  let the MCP `join` tool supply the name, as
  `test_combined_bridge_names_orchestrator_records_after_her_join` in
  [`tests/test_worker_tools.py`](../../tests/test_worker_tools.py) does:

  ```python
  alice = WorkerHubClient(
      WorkerSettings.unjoined(cwd=tmp_path, environ={"HUB_TELEMETRY_LOG": str(telemetry_path)}),
      http,
  )
  joined = await server.call_tool("join", {"name": "alice", "role": "orchestrator"})
  ```
- **Failure it catches:** with `AGENT_NAME=alice` set by the test, an assertion
  that later telemetry records name `alice` passed even though the join never
  updated the name. A launch without `AGENT_NAME` wrote unnamed records, which
  `scripts/hub-report.py` counts as `skipped_lines` (#786 r1-1 / PR #806).

## 3. Nested pytest

### Run a nested pytest as a fresh session under the real config

- **Trigger:** a test spawns an inner `pytest` subprocess to verify conftest
  fixture isolation, environment stripping, or working-directory discovery.
- **Example:** strip inherited `PYTEST_*` and `PYTHONPATH` variables so the
  child does not rejoin the outer xdist session, copy the repository's real
  `pyproject.toml` (plus `conftest.py` and `timing.py`) and pass it with `-c`,
  give the inner run its own `--basetemp`, and bound `subprocess.run` with a
  multiple of `LIVENESS_S`, as
  `test_no_cwd_bridge_ignores_lane_clone_identity` in
  [`tests/test_workspace.py`](../../tests/test_workspace.py) and
  `test_isolated_machine_state_strips_launcher_identity` in
  [`tests/test_conftest.py`](../../tests/test_conftest.py) do:

  ```python
  env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
  env.pop("PYTHONPATH", None)
  result = subprocess.run(
      [
          sys.executable,
          "-m",
          "pytest",
          "-q",
          "-p",
          "no:cacheprovider",
          "-c",
          str(inner / "pyproject.toml"),
          "--basetemp",
          str(inner / "run"),
          str(inner / "test_inner.py"),
      ],
      cwd=inner,
      env=env,
      capture_output=True,
      text=True,
      encoding="utf-8",
      timeout=3 * LIVENESS_S,
  )
  ```
- **Failure it catches:** inherited `PYTEST_*` variables make the inner process
  collide with the outer xdist worker or temp directories; a minimal generated
  `pytest.ini` silently drops the repository's `filterwarnings` (`error` on
  `DeprecationWarning` / `PendingDeprecationWarning`, #127 / #123), markers and
  `asyncio_mode` settings (#461 / PR #466).

### Prove the warning policy reached the nested pytest

- **Trigger:** you add or edit a nested-pytest test and want to verify that the
  repository's warning-as-error policy is active inside the inner session.
- **Example:** temporarily add `warnings.warn("probe", DeprecationWarning,
  stacklevel=1)` inside the inner test body used by
  `test_no_cwd_bridge_ignores_lane_clone_identity` in
  [`tests/test_workspace.py`](../../tests/test_workspace.py) (or
  `test_isolated_machine_state_strips_launcher_identity` in
  [`tests/test_conftest.py`](../../tests/test_conftest.py)), run the outer test
  to confirm it fails on the unhandled `DeprecationWarning`, and revert the
  probe before committing.
- **Failure it catches:** an inner pytest invoked without `-c <pyproject.toml>`
  (or from a directory where pytest stops at a synthetic minimal config) passes
  even when code under test emits a `DeprecationWarning` (#461 / PR #466 r2-1).

### Probe a test from a temporary directory without touching the checkout

- **Trigger:** you want to run a throwaway diagnostic or reproduction test
  against the repository's fixtures (`conftest.py`, `timing.py`) without
  creating or editing files inside the worktree.
- **Example:** write the probe test to a scratch directory outside the checkout
  and run pytest with `PYTHONPATH=tests`, `-p conftest`, `-o
  asyncio_mode=auto`, and `--rootdir` pointed at the checkout:

  ```sh
  D=$(mktemp -d)
  printf 'def test_probe(frozen_clock):\n    frozen_clock.advance(1)\n    assert frozen_clock.elapsed == 1\n' > "$D/test_probe.py"
  PYTHONPATH=tests uv run --locked pytest -p conftest -o asyncio_mode=auto --rootdir=. "$D/test_probe.py"
  rm -rf "$D"
  ```
- **Failure it catches:** writing temporary test files inside `tests/` risks
  dirtying the worktree during another run or review check, while running an
  external test file without `PYTHONPATH=tests -p conftest --rootdir=<repo>`
  fails to load the repository's fixtures and `pyproject.toml` warning rules
  (#246 / PR #459).

## 4. Windows text decoding (cp1252)

### Decode subprocess text output as UTF-8 (`encoding="utf-8"`)

- **Trigger:** a test runs `subprocess.run` or `subprocess.Popen` with
  `text=True` (or `universal_newlines=True`) and reads `stdout` or `stderr` —
  especially `git` commands (`git grep`, `git log`, `git diff`) or Python child
  processes whose output can contain non-ASCII repository text, curly quotes,
  arrows, or Unicode paths.
- **Example:** pass `encoding="utf-8"` explicitly (and `errors="replace"` when
  exact non-UTF-8 bytes do not matter, or `"PYTHONIOENCODING": "utf-8"` in the
  child environment for Python subprocesses), as
  `test_role_principle_and_decision_ownership_across_docs_and_guides` in
  [`tests/test_runtime_content.py`](../../tests/test_runtime_content.py) and
  `_run_cli` in [`tests/test_cli.py`](../../tests/test_cli.py) do:

  ```python
  result = subprocess.run(
      ["git", "grep", "-n", "-i", pattern, "--", *paths],
      cwd=ROOT,
      capture_output=True,
      check=False,
      text=True,
      encoding="utf-8",
  )
  ```
- **Failure it catches:** on Windows, `text=True` without `encoding=` decodes
  with `locale.getpreferredencoding(False)` (typically `cp1252`). When `git` or
  a child writes UTF-8 bytes outside `cp1252` (such as `0x9d` in a UTF-8 right
  double quotation mark), `subprocess`'s background reader thread raises
  `UnicodeDecodeError: 'charmap' codec can't decode byte ...`. pytest surfaces
  the thread failure only as `PytestUnhandledThreadExceptionWarning`;
  `result.stdout` is left `None`, and the test fails with a misleading
  `AttributeError: 'NoneType' object has no attribute 'splitlines'` — and only
  on the `windows` CI job (#88 / PR #641, #164, #166).

### Cover console printing against a strict `cp1252` stream

- **Trigger:** a CLI command, script, or helper prints text that can come from
  served guides, workflow headlines, or non-ASCII filesystem paths to `stdout`
  or `stderr`.
- **Example:** wrap a `BytesIO` buffer in
  `io.TextIOWrapper(..., encoding="cp1252", errors="strict")` (or set
  `PYTHONIOENCODING=cp1252:strict` for a subprocess) so Linux and Windows both
  exercise the Windows console code page, as
  `test_mock_alice_join_result_is_printable_on_cp1252_stdout` in
  [`tests/test_mock_alice.py`](../../tests/test_mock_alice.py),
  `test_console_output_preserves_encoding_and_escapes_unencodable_text` in
  [`tests/test_stdio.py`](../../tests/test_stdio.py), and
  `test_up_redirected_output_escapes_unencodable_checkout` in
  [`tests/test_cli.py`](../../tests/test_cli.py) do:

  ```python
  with io.BytesIO() as buffer, io.TextIOWrapper(buffer, encoding="cp1252", errors="strict") as stdout:
      monkeypatch.setattr(sys, "stdout", stdout)
      ...
  ```

  For a stdlib-only child that must keep that encoding, launch it with
  `python -S`, not `-I`: isolated mode implies `-E`, so it ignores
  `PYTHONIOENCODING` and the child no longer exercises cp1252.
  `test_cp1252_stdout_and_stdlib_only_subprocess` in
  [`tests/test_view_agent_log.py`](../../tests/test_view_agent_log.py) runs the
  viewer under `PYTHONIOENCODING=cp1252:strict` with `-S`, decodes its output as
  cp1252, and asserts the result.

  Because a Linux-only local run with default UTF-8 streams never hits `cp1252`,
  also watch the `windows` CI job's fast **"Run changed test files"** step on
  the PR (`AGENTS.md` Validation) whenever a test touches subprocess text or
  console output.
- **Failure it catches:** characters such as `∧` (`\u2227`), `→` (`\u2192`), or
  `ā` (`\u0101`) in served guides or test paths pass on Linux (`utf-8` stdio)
  and crash native Windows consoles or redirected pipes with
  `UnicodeEncodeError: 'charmap' codec can't encode character ...` (#3 body/6,
  #239 / PR #267).

## 5. Windows handles, appends and sockets

### Give a child's log or stderr a delete-on-close temp file after a tree kill

- **Trigger:** a test captures a child's `stdout` or `stderr` in a file, then
  kills the child's process tree (a timeout, or test teardown), and the test
  or a fixture later deletes that file or its directory.
- **Example:** pass a `tempfile.TemporaryFile()`'s `fileno()` as the child's
  `stderr` and read the parent's own handle for diagnostics, as `_probe` in
  [`packages/cli/src/robomate/mcp_probe.py`](../../packages/cli/src/robomate/mcp_probe.py)
  does. `TemporaryFile` is delete-on-close (`O_TEMPORARY` on Windows), so the
  OS removes it when the last handle closes, however long a terminated
  descendant keeps its inherited copy.
  `test_probe_terminates_tree_holding_stdout` in
  [`tests/test_install.py`](../../tests/test_install.py) runs a descendant that
  inherits the capture handle, kills the tree after a timeout, and checks that
  the whole tree exits.
- **Failure it catches:** on Windows, a descendant can still hold an inherited
  handle briefly after a process-tree kill. A named capture file
  (`NamedTemporaryFile(delete=False)`, `tmp_path`) that the test unlinks after
  the kill fails with `PermissionError` (a sharing violation), and a
  `TemporaryDirectory` cleanup can fail the same way — a test that passes on
  Linux. The test has no file to unlink, so cleanup cannot race the tree.

### Keep a listener across restarted children with `asyncio.SelectorEventLoop`

- **Trigger:** a test binds one listening socket in the parent and starts,
  hard-kills, and restarts child processes that serve that same socket — a hub
  restart fixture, for example.
- **Example:** run the serving child's event loop as
  `asyncio.Runner(loop_factory=asyncio.SelectorEventLoop)`, as `serve_hub` in
  [`tests/test_resume.py`](../../tests/test_resume.py) does for the hub killed
  and restarted by
  `test_killed_http_hub_recovers_held_closeout_and_worker_takeover` in the same
  file.
- **Failure it catches:** Windows' default `ProactorEventLoop` registers the
  socket with the child's I/O completion port. A second child cannot register
  the socket the first child served, and its `accept` fails with `WinError 87`
  (invalid parameter), so the restart serves nothing. A selector loop waits on
  the descriptor with `select()` and reuses the same socket and address
  (PR #824).

### Append whole lines across processes with an `O_APPEND` handle under a lock

- **Trigger:** two processes append to one log file — `start-run.py`'s
  redirected launcher and a hand `agent-launcher.py resume`, or a test that
  shares a log between a child and its parent — and either can write lines
  longer than a buffer.
- **Example:** route every writer through `LockedLog` and `LockedLines` in
  [`internal/log_append.py`](../../internal/log_append.py). Each opens its own
  `O_APPEND | O_BINARY` handle to the log and holds a cross-process lock on the
  sibling `<log>.lock` (a byte-range lock on Windows, `flock` on POSIX) while
  it seeks to the end and writes one whole encoded line including its newline.
  `start-run.py` puts the log path in `ROBOMATE_RUN_LOG_FILE`, and the launcher
  wraps `stdout`/`stderr` with `install_stdout_locking()` rather than trusting
  the redirected handle it inherited.
  `test_the_run_log_appends_whole_lines_alongside_start_runs_writer` in
  [`tests/test_start_run.py`](../../tests/test_start_run.py) runs both real
  writers concurrently; every 20th line is 20,000 bytes (well over 8 KiB and
  past `TextIOWrapper`'s buffer), and all 400 lines must stay whole.
- **Failure it catches:** on Windows an inherited stdout handle does not carry
  the CRT `O_APPEND` flag, and `open('a')` seeks and then writes, so concurrent
  writers interleave and a line over the buffer splits across writes. In
  PR #833 the concurrent test kept 203 of 400 lines on Windows while passing
  on Linux, and a simplified stand-in writer had passed locally too. Test the
  production writers, not a stand-in, and include a line over the buffer.

### Check a Proactor listener's `fileno()`, not `is_serving()`

- **Trigger:** a test asserts that a hub or another `asyncio` server keeps
  accepting connections, or that it exits after losing its listening socket.
- **Example:** check each listening socket's `fileno()` and treat `-1` as
  listener loss, as `HubServer.on_tick` in
  [`packages/hub/src/agent_hub/main.py`](../../packages/hub/src/agent_hub/main.py)
  does on every Uvicorn tick.
  `test_hub_exits_when_accept_error_closes_listener` in
  [`tests/test_main.py`](../../tests/test_main.py) injects a failed `AcceptEx`
  (`WinError 64`) into the Proactor's `accept` future and expects the hub to
  exit with the listener-loss error.
- **Failure it catches:** a failed `AcceptEx` makes Windows' Proactor close the
  listening socket and schedule no further accept, while
  `asyncio.Server.is_serving()` still returns `True`; the process stays alive
  but unreachable (#690). A selector does not close the listener on that
  error, so the Linux branch of the test simulates the closure through
  `_stop_serving` before checking the same outcome.

### Retry a denied read after an atomic replace, with a no-share handle in the test

- **Trigger:** a test or production code reads a small state file (`hub.json`,
  `hubs.json`, a PID file) that another process or a scanner can hold open
  while it writes and `os.replace`s it.
- **Example:** wrap the read or replace in `retry_sharing_violation` with a
  bounded delay list, as `read_hub_json` and `write_hub_json` in
  [`packages/common/src/agent_hub_common/discovery.py`](../../packages/common/src/agent_hub_common/discovery.py)
  do (about 0.6 s in total, and no retries off Windows; #103, #114). A test
  reader that polls, as `watch_pids_file` in
  [`tests/test_win32_compat.py`](../../tests/test_win32_compat.py) does, treats
  a denied read as "not there yet" and keeps waiting to its `LIVENESS_S`
  deadline. Reproduce the denial deterministically with a no-share
  `CreateFileW` handle and release it only after the reader has met the denial:
  `test_watch_pids_file_waits_out_a_writer_that_denies_share_access` in
  `tests/test_win32_compat.py` holds the handle without a share mode, waits on
  a `threading.Event` set by the reader's own `PermissionError`, and requires
  at least two reads. `test_hub_json_read_survives_windows_sharing_violation`
  in [`tests/test_discovery.py`](../../tests/test_discovery.py) is cited for
  the retrying `hub.json` reader only: it releases its handle from a timer and
  shares all access, so copy the `watch_pids_file` test's event-driven
  no-share release, not that one.
- **Failure it catches:** Windows cannot replace a destination that another
  process holds open without `FILE_SHARE_DELETE`, and Python's `open()` never
  passes that flag. A reader that opens the file during the replace, or while
  an antivirus or indexer holds it, gets `PermissionError` (EACCES/winerror 5)
  although the new file is complete; Linux has no such sharing check, so the
  test passes there. A fixed `time.sleep` or a timer-based release makes the
  test a race; the no-share handle plus the reader's own denial event makes the
  order deterministic.

## 6. Document pins

### Pin the section that carries a rule, then mutate each copy

- **Trigger:** a test pins a rule in a guide or other document
  (`tests/test_guides.py`, `tests/test_runtime_content.py`) and the pin searches
  the whole text for a fragment. It matters most when the document may state
  the rule in more than one place.
- **Example:** cut the section with `section()` from
  [`tests/doc_sections.py`](../../tests/doc_sections.py). Its `heading` is the
  title without the hashes, and `level` optionally names the heading level. It
  returns the text from the heading line to the next heading of the same or a
  higher level, and raises when the heading is missing or ambiguous:

  ```python
  from doc_sections import section

  def served_guide(
      role: str, forge: str, heading: str | None = None, level: int | None = None
  ) -> str:
      text = bytes(guide_response(CHECKED_IN_GUIDES, role, forge=forge).body).decode(
          "utf-8"
      )
      if heading is not None:
          text = section(text, heading, level)
      return " ".join(text.split())

  submit = served_guide("reviewer", forge, "Submit `ReviewerResult`")
  assert "Cite the CI result or the native validation command and outcome" in submit
  ```

  In a scratch copy made per [`regression-check.md`](regression-check.md),
  change the document and re-run only the affected pin:

  1. **Delete each copy of the rule on its own.** When a rule is stated twice,
     delete the first copy, run the pin, and restore it; then delete the second
     and run again. Each deletion must fail the pin scoped to the section it was
     deleted from. A whole-file search passes on the surviving copy, so a green
     run here means that copy is unpinned.
  2. **Move required text outside the pinned section.** Move the sentence into
     another section and confirm the pin fails on its own assertion: the text
     still exists, but not where the rule lives. Restore it and confirm the
     control passes.
  3. **Place forbidden text inside and outside the section.** For a pin that
     asserts a fragment is absent, add the text inside the section and confirm
     the pin fails; move the same text outside the section and confirm it
     passes. That shows the negative assertion is scoped.
  4. **Restore and run the control.** Put the document back in the same copy and
     run the pin again. It must pass, and each failure above must come from the
     pin's assertion, not from a broken checkout.

  State a rule once where a document allows it. When it must repeat a rule, pin
  each copy in its own section. `section()` raises on a duplicate title, so use
  its `level=` argument only when two headings legitimately share a title at
  different levels.
- **Failure it catches:** at PR #788 the #736 pins searched all of
  `guides/reviewer.md`. The guide states the CI rule in step 4 and again under
  `## Submit \`ReviewerResult\``, so restoring the base guides failed five pins
  and looked like a sound mutation check, while deleting one clause at a time
  passed six of six: the other copy satisfied every fragment. Section-scoped
  pins fail on the deletion and the move they are meant to guard (#888).
